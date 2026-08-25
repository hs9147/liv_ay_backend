"""쇼츠 열람·공개 라우트 — **⑤ universe-api에만 마운트한다.**

`ebooks.py`·`comics.py`와 같은 모양이다. 다른 것은 본문이 영상 한 개라는 것뿐이다.

**길이·비율은 작가 신고값이다**(업로드 스키마 v1 §4). 서버가 파일을 디코딩하지 않아
확인할 수 없고, 이름이 그것을 밝힌다(`declared_duration_seconds`).

**이 라우터가 없는 동안 발행된 쇼츠는 아무도 볼 수 없었다.** studio가 `reels`에
쓰고 있었고 `ReelService.browse`도 있었지만 부르는 자리가 없었다. 발행은 성공하고,
데이터는 쌓이고, 어디서도 실패가 나지 않는다.

**비로그인으로 읽힌다** — community·전자책·웹툰과 같은 태도(결정 33). 내 목록·공개
전환은 신원이 규칙의 일부라 인증이다.
"""
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.content.services.reel_service import ReelService
from app.models.content import WorkVisibilityRequest

router = APIRouter(prefix="/reels", tags=["reels"])


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    status = 404 if getattr(e, "code", None) == "REEL_NOT_FOUND" else 400
    return HTTPException(status_code=status, detail=error_detail(e))


# `/me`는 `/{content_id}` 앞에 둔다 — 한 조각 경로라 뒤에 두면 content_id="me"로 먹힌다.
@router.get("/me")
async def my_reels(current_user: AuthenticatedUser = Depends(get_current_user)):
    """내가 낸 쇼츠 전부 — 공개 스위치를 여는 자리."""
    return ReelService(get_db()).mine(current_user.uid)


@router.patch("/{content_id}/visibility")
async def set_visibility(
    content_id: str,
    req: WorkVisibilityRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """공개 전환. 그 쇼츠의 작가만 할 수 있다."""
    try:
        return ReelService(get_db()).set_public(current_user.uid, content_id, req.is_public)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("")
async def browse(limit: int = Query(default=50, ge=1, le=100)):
    """공개된 쇼츠 최신순 — reels 탭 랜딩."""
    return ReelService(get_db()).browse(limit)


@router.get("/{content_id}")
async def read(content_id: str):
    """쇼츠 한 편 — 영상 주소 포함. 공개가 아니면 없는 것으로 답한다."""
    try:
        return ReelService(get_db()).read(content_id)
    except ValueError as e:
        raise _http_error(e)
