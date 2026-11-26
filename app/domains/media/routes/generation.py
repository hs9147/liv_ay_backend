"""생성 엔드포인트 — **경로는 옛것 그대로, 코드는 media 것으로.**

이 셋은 원래 `game`·`content` 라우터 안에 있었다. 하는 일은 전부 AI 생성이라 media의
것인데, 거기 있는 바람에 두 도메인이 media 서비스를 in-process로 부르고 있었다
(`.importlinter` 동결 목록). 그 import가 남아 있는 한 app-api 이미지는
`requirements/media.txt`를 못 던다.

**경로를 바꾸지 않았다.** 배포된 앱이 이미 이 주소로 부르고 있고, 업데이트하지 않는
사용자가 있다. 경로를 옮기면 그 사람들에게는 기능이 사라진다 — 도메인을 정리하자고
쓰는 사람을 깨뜨릴 이유가 없다. 그래서 prefix가 `/game`·`/content`인 라우터가
media 안에 있는 모양이 됐다. 어색하지만 **어색한 것은 이름이고, 깨지는 것은 사람이다.**

지금은 app-api와 media-api **양쪽에 마운트한다**(결정 32 — 복사하지 않고 같은 것을
마운트). app-api에서 떼는 것은 `MEDIA_API_BASE_URL`을 안 넣은 클라이언트가 없어진
뒤다. 그때 app-api가 media 의존성을 던다.
"""
from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.media.services.image_gen_service import ImageGenService
from app.models.image import CoverGenRequest

cover_router = APIRouter(prefix="/content", tags=["media-generation"])


def _gem_status(e: ValueError) -> int:
    return 402 if getattr(e, "code", None) in (
        "INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400


@cover_router.post("/generate/cover")
async def generate_cover_image(
    body: CoverGenRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 표지 이미지 생성 (1💎)."""
    try:
        return await ImageGenService(get_db()).generate_cover(
            current_user.uid, body.content_id, body.character_ids, body.style,
        )
    except ValueError as e:
        code = getattr(e, "code", None)
        status = 404 if code == "CONTENT_NOT_FOUND" else _gem_status(e)
        raise HTTPException(status_code=status, detail=error_detail(e))
