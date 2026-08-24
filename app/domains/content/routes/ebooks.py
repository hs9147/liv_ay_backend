"""전자책 열람·공개 라우트 — **⑤ universe-api에만 마운트한다.**

발행은 studio-api(`/studio/nodes/{id}/publish/ebook`)에서 한다. 읽기·공개 전환은
여기다 — 읽는 앱이 universe라서 그 자리로 갔다. VN이 공개 전환을 frontend에 두는
것(결정 28)과 같은 배치이고, 앱만 다르다.

**비로그인으로 읽힌다** — community와 같은 태도(총괄 확정 2026-08, 결정 33). 내 책
목록·공개 전환은 신원이 규칙의 일부라 인증이다.
"""
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.content.services.ebook_service import EbookService
from app.models.content import EbookVisibilityRequest

router = APIRouter(prefix="/ebooks", tags=["ebooks"])


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    status = 404 if getattr(e, "code", None) == "EBOOK_NOT_FOUND" else 400
    return HTTPException(status_code=status, detail=error_detail(e))


# `/me`는 `/{content_id}` 앞에 둔다 — 한 조각 경로라 뒤에 두면 content_id="me"로 먹힌다
# (`/nodes/publications` 대 `/nodes/{node_id}`와 같은 자리).
@router.get("/me")
async def my_books(current_user: AuthenticatedUser = Depends(get_current_user)):
    """내가 낸 전자책 전부 — 공개 스위치를 여는 자리."""
    return EbookService(get_db()).my_books(current_user.uid)


@router.patch("/{content_id}/visibility")
async def set_visibility(
    content_id: str,
    req: EbookVisibilityRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """공개 전환. 그 책의 작가만 할 수 있다."""
    try:
        return EbookService(get_db()).set_public(current_user.uid, content_id, req.is_public)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("")
async def browse(limit: int = Query(default=50, ge=1, le=100)):
    """공개된 전자책 최신순 — books 탭 랜딩."""
    return EbookService(get_db()).browse(limit)


@router.get("/{content_id}")
async def read(content_id: str):
    """책 한 권 — 챕터 포함. 공개가 아니면 없는 것으로 답한다."""
    try:
        return EbookService(get_db()).read(content_id)
    except ValueError as e:
        raise _http_error(e)
