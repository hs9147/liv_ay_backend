"""보드게임 프로젝트 CRUD 라우트 (boardgame-runtime-final §5).

게이트는 노드 그래프와 동일: 조회 = require_studio_read, 생성·편집·삭제 = require_pro.
definition은 불투명 초안 — 서버 검증은 소유권·충돌·크기뿐 (서비스 참조).
"""
from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro, require_studio_read
from app.domains.studio.services.boardgame_service import StudioBoardgameService
from app.models.studio import (
    StudioBoardgameCreateRequest,
    StudioBoardgameUpdateRequest,
)

router = APIRouter(prefix="/studio/boardgames", tags=["studio-boardgames"])

_STATUS_BY_CODE = {
    "STUDIO_BOARDGAME_NOT_FOUND": 404,
    "STUDIO_BOARDGAME_CONFLICT": 409,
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


@router.delete("/{game_id}", status_code=204)
async def delete_game(game_id: str, current_user: AuthenticatedUser = Depends(require_pro)):
    try:
        get_service().delete_game(current_user.uid, game_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
