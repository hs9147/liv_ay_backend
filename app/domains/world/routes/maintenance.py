"""하역 정책 조회 — 무엇을 내릴지 서버가 고른다 (liv_ay_world K-11).

**고르기만 한다.** 스냅샷을 들고 있는 쪽이 런타임이므로(`WorldArchive.Unload`) 실행은
클라이언트이고, 내린 뒤 `POST /world/worlds/{worldId}/unload`로 보고한다. 여기서 바로
내리지 않는 이유가 그것이다 — 서버는 무엇을 들고 있는지 모른다.
"""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query

from app.core.dependencies import AuthenticatedUser
from app.domains.world.deps import require_world_operator
from app.domains.world.routes.worlds import get_registry_service
from app.domains.world.services.registry_service import WorldRegistryService
from app.models.world import WorldUnloadPlan

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/world/maintenance", tags=["world-maintenance"])


@router.get("/unload-candidates", response_model=WorldUnloadPlan)
async def unload_candidates(
    idle_after_seconds: int = Query(3600, ge=60),
    limit: int = Query(50, ge=1, le=500),
    user: AuthenticatedUser = Depends(require_world_operator),
    registry: WorldRegistryService = Depends(get_registry_service),
):
    return registry.unload_candidates(
        datetime.now(timezone.utc), idle_after_seconds, limit)
