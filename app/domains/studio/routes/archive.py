"""재구독 복원 (A-2 ② "재구독 시 복원 제공") — 작가 본인이 부른다.

`require_pro`인 이유: 되살리기는 재구독한 사람에게 주는 것이다. 만료 상태로 부를 수
있으면 ①(읽기 전용)을 우회해 편집 가능한 상태로 되돌아간다.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro, require_studio_read
from app.domains.studio.services.archive_service import StudioArchiveService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/studio/archive", tags=["studio-archive"])


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    return HTTPException(status_code=400, detail=error_detail(e))


@router.get("")
async def read_archive(
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    """되살릴 것이 있는가. 만료 중에도 보인다 — 복원 버튼을 그릴지 정하는 값이다."""
    try:
        return StudioArchiveService(get_db()).has_archive(current_user.uid)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.post("/restore")
async def restore_archive(
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """이관본을 되살린다. 지금 노드가 하나라도 있으면 거절한다 — 덮어쓰기라서다."""
    try:
        return StudioArchiveService(get_db()).restore_owner(current_user.uid)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
