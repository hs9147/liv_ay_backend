"""liv_ay_world 장면 payload 제공.

계약 정본은 liv_ay_world 저장소의 `schemas/story-adapter/scene-payload.schema.json`.
받는 쪽은 Unity 앱 셸이고 그것을 `StoryAdapter.ApplyScene`에 넘긴다 (D-10 — 망은 앱 셸이
전담한다).

**읽기 전용이다.** 턴을 진행시키지 않는다 — 진행은 게임 API의 일이고, 여기는 "지금 이
세션의 세계가 어떤 모양인가"에만 답한다.
"""
import logging

from fastapi import APIRouter, Depends

from app.core.dependencies import AuthenticatedUser
from app.core.firebase import get_db
from app.domains.world.deps import require_world_actor
from app.domains.world.routes.worlds import http_error
from app.domains.world.services.scene_projection_service import (
    WorldSceneProjectionService,
)
from app.models.world import WorldScenePayloadRequest
from app.shared.vertex_ai_service import VertexAIService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/world", tags=["world-scenes"])


def get_projection_service() -> WorldSceneProjectionService:
    return WorldSceneProjectionService(get_db(), VertexAIService())


@router.post("/scene-payload")
async def post_scene_payload(
    body: WorldScenePayloadRequest,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldSceneProjectionService = Depends(get_projection_service),
):
    """세션의 현재 장면을 ScenePayload로 준다.

    응답 모델을 두지 않는다 — 정본이 liv_ay_world의 JSON Schema이고, 여기에 두 번째
    형태 선언을 만들면 둘이 갈릴 때 어느 쪽이 맞는지 판단할 근거가 없다.
    """
    try:
        return await service.project(
            body.sessionId, user.uid, [r.model_dump() for r in body.regions])
    except Exception as e:
        raise http_error(e)
