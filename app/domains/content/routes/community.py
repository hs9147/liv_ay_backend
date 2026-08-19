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
from fastapi import APIRouter, HTTPException, Query

from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.content.services.community_service import CommunityService

router = APIRouter(prefix="/community", tags=["community"])


def _http_error(e: Exception) -> HTTPException:
    status = 404 if getattr(e, "code", None) == "CONTENT_NOT_FOUND" else 400
    return HTTPException(status_code=status, detail=error_detail(e))


@router.get("/authors/{author_uid}")
async def author_page(
    author_uid: str,
    limit: int = Query(default=50, ge=1, le=100),
):
    """작가가 공개한 작품들. 작품이 없어도 빈 페이지를 준다 — 발행을 내린 작가와
    존재하지 않는 작가는 구분할 수 없다."""
    return CommunityService(get_db()).author_page(author_uid, limit)


@router.get("/works/{content_id}")
async def work_page(content_id: str):
    """작품 페이지. 공개되지 않은 작품은 **없는 것으로 답한다.**"""
    try:
        return CommunityService(get_db()).work_page(content_id)
    except ValueError as e:
        raise _http_error(e)
