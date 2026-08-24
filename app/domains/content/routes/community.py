"""community 열람 라우트 — 작가 페이지·작품 페이지 (universe 결정 21).

**⑤ universe-api에만 마운트한다.** app-api는 이미 `/content/*`로 자기 열람 표면을 갖고
있으므로 여기 것을 붙이면 같은 스키마에 두 번째 표면이 생긴다 — 결정 32가 막는 것이
정확히 그것이다. 구현은 하나(`community_service`)이고, 어느 단위가 서비스할지는 이
파일이 아니라 entrypoint가 정한다.

**비로그인으로 읽힌다** (총괄 확정 2026-08). 같은 `contents_public`을 읽는 app-api의
`/content/list`가 `get_current_user_optional`이라, 여기만 인증을 요구하면 한 스키마에
인증 태도가 둘이 된다. 내보내는 것이 공개 투영뿐이라 신원이 답을 바꾸지 않으므로
의존성 자체를 두지 않는다 — 쓰지 않는 `current_user`를 받아 두는 것은 "언젠가 쓸지도"
이상의 뜻이 없다. **평가와 패키지 수신은 그대로 인증이다**: 신원이 규칙의 일부고
(한 사람당 한 번, 작가 제외), 패키지는 주인 판정에 uid를 쓴다.
"""
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.content.services.comment_service import CommentService
from app.domains.content.services.community_service import CommunityService
from app.models.content import CommentCreateRequest, CommentSettingsRequest

router = APIRouter(prefix="/community", tags=["community"])


_NOT_FOUND = {"CONTENT_NOT_FOUND", "COMMENT_NOT_FOUND"}
# 작가가 닫아 둔 표면에 쓰는 것은 잘못된 요청이 아니라 **거절**이다. 400으로 답하면
# 앱은 "입력이 틀렸다"로 그린다.
_FORBIDDEN = {"COMMENTS_DISABLED"}


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    code = getattr(e, "code", None)
    status = 404 if code in _NOT_FOUND else 403 if code in _FORBIDDEN else 400
    return HTTPException(status_code=status, detail=error_detail(e))


@router.get("/authors/{author_uid}")
async def author_page(
    author_uid: str,
    limit: int = Query(default=50, ge=1, le=100),
):
    """작가가 공개한 작품들. 작품이 없어도 빈 페이지를 준다 — 발행을 내린 작가와
    존재하지 않는 작가는 구분할 수 없다."""
    return CommunityService(get_db()).author_page(author_uid, limit)


@router.get("/works")
async def browse_works(limit: int = Query(default=50, ge=1, le=100)):
    """커뮤니티 탭 첫 화면 — 작가 지정 없이 공개된 작품 최신순.

    한 조각 더 있는 `/works/{content_id}`와 경로 세그먼트 수가 달라 겹치지 않는다
    (선언 순서 무관) — `/nodes/publications` 대 `/nodes/{node_id}`와는 다른 상황이다.
    """
    return CommunityService(get_db()).browse(limit)


@router.get("/works/{content_id}")
async def work_page(content_id: str):
    """작품 페이지. 공개되지 않은 작품은 **없는 것으로 답한다.**"""
    try:
        return CommunityService(get_db()).work_page(content_id)
    except ValueError as e:
        raise _http_error(e)


# ── 덧글 (총괄 확정 2026-08 — 작가가 켠 표면에서만) ───────────
#
# 읽기는 비로그인, 쓰기는 로그인. 열람 표면이 이미 그 태도이고, 덧글은 그 페이지의
# 일부다 — 신원은 **쓸 때** 규칙의 일부가 된다(누가 썼는지 남고, 지울 사람이 정해진다).


@router.get("/authors/{author_uid}/comments")
async def author_comments(author_uid: str):
    """작가 페이지 덧글. 꺼져 있으면 `enabled: false`로 답한다 — 빈 목록이 아니다."""
    try:
        return CommentService(get_db()).list_comments("author", author_uid)
    except ValueError as e:
        raise _http_error(e)


@router.post("/authors/{author_uid}/comments", status_code=201)
async def post_author_comment(
    author_uid: str,
    req: CommentCreateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return CommentService(get_db()).add_comment(
            current_user.uid, "author", author_uid, req.body)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/works/{content_id}/comments")
async def work_comments(content_id: str):
    """작품 페이지 덧글. 열람할 수 없는 작품은 페이지와 같이 404다."""
    try:
        return CommentService(get_db()).list_comments("work", content_id)
    except ValueError as e:
        raise _http_error(e)


@router.post("/works/{content_id}/comments", status_code=201)
async def post_work_comment(
    content_id: str,
    req: CommentCreateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return CommentService(get_db()).add_comment(
            current_user.uid, "work", content_id, req.body)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.delete("/comments/{comment_id}")
async def delete_comment(
    comment_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """쓴 사람, 또는 그 표면의 주인이 지운다."""
    try:
        return CommentService(get_db()).delete_comment(current_user.uid, comment_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/me/comment-settings")
async def get_comment_settings(current_user: AuthenticatedUser = Depends(get_current_user)):
    """내가 어느 표면을 열어 뒀는가. 설정한 적이 없으면 둘 다 꺼짐이다."""
    return CommentService(get_db()).settings_of(current_user.uid)


@router.put("/me/comment-settings")
async def put_comment_settings(
    req: CommentSettingsRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    return CommentService(get_db()).set_settings(
        current_user.uid, req.author_page, req.work_pages)
