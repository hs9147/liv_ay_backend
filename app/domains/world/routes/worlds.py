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
    WorldOccupancyMismatch,
    WorldOccupied,
    WorldRegistryService,
    WorldUnloaded,
)
from app.models.world import WorldEnterResult, WorldRecord, WorldRegisterRequest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/world/worlds", tags=["world-registry"])

_STATUS_BY_CODE = {
    "WORLD_NOT_FOUND": 404,
    "WORLD_FORBIDDEN": 403,
    "WORLD_UNLOADED": 409,
    "WORLD_OCCUPIED": 409,
    "WORLD_OCCUPANCY_MISMATCH": 409,
    "WORLD_SESSION_NOT_FOUND": 404,
    "WORLD_SESSION_FORBIDDEN": 403,
    "WORLD_SCENE_NOT_READY": 409,
    "WORLD_REGION_CHOICE_INVALID": 502,
    "WORLD_SCENE_PAYLOAD_INVALID": 500,
}

_REGISTRY_ERRORS = (WorldNotFound, WorldForbidden, WorldUnloaded, WorldOccupied,
                    WorldOccupancyMismatch)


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
    except _REGISTRY_ERRORS as e:
        raise http_error(e)


@router.get("/{world_id}", response_model=WorldRecord)
async def get_world(
    world_id: str,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldRegistryService = Depends(get_registry_service),
):
    try:
        return service.require_may_enter(world_id, user.uid)
    except _REGISTRY_ERRORS as e:
        raise http_error(e)


# ── 재실·lifecycle ──


@router.post("/{world_id}/enter", response_model=WorldEnterResult)
async def enter_world(
    world_id: str,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldRegistryService = Depends(get_registry_service),
):
    """세계에 들어간다. 다른 세계에 있었으면 그 세계에서 빠진다 — 그것이 이동이다.

    하역된 세계는 409 `WORLD_UNLOADED`다. 부활이 먼저다 (D-3 ②) — 스냅샷을 들고 있는
    쪽이 런타임이므로 서버가 대신 부활시킬 수 없다.
    """
    try:
        return service.enter(world_id, user.uid)
    except _REGISTRY_ERRORS as e:
        raise http_error(e)


@router.post("/{world_id}/leave")
async def leave_world(
    world_id: str,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldRegistryService = Depends(get_registry_service),
):
    try:
        return {"leftWorldId": service.leave(world_id, user.uid)}
    except _REGISTRY_ERRORS as e:
        raise http_error(e)


@router.post("/{world_id}/unload", response_model=WorldRecord)
async def unload_world(
    world_id: str,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldRegistryService = Depends(get_registry_service),
):
    """하역을 기록한다. 재실자가 있으면 409 — 안에 있는 존재가 함께 사라진다."""
    try:
        return service.unload(world_id, user.uid)
    except _REGISTRY_ERRORS as e:
        raise http_error(e)


@router.post("/{world_id}/revive", response_model=WorldRecord)
async def revive_world(
    world_id: str,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldRegistryService = Depends(get_registry_service),
):
    try:
        return service.revive(world_id, user.uid)
    except _REGISTRY_ERRORS as e:
        raise http_error(e)
