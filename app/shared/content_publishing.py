"""스튜디오 발행 → 콘텐츠 생성 포트.

studio가 content의 쓰기 진입점을 직접 import하면 도메인 경계를 넘는다. 구현은
content가 자기 자신을 등록하고 studio는 이 포트만 알게 해, 의존 방향을
studio → shared ← content 로 뒤집는다.

등록은 content_service 모듈이 import되는 시점에 일어난다 — 라우터가 항상
마운트되므로 앱이 뜨면 등록도 끝나 있다. 서비스를 분리(③ content-api)할 때는
이 함수 본문만 HTTP 위임으로 바꾸면 되고, studio 쪽 호출부는 그대로 둔다.
"""
from typing import Callable, Optional, Protocol

from google.cloud.firestore import Client

from app.models.content import ContentCreateRequest


class ContentCreator(Protocol):
    def __call__(
        self, db: Client, author_uid: str, req: ContentCreateRequest,
        user_data: Optional[dict] = None,
    ) -> str: ...


_creator: Optional[ContentCreator] = None


def register_content_creator(fn: ContentCreator) -> None:
    global _creator
    _creator = fn


def create_content(
    db: Client, author_uid: str, req: ContentCreateRequest,
    user_data: Optional[dict] = None,
) -> str:
    """등록된 구현으로 콘텐츠를 생성하고 content_id를 반환한다.

    미등록 상태는 조립 실패이므로 조용히 넘기지 않고 즉시 드러낸다."""
    if _creator is None:
        raise RuntimeError(
            "content creator not registered — app.domains.content.services.content_service "
            "가 import되지 않았다"
        )
    return _creator(db, author_uid, req, user_data)
