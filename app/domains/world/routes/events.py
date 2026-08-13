"""liv_ay_world 이벤트 보고 수신 (D-1).

계약 정본은 liv_ay_world 저장소의 `schemas/story-adapter/event-report.schema.json`.
보내는 쪽은 Unity 앱 셸이고, 여기가 그 한 홉의 끝이다 — story_manager까지는 공유 데이터
계층을 통해 간다 (서비스 간 동기 호출 금지).
"""
import logging

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.world.deps import require_world_actor
from app.domains.world.routes.worlds import get_registry_service, http_error
from app.domains.world.services.event_report_service import WorldEventReportService
from app.domains.world.services.registry_service import (
    WorldForbidden,
    WorldNotFound,
    WorldRegistryService,
)
from app.models.world import WorldEventReport, WorldEventReportResult

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/world", tags=["world-events"])


def get_event_report_service() -> WorldEventReportService:
    return WorldEventReportService(get_db())


@router.post("/event-reports", response_model=WorldEventReportResult)
async def post_event_report(
    report: WorldEventReport,
    user: AuthenticatedUser = Depends(require_world_actor),
    service: WorldEventReportService = Depends(get_event_report_service),
    registry: WorldRegistryService = Depends(get_registry_service),
):
    if report.toSeq < report.fromSeq:
        raise HTTPException(
            status_code=400,
            detail={"code": "WORLD_REPORT_RANGE_INVALID", "params": {}},
        )
    # 세계 안에 있을 수 있는 자만 그 세계의 사건을 보고한다 (D-3 ③)
    try:
        registry.require_may_enter(report.worldId, user.uid)
    except (WorldNotFound, WorldForbidden) as e:
        raise http_error(e)
    try:
        return service.ingest(report, user.uid)
    except Exception as e:
        logger.exception("world event report ingest failed: %s", report.worldId)
        raise HTTPException(status_code=500, detail=error_detail(e))
