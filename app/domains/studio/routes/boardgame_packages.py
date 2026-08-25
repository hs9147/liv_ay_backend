"""발행된 보드게임 패키지 읽기 — Unity 런타임·universe 앱이 받는 쪽.

**⑤ universe-api에 등록된다**(studio-api가 아니라). 발행물을 받는 것은 작가가 아니라
플레이어다. 처음에는 app-api에 붙어 있었고, universe-api를 가르면서 그쪽으로 옮겼다
(결정 31).

그런데 코드가 domains/studio에 있는 이유: 패키지 문서 구조를 아는 곳이 발행 서비스와
여기 둘뿐이어야 한다. domains/game에 두면 game → studio 교차 import가 되고, 그건
.importlinter가 막는 신규 위반이다. 어느 엔트리포인트에 붙일지는 엔트리포인트가
정하면 되는 문제라, 경계를 깨는 대신 라우터를 studio 도메인에 둔 채 app-api가
가져다 붙인다.
"""
from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.services.boardgame_publish_service import BoardgamePublishService
from app.domains.studio.services.boardgame_rating_service import BoardgameRatingService
from app.domains.studio.services.boardgame_rulebook_service import rulebook
from app.models.studio import BoardgameRatingRequest

router = APIRouter(prefix="/boardgames", tags=["boardgames"])


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    status = 404 if getattr(e, "code", None) in {
        "STUDIO_BOARDGAME_NOT_FOUND",
        "STUDIO_BOARDGAME_NOT_PUBLISHED",
    } else 400
    return HTTPException(status_code=status, detail=error_detail(e))


@router.get("")
async def list_public_games():
    """게임 섹션의 목록 — 공개로 전환된 작업만. 기본값은 비공개다.

    **비로그인으로 읽힌다** (총괄 확정 2026-08). 공개로 전환된 것만 나오고 신원이
    답을 바꾸지 않는다. 아래 나머지는 다르다 — 패키지는 주인 판정에 uid를 쓰고,
    평가는 신원이 규칙의 일부다(한 사람당 한 번, 작가 제외).
    """
    return BoardgamePublishService(get_db()).list_public()


@router.get("/{game_id}")
async def get_latest_package(
    game_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """최신 발행 버전. 클라이언트가 처음 게임을 열 때 쓴다."""
    try:
        return BoardgamePublishService(get_db()).get_package(game_id, current_user.uid)
    except ValueError as e:
        raise _http_error(e)


@router.get("/{game_id}/rules")
async def get_rules(game_id: str, locale: str = "ko"):
    """플레이어가 **게임을 열기 전에** 읽는 룰북.

    비로그인으로 읽힌다 — 목록과 같은 자리다(결정 33). 규칙을 읽는 데 신원이 필요하면
    무슨 게임인지 알아보려고 로그인해야 하고, 그건 목록을 비로그인으로 연 이유와 어긋난다.

    패키지(`GET /{game_id}`)와 다른 라우트인 이유: 저쪽은 인증이 필요하고 정의 전체를
    준다(Unity가 실행 직전에 받는 것). 규칙을 읽으려고 실행 권한을 요구할 이유가 없다.
    """
    try:
        package = BoardgamePublishService(get_db()).get_public_package(game_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))
    return rulebook(package.get("definition") or {}, locale)


@router.get("/{game_id}/rating")
async def get_rating(game_id: str, current_user: AuthenticatedUser = Depends(get_current_user)):
    """공개 집계와 내가 매긴 값. 에디터의 자동 평가는 여기 없다 — 작가만 보는 것이다."""
    try:
        return BoardgameRatingService(get_db()).read(current_user.uid, game_id)
    except ValueError as e:
        raise _http_error(e)


@router.put("/{game_id}/rating")
async def put_rating(
    game_id: str,
    req: BoardgameRatingRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """재미·기능·난이도. 공개된 게임에만, 한 사람당 한 번(고쳐 쓸 수 있다)."""
    try:
        return BoardgameRatingService(get_db()).rate(
            current_user.uid, game_id, req.model_dump())
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/{game_id}/versions/{version}")
async def get_package_version(
    game_id: str,
    version: int,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """특정 버전. 저장된 판·리플레이는 자기가 만들어진 버전을 지목해야 재현된다 —
    최신으로 자동 이동시키면 규칙이 바뀐 판을 옛 커맨드 열로 재생하게 된다."""
    try:
        return BoardgamePublishService(get_db()).get_package(game_id, current_user.uid, version)
    except ValueError as e:
        raise _http_error(e)
