"""세계 레지스트리 라우트 (D-3).

등록·조회만 둔다. 하역·부활·이동은 뒤 슬라이스다.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.world.deps import require_world_actor
from app.domains.world.services.registry_service import (
    WorldForbidden,
    WorldNotFound,
    WorldRegistryService,
)
from app.models.world import WorldRecord, WorldRegisterRequest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/world/worlds", tags=["world-registry"])

_STATUS_BY_CODE = {"WORLD_NOT_FOUND": 404, "WORLD_FORBIDDEN": 403}


def get_registry_service() -> WorldRegistryService:
    return WorldRegistryService(get_db())


def http_error(e: Exception) -> HTTPException:
    code = getattr(e, "code", None)
    return HTTPException(status_code=_STATUS_BY_CODE.get(code, 500), detail=error_detail(e))


@router.post("", response_model=WorldRecord)
async def register_world(
    body: WorldRegisterRequest,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldRegistryService = Depends(get_registry_service),
):
    try:
        return service.register(body.worldId, user.uid, body.visibility, body.parentWorldId)
    except (WorldNotFound, WorldForbidden) as e:
        raise http_error(e)


@router.get("/{world_id}", response_model=WorldRecord)
async def get_world(
    world_id: str,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldRegistryService = Depends(get_registry_service),
):
    try:
        return service.require_may_enter(world_id, user.uid)
    except (WorldNotFound, WorldForbidden) as e:
        raise http_error(e)
