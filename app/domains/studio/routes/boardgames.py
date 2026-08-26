"""보드게임 프로젝트 CRUD 라우트 (boardgame-runtime-final §5).

게이트는 노드 그래프와 동일: 조회 = require_studio_read, 생성·편집·삭제 = require_pro.
definition은 불투명 초안 — 서버 검증은 소유권·충돌·크기뿐 (서비스 참조).
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro, require_studio_read
from app.domains.studio.services.boardgame_pnp_service import BoardgamePnpService
from app.domains.studio.services.boardgame_publish_service import BoardgamePublishService
from app.domains.studio.services.boardgame_service import StudioBoardgameService
from app.domains.studio.services.boardgame_import_service import BoardgameImportService
from app.models.studio import (
    StudioBoardgameCreateRequest,
    StudioBoardgameImportRequest,
    StudioBoardgameUpdateRequest,
    StudioBoardgameVisibilityRequest,
)

router = APIRouter(prefix="/studio/boardgames", tags=["studio-boardgames"])

_STATUS_BY_CODE = {
    "STUDIO_BOARDGAME_NOT_FOUND": 404,
    "STUDIO_BOARDGAME_CONFLICT": 409,
    "STUDIO_BOARDGAME_INVALID": 422,
    "STUDIO_BOARDGAME_NOT_PUBLISHED": 409,
}


def get_service() -> StudioBoardgameService:
    return StudioBoardgameService(get_db())


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    status = _STATUS_BY_CODE.get(getattr(e, "code", None), 400)
    return HTTPException(status_code=status, detail=error_detail(e))


@router.get("")
async def list_games(current_user: AuthenticatedUser = Depends(require_studio_read)):
    try:
        return get_service().list_games(current_user.uid)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("", status_code=201)
async def create_game(
    req: StudioBoardgameCreateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        return get_service().create_game(current_user.uid, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/import")
async def import_from_rulebook(
    req: StudioBoardgameImportRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """룰북 산문 → Game Definition 초안.

    **저장하지 않는다.** 초안을 돌려줄 뿐이고, 작가가 편집기에서 보고 고친 뒤 기존
    경로로 저장한다. 여기서 프로젝트를 만들어 버리면 "모델이 만든 것"과 "작가가
    받아들인 것"이 저장소에서 구분되지 않는다.

    결함(`faults`)이 비어 있어도 **맞다는 뜻이 아니다.** 스키마를 통과한 정의가 작가의
    게임인지는 사람만 안다 — 화면이 이 결과를 룰북으로 되돌려 원문과 나란히 놓는 것이
    수용 검사다.

    생성 권한을 그대로 쓴다(require_pro): 결과물이 프로젝트가 되는 길목이고, 모델 호출은
    공짜가 아니다.
    """
    service = BoardgameImportService()
    return await service.from_rulebook(
        req.rulebook, req.locale,
        previous=req.previous.model_dump() if req.previous else None,
    )


@router.get("/{game_id}")
async def get_game(game_id: str, current_user: AuthenticatedUser = Depends(require_studio_read)):
    try:
        return get_service().get_game(current_user.uid, game_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.put("/{game_id}")
async def update_game(
    game_id: str,
    req: StudioBoardgameUpdateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        return get_service().update_game(current_user.uid, game_id, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{game_id}/print")
async def print_and_play(
    game_id: str,
    locale: str = Query(default="ko"),
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """Print & Play PDF — 디지털과 실물이 같은 Definition에서 나온다 (상위 사양 §5.4).

    조회 게이트인 이유: 이미 저장된 자기 정의를 인쇄하는 것이라 새로 만드는 것이 없다.
    깨진 초안도 저장되는 저장소이므로 렌더러는 없는 절을 그냥 건너뛴다 — 인쇄가
    실패하는 것보다 불완전한 시트가 나오는 편이 작가에게 쓸모 있다.
    """
    try:
        game = get_service().get_game(current_user.uid, game_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    pdf = BoardgamePnpService(locale=locale).render(game.get("definition") or {})
    filename = f"{game.get('name') or game_id}.pdf".replace('"', "")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{game_id}/publish", status_code=201)
async def publish_game(game_id: str, current_user: AuthenticatedUser = Depends(require_pro)):
    """초안을 불변 패키지 버전으로 굳힌다 — 런타임이 받는 것은 이것뿐이다.

    초안 저장과 달리 여기서는 계약 스키마를 검사하고, 위반이 있으면 422로 거절한다
    (서비스 참조). 다시 발행하면 버전이 하나 올라가고, 이전 버전 문서는 그대로 남는다.
    """
    try:
        return BoardgamePublishService(get_db()).publish(current_user.uid, game_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.put("/{game_id}/visibility")
async def set_visibility(
    game_id: str,
    req: StudioBoardgameVisibilityRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """공개 전환. 발행과 별개다 — 발행해도 기본은 비공개이고, 게임 섹션에 뜨는 것은
    여기서 공개로 바꾼 작업뿐이다. 발행하지 않은 작업은 가리킬 판이 없어 공개할 수 없다.
    """
    try:
        return BoardgamePublishService(get_db()).set_visibility(
            current_user.uid, game_id, req.visibility)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.delete("/{game_id}", status_code=204)
async def delete_game(game_id: str, current_user: AuthenticatedUser = Depends(require_pro)):
    try:
        get_service().delete_game(current_user.uid, game_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
