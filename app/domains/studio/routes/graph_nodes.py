"""노드 그래프 CRUD + 노드 단위 버전 + E9 파생 라우트 (v3.0 확정 모델).

top-level `studio_nodes` — 1급 노드(character/event/scene/world/asset/work).
게이트: 조회 = require_studio_read, 생성·편집·삭제·버전 = require_pro (A-1).
프로젝트 종속 라우트(routes/nodes.py, projects.py)는 발행 파이프라인 이관까지 병존.
"""
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro, require_studio_read
from app.domains.studio.services.node_apply_service import StudioNodeApplyService
from app.domains.studio.services.node_asset_service import StudioNodeAssetService
from app.domains.studio.services.node_extract_service import StudioNodeExtractService
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.domains.studio.services.node_import_service import StudioNodeImportService
from app.domains.studio.services.node_publish_service import StudioNodePublishService
from app.domains.studio.services.node_translate_service import StudioNodeTranslateService
from app.domains.studio.services.rag_index_service import StudioRagIndexService
from app.domains.studio.services.upload_grant_service import StudioUploadGrantService
from app.models.studio import (
    StudioAssetGenerateRequest,
    StudioComicPublishRequest,
    StudioComicUploadGrantRequest,
    StudioEpisodeAddRequest,
    StudioGraphNodeCreateRequest,
    StudioGraphNodeUpdateRequest,
    StudioNodeExtractRequest,
    StudioNodeForkRequest,
    StudioReelPublishRequest,
    StudioReelUploadGrantRequest,
    StudioTranslateRequest,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/studio/nodes", tags=["studio-node-graph"])

_STATUS_BY_CODE = {
    "STUDIO_NODE_NOT_FOUND": 404,
    "STUDIO_NODE_CONFLICT": 409,
    "STUDIO_NODE_REFERENCED": 409,
}


def get_graph_service() -> StudioNodeGraphService:
    return StudioNodeGraphService(get_db())


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    status = _STATUS_BY_CODE.get(getattr(e, "code", None), 400)
    return HTTPException(status_code=status, detail=error_detail(e))


def _schedule_rag_index(background_tasks: BackgroundTasks, uid: str, node: dict) -> None:
    """scene/world 저장 시 임베딩 인덱싱 (v3.0 §5-5) — 응답을 막지 않는 부수 작업."""
    rag = StudioRagIndexService()
    if node.get("type") == "scene":
        background_tasks.add_task(rag.index_scene_node, node["node_id"])
    elif node.get("type") == "world":
        background_tasks.add_task(rag.index_world_node, uid, node)


@router.get("")
async def list_nodes(
    type: str | None = Query(default=None),
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return get_graph_service().list_nodes(current_user.uid, type)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("", status_code=201)
async def create_node(
    req: StudioGraphNodeCreateRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        node = get_graph_service().create_node(current_user.uid, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    _schedule_rag_index(background_tasks, current_user.uid, node)
    return node


@router.post("/extract", status_code=201)
async def extract_to_nodes(
    req: StudioNodeExtractRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """원문 → 노드 시드 생성 (character/scene/event + Work). AI 생성이라 require_pro.

    **등급 한도를 걸지 않는다 (총괄 확정 2026-08).** 앱 쪽 추출은
    `creator_limits`로 인물·사건 수를 조이는데, 여기는 그러지 않는다 — 조이는 축이
    Pro 구독이고, 그것을 통과한 작가에게 다시 등급으로 상한을 씌우지 않는다.
    요청값의 상한은 `StudioNodeExtractRequest`의 검증(인물 30·사건 100)뿐이다.

    앱과 다른 것이 눈에 띄어 "빠뜨렸다"고 보이기 쉬우므로 여기 적어 둔다.
    과금도 마찬가지로 없다 — 앱 쪽 추출도 크레딧을 받지 않는다(실측 2026-08).
    """
    try:
        result = await StudioNodeExtractService(get_db()).extract_to_nodes(
            current_user.uid,
            context=req.context,
            source_language=req.source_language,
            max_characters=req.max_characters,
            max_events=req.max_events,
            work_kind=req.work_kind,
            into_work_id=req.into_work_id,
        )
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    rag = StudioRagIndexService()
    for sid in result.get("scene_node_ids") or []:
        background_tasks.add_task(rag.index_scene_node, sid)
    return result


@router.post("/assets/generate", status_code=201)
async def generate_asset(
    req: StudioAssetGenerateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """AI 이미지 생성 → asset 노드 (보석 선차감·실패 환불)."""
    try:
        return await StudioNodeAssetService(get_db()).generate(current_user.uid, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{work_id}/episodes", status_code=201)
async def add_episode(
    work_id: str,
    req: StudioEpisodeAddRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """작품에 회차를 더한다 — 노드 세우기와 잇기를 **한 요청에서.**

    클라이언트가 둘로 나눠 하면 사이에서 끊길 때 미아가 남는다. 여기서는 잇지 못하면
    세운 것도 도로 지운다.
    """
    try:
        return StudioNodeGraphService(get_db()).add_episode(
            current_user.uid, work_id, req.title)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


# `/{node_id}` 앞에 둔다 — 한 조각 경로라 뒤에 두면 node_id로 먹힌다.
@router.get("/publications")
async def publications(
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """내 Work들이 낸 발행물의 지금 상태 (저작권 보류·앱 삭제·반응 수치)."""
    try:
        return StudioNodePublishService(get_db()).publications(current_user.uid)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{node_id}")
async def get_node(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return get_graph_service().get_node(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.patch("/{node_id}")
async def update_node(
    node_id: str,
    req: StudioGraphNodeUpdateRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        node = get_graph_service().update_node(current_user.uid, node_id, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    if req.data is not None:  # 내용 변경 시에만 재인덱싱 (order-only PATCH 제외)
        _schedule_rag_index(background_tasks, current_user.uid, node)
    return node


@router.post("/{node_id}/fork", status_code=201)
async def fork_node(
    node_id: str,
    req: StudioNodeForkRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        node = get_graph_service().fork_node(current_user.uid, node_id, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    _schedule_rag_index(background_tasks, current_user.uid, node)
    return node


@router.delete("/{node_id}")
async def delete_node(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        # 결정 5: 삭제 시 자동 해제. 마커를 남긴 채 Work를 지우면 그것을 내릴 주체가
        # 없어져 작가가 자기 발행물을 영영 편집할 수 없다.
        StudioNodePublishService(get_db()).release_if_linked(current_user.uid, node_id)
        get_graph_service().delete_node(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    return {"message": "노드가 삭제되었습니다.", "node_id": node_id}


# 버전 생성 라우트는 두지 않는다 (버전관리 확정안 §2). 버전은 경계 이벤트
# — 이관·발행·해제·복원 — 의 부수 효과로만 생긴다. 부를 수 있게 열어 두면
# 노드 문서 한 벌이 서브컬렉션에 무제한으로 쌓인다. 사용자 수동 스냅샷은 같은 §2가
# "지금 넣지 않는다"로 남겨 둔 항목이다.


@router.get("/{node_id}/versions")
async def list_versions(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return get_graph_service().list_versions(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{node_id}/versions/{version_no}")
async def read_version(
    node_id: str,
    version_no: int,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """그 판의 스냅샷. 복원 전에 무엇이 들어 있는지 보기 위한 것이다."""
    try:
        return get_graph_service().read_version(current_user.uid, node_id, version_no)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/versions/{version_no}/restore", status_code=201)
async def restore_version(
    node_id: str,
    version_no: int,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """그 판으로 되돌린다. **되돌리기 전에 지금 상태를 한 판 얼린다** — 잘못 눌렀을 때
    돌아올 자리가 없으면 그건 되돌리기가 아니라 덮어쓰기다."""
    try:
        return get_graph_service().restore_version(current_user.uid, node_id, version_no)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/publish/vn", status_code=201)
async def publish_vn(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """Work 노드 → contents_* 발행 (A-4 마커). 재발행은 기존 content_id 갱신."""
    try:
        return StudioNodePublishService(get_db()).publish(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/publish/ebook", status_code=201)
async def publish_ebook(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """Work 노드 → 전자책 (총괄 확정 2026-08). 평가 관문 없음 — 발행이 곧 등록.
    공개 전환은 여기 없다 — universe에서 작가가 한다."""
    try:
        return StudioNodePublishService(get_db()).publish_ebook(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/uploads/comic-pages", status_code=201)
async def grant_comic_page_uploads(
    node_id: str,
    req: StudioComicUploadGrantRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """웹툰 페이지를 올릴 자리 (업로드 스키마 v1 §2). 바이트는 이 서비스를 지나지 않는다 —
    서명한 PUT URL만 주고 브라우저가 GCS로 직접 올린다."""
    try:
        return StudioUploadGrantService(get_db(), get_graph_service()).grant_comic_pages(
            current_user.uid, node_id, req.sizes)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/publish/comic", status_code=201)
async def publish_comic(
    node_id: str,
    req: StudioComicPublishRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """Work 노드 → 웹툰. 페이지는 이미 올라와 있고, 여기서 확인한 뒤 발행한다.
    평가 관문 없음 — 발행이 곧 등록. 공개 전환은 universe에서 작가가 한다."""
    try:
        return StudioNodePublishService(get_db()).publish_comic(
            current_user.uid, node_id, req.session, req.page_count)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/uploads/reel-video", status_code=201)
async def grant_reel_video_upload(
    node_id: str,
    req: StudioReelUploadGrantRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """영상을 올릴 자리. 웹툰과 같은 길이고 파일이 하나일 뿐이다."""
    try:
        return StudioUploadGrantService(get_db(), get_graph_service()).grant_reel_video(
            current_user.uid, node_id, req.bytes, req.content_type)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/publish/reel", status_code=201)
async def publish_reel(
    node_id: str,
    req: StudioReelPublishRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """Work 노드 → 쇼츠. 길이는 작가 신고값으로 저장한다 — 서버가 재지 않는다."""
    try:
        result = StudioNodePublishService(get_db()).publish_reel(
            current_user.uid, node_id, req.session, req.content_type,
            req.declared_duration_seconds)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    # 경로를 센다. 폴백(MediaRecorder)을 지울지는 «몇 %가 새 길로 굽는가»가 정하고,
    # 그 답은 추측이 아니라 이 줄이 쌓여야 나온다(D-o).
    logger.info(
        "reel encoder: %s (%s, work=%s)", req.encoder or "unknown", req.content_type, node_id)
    return result


@router.post("/{node_id}/publish/evaluate")
async def evaluate_published(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """발행물 AI 평가 — 발행 → 평가 → 등록의 두 번째 관문(결정 3).

    쿨다운은 오류가 아니라 답이다: 지난 점수와 다음 가능 시각이 함께 온다."""
    try:
        return await StudioNodePublishService(get_db()).evaluate(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/publish/register")
async def register_published(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """작품등록(비공개) — 60점 이상. **공개 전환은 앱의 동작이다**(결정 28)."""
    try:
        return StudioNodePublishService(get_db()).register(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/import/candidates")
async def import_candidates(
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """이관 후보 — 내 작품 중 아직 Studio가 맡지 않은 것 (결정 5)."""
    try:
        return StudioNodeImportService(get_db()).candidates(current_user.uid)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/import/{content_id}", status_code=201)
async def import_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """이관 — 앱에서 만든 기존 콘텐츠를 노드 그래프로 되돌리고 A-4 마커를 세운다 (결정 5).

    이관 뒤 그 작품의 편집 원본은 Studio 하나이고, 재발행은 같은 content_id를 고친다."""
    try:
        return await StudioNodeImportService(get_db()).import_content(current_user.uid, content_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{node_id}/publish/diff")
async def publish_diff(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """다음 발행이 무엇을 바꾸는가 — 발행물과의 차이. 한 번도 발행하지 않았으면
    `first_publish`로 답한다(오류가 아니라 "전부 새것"이다)."""
    try:
        return StudioNodePublishService(get_db()).publish_diff(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/publish/release")
async def release_publication(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """해제 — A-4 마커를 내리고 Studio 연결을 끊는다 (결정 5).

    **만료한 구독자도 부를 수 있다**(`require_studio_read`). 해제는 작가에게 편집권을
    돌려주는 일이라, 구독이 끝났다고 막으면 작품이 잠긴 채로 남는다."""
    try:
        return StudioNodePublishService(get_db()).release(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{node_id}/ref-updates")
async def available_ref_updates(
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """Work의 참조 중 소스 최신 버전보다 뒤처진 것 (원본 소스 반영 후보)."""
    try:
        return StudioNodeApplyService(get_db()).available_updates(current_user.uid, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{node_id}/ref-updates/{ref_node_id}/diff")
async def preview_ref_update(
    node_id: str,
    ref_node_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return StudioNodeApplyService(get_db()).preview_update(current_user.uid, node_id, ref_node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/ref-updates/{ref_node_id}/apply")
async def apply_ref_update(
    node_id: str,
    ref_node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """opt-in: 참조 pin을 소스 최신 버전으로 갱신 (diff 반환)."""
    try:
        return StudioNodeApplyService(get_db()).apply_update(current_user.uid, node_id, ref_node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/{node_id}/translate", status_code=201)
async def translate_work(
    node_id: str,
    req: StudioTranslateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """Work 원문 → 대상 locale 초벌 번역 (translations 레이어, 보석 과금)."""
    try:
        return await StudioNodeTranslateService(get_db()).translate_work(
            current_user.uid, node_id, req.targets)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{node_id}/translations/{locale}")
async def work_translation(
    node_id: str,
    locale: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """그 locale의 번역 본문 (익스포트가 고른 순간에만 받아 간다).

    노드 응답에 실어 보내지 않는다 — 번역문은 원문만 한 덩어리라 목록·발행이
    그것을 매번 끌고 다니게 된다. 어떤 locale이 있는지는 work 노드의
    `translations_locales`에 있어서 화면은 이 호출 없이도 그려진다.
    """
    try:
        return {"locale": locale,
                "entries": get_graph_service().work_translation(
                    current_user.uid, node_id, locale)}
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{node_id}/character-state")
async def character_state(
    node_id: str,
    mode: str = Query(default="display", pattern="^(display|final)$"),
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return get_graph_service().character_state(current_user.uid, node_id, mode)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
