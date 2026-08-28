"""Studio 운영 라우트 — 사람이 아니라 스케줄러가 부른다.

`/admin/execute-withdrawals`(app-api)와 같은 계열이다: 어드민 게이트 + Cloud Scheduler
매시간. 새 인증 장치를 만들지 않는다.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser, get_admin_user
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.services.archive_service import StudioArchiveService
from app.domains.studio.services.purge_service import StudioPurgeService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/studio/admin", tags=["studio-admin"])


@router.post("/purge-studio-data")
async def purge_studio_data(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """탈퇴 표식이 붙은 작가들의 Studio 데이터 삭제 (A-2 즉시 삭제).

    - Cloud Scheduler: 매시간 호출
    - app-api의 탈퇴 실행이 users 문서에 남긴 `studio_purge_requested_at`을 읽는다
    - 남은 사람은 다음 시간에 잇는다 (응답의 `remaining`)
    """
    try:
        return StudioPurgeService(get_db()).run_withdrawn_cohort()
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/archive-expired")
async def archive_expired(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """만료 +1개월이 지난 작가의 Studio 데이터를 GCS로 이관 (A-2 ②).

    - Cloud Scheduler: 매시간 호출
    - 이관본이 `studio_archive/` 아래 생기고, 1년 뒤 lifecycle 규칙이 지운다(③)
    - 그림은 지우지 않고 Archive 클래스로 내린다 — 재구독하면 돌려줘야 한다
    """
    try:
        return StudioArchiveService(get_db()).run_expired_cohort()
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
