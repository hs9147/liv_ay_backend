"""Source Content 노드 CRUD + 구조 추출 라우트 (M4 — FR-1.1).

게이트: 조회 = require_studio_read, 생성·편집·삭제·추출 = require_pro (A-1).
"""
import logging

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro, require_studio_read
from app.domains.studio.services.extract_service import StudioExtractService
from app.domains.studio.services.node_service import StudioNodeService
from app.models.studio import (
    StudioAssetGenerateRequest,
    StudioExtractRequest,
    StudioNodeCreateRequest,
    StudioNodeUpdateRequest,
    StudioTranslateRequest,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/studio", tags=["studio-nodes"])

_STATUS_BY_CODE = {
    "STUDIO_PROJECT_NOT_FOUND": 404,
    "STUDIO_NODE_NOT_FOUND": 404,
    "STUDIO_VERSION_NOT_FOUND": 404,
    "STUDIO_NODE_CONFLICT": 409,
    "STUDIO_NODE_REFERENCED": 409,
    "STUDIO_PROJECT_NOT_ARCHIVED": 409,
}


def get_node_service() -> StudioNodeService:
    return StudioNodeService(get_db())


def get_extract_service() -> StudioExtractService:
    return StudioExtractService(get_db())


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    status = _STATUS_BY_CODE.get(getattr(e, "code", None), 400)
    return HTTPException(status_code=status, detail=error_detail(e))


@router.get("/projects/{project_id}/nodes")
async def list_nodes(
    project_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return get_node_service().list_nodes(current_user.uid, project_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/projects/{project_id}/nodes", status_code=201)
async def create_node(
    project_id: str,
    req: StudioNodeCreateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        return get_node_service().create_node(current_user.uid, project_id, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/projects/{project_id}/nodes/{node_id}")
async def get_node(
    project_id: str,
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return get_node_service().get_node(current_user.uid, project_id, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.patch("/projects/{project_id}/nodes/{node_id}")
async def update_node(
    project_id: str,
    node_id: str,
    req: StudioNodeUpdateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        return get_node_service().update_node(current_user.uid, project_id, node_id, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.delete("/projects/{project_id}/nodes/{node_id}")
async def delete_node(
    project_id: str,
    node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        get_node_service().delete_node(current_user.uid, project_id, node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    return {"message": "노드가 삭제되었습니다.", "node_id": node_id}


@router.post("/projects/{project_id}/stories/{story_node_id}/translate")
async def translate_story(
    project_id: str,
    story_node_id: str,
    req: StudioTranslateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """번역 초벌 생성 (I3) — 대상 locale의 빈 필드만 채운다 (수동 오버라이드 보존).
    locale당 보석 2 선차감, 실패 시 환불. 긴 AI 호출."""
    from app.domains.studio.services.translate_service import StudioTranslateService
    try:
        return await StudioTranslateService(get_db()).translate_story(
            current_user.uid, project_id, story_node_id, req.target_locales)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/projects/{project_id}/stories/{story_node_id}/publish/vn")
async def publish_vn(
    project_id: str,
    story_node_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """VN 퍼블리시 (M5) — 매핑 명세 v1.0 파이프라인. 도착 상태는 saved,
    이후 평가·등록·공개는 기존 앱 게이트 그대로."""
    from app.domains.studio.services.vn_publish_service import StudioVnPublishService
    try:
        return await StudioVnPublishService(get_db()).publish(
            current_user.uid, project_id, story_node_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/projects/{project_id}/export-snapshot")
async def export_snapshot(
    project_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """클라 익스포터 입력 스냅샷 (직렬화 모듈 공용 — 만료자도 다운로드 허용).
    마지막 버전 이후 변경분이 있으면 export 버전을 생성한다 (dedup — 버전관리 §2)."""
    from app.domains.studio.services.serializer import serialize_project
    from app.domains.studio.services.version_service import StudioVersionService
    svc = get_node_service()
    try:
        project = svc._get_owned_project(current_user.uid, project_id)
        nodes = [d.to_dict() for d in svc._nodes_ref(project_id).stream()]
        versions = StudioVersionService(get_db())
        latest = versions.latest_version(project_id)
        if latest and latest.get("source_updated_at") == project.get("updated_at"):
            version_no = latest["version_no"]
        else:
            version_no = versions.create_version(
                current_user.uid, project_id, "export", project, nodes)["version_no"]
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    return {**serialize_project(project, nodes), "version_no": version_no}


@router.get("/projects/{project_id}/versions")
async def list_versions(
    project_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    from app.domains.studio.services.version_service import StudioVersionService
    svc = get_node_service()
    try:
        svc._get_owned_project(current_user.uid, project_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    metas = [d.to_dict() for d in StudioVersionService(get_db())._versions_ref(project_id).stream()]
    metas.sort(key=lambda m: m.get("version_no", 0), reverse=True)
    return metas


@router.post("/projects/{project_id}/versions/{version_no}/restore")
async def restore_version(
    project_id: str,
    version_no: int,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """버전 복원 — 복원 전 현재 상태 자동 백업, 발행물 무영향 (버전관리 §4)."""
    from app.domains.studio.services.lifecycle_service import StudioLifecycleService
    try:
        return StudioLifecycleService(get_db()).restore_version(
            current_user.uid, project_id, version_no)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/projects/{project_id}/lifecycle/restore")
async def restore_archived_project(
    project_id: str,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """재구독 복원 (A-2 ②)."""
    from app.domains.studio.services.lifecycle_service import StudioLifecycleService
    try:
        return StudioLifecycleService(get_db()).restore_archived(current_user.uid, project_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/projects/{project_id}/assets/generate", status_code=201)
async def generate_asset(
    project_id: str,
    req: StudioAssetGenerateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """AI 에셋 생성 — 보석 선차감·실패 환불 (C10, NFR-1). 긴 AI 호출."""
    from app.domains.studio.services.asset_service import StudioAssetService
    try:
        return await StudioAssetService(get_db()).generate(current_user.uid, project_id, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/projects/{project_id}/stories/{story_node_id}/extract")
async def extract_into_story(
    project_id: str,
    story_node_id: str,
    req: StudioExtractRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """설정문 붙여넣기 → 구조 생성. 기존 추출 서비스 중계 (긴 AI 호출)."""
    from app.shared.content_structure_extract_service import (
        ContentStructureExtractionError,
    )
    try:
        return await get_extract_service().extract_into_story(
            current_user.uid,
            project_id,
            story_node_id,
            context=req.context,
            source_language=req.source_language,
            max_characters=req.max_characters,
            max_events=req.max_events,
        )
    except ContentStructureExtractionError as e:
        raise HTTPException(status_code=502, detail=error_detail(e))
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
