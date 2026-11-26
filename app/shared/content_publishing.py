"""스튜디오 발행 → 콘텐츠 생성 포트.

studio가 content의 쓰기 진입점을 직접 import하면 도메인 경계를 넘는다. 구현은
content가 자기 자신을 등록하고 studio는 이 포트만 알게 해, 의존 방향을
studio → shared ← content 로 뒤집는다.

등록은 content_service 모듈이 import되는 시점에 일어난다 — 라우터가 항상
마운트되므로 앱이 뜨면 등록도 끝나 있다. 서비스를 분리(③ content-api)할 때는
이 함수 본문만 HTTP 위임으로 바꾸면 되고, studio 쪽 호출부는 그대로 둔다.
"""
from typing import Any, Callable, Optional, Protocol

from google.cloud.firestore import Client

class ContentCreator(Protocol):
    """원문 하나로 콘텐츠를 만들거나(content_id=None) 원문을 갈아 끼우고 도서관을 짓는다."""
    def __call__(
        self, db: Client, author_uid: str, *, content_id: Optional[str], title: str, synopsis: str,
        is_adult: bool, text: str, nickname: str = "",
    ) -> str: ...


_creator: Optional[ContentCreator] = None


def register_content_creator(fn: ContentCreator) -> None:
    global _creator
    _creator = fn


def create_content(
    db: Client, author_uid: str, *, content_id: Optional[str], title: str, synopsis: str,
    is_adult: bool, text: str, nickname: str = "",
) -> str:
    """등록된 구현으로 콘텐츠를 생성하고 content_id를 반환한다.

    미등록 상태는 조립 실패이므로 조용히 넘기지 않고 즉시 드러낸다."""
    if _creator is None:
        raise RuntimeError(
            "content creator not registered — app.domains.content.services.content_service "
            "가 import되지 않았다"
        )
    return _creator(db, author_uid, content_id=content_id, title=title, synopsis=synopsis,
                    is_adult=is_adult, text=text, nickname=nickname)


# ── 평가·등록 (발행 다음 관문) ──────────────────────────────
# 발행 → 평가 → 등록은 앱이 이미 갖고 있던 관문이고(결정 3), 스튜디오가 그 사슬을
# 끊고 자기 판정을 만들면 같은 규칙에 답이 둘이 된다. 그래서 여기서도 옮기지 않고
# **content의 구현을 그대로 부른다** — 점수 기준(60점)도 저쪽에만 있다.


class ContentEvaluator(Protocol):
    async def __call__(self, db: Client, author_uid: str, content_id: str) -> dict: ...


class ContentRegistrar(Protocol):
    def __call__(self, db: Client, author_uid: str, content_id: str) -> dict: ...


_evaluator: Optional[ContentEvaluator] = None
_registrar: Optional[ContentRegistrar] = None


def register_content_evaluator(fn: ContentEvaluator) -> None:
    global _evaluator
    _evaluator = fn


def register_content_registrar(fn: ContentRegistrar) -> None:
    global _registrar
    _registrar = fn


def _required(fn: Any, what: str):
    if fn is None:
        raise RuntimeError(
            f"content {what} not registered — app.domains.content.services.content_service "
            "가 import되지 않았다"
        )
    return fn


async def evaluate_content(db: Client, author_uid: str, content_id: str) -> dict:
    """AI 평가를 돌리고 점수를 돌려준다. 재평가 쿨다운에 걸리면 지난 점수와 다음
    가능 시각을 담아 돌아온다 — 예외가 아니라 답이다(작가가 기다릴 시각을 알아야 한다)."""
    return await _required(_evaluator, "evaluator")(db, author_uid, content_id)


def register_content(db: Client, author_uid: str, content_id: str) -> dict:
    """작품등록(비공개). 점수 미달·부적합 판정은 content 쪽 예외 그대로 올라온다."""
    return _required(_registrar, "registrar")(db, author_uid, content_id)


# ── 전자책 (studio 산출물 → universe, 총괄 확정 2026-08) ─────
# VN과 같은 이유로 포트를 둔다 — studio가 content 도메인의 ebook 구현을 직접 import하면
# 경계를 넘는다. 평가 관문은 없다(VN의 60점 기준은 전자책 텍스트에 안 맞는 질문이고,
# 여기서 새 기준을 만들면 그 자체가 또 다른 결정이 된다) — 발행이 곧 등록이다.


class EbookPublisher(Protocol):
    def __call__(
        self, db: Client, author_uid: str, content_id: Optional[str],
        title: str, synopsis: str, is_adult: bool, chapters: list,
        source_work_id: str, source_version_no: int, publish_no: int,
        ai_provenance: dict,
    ) -> str: ...


_ebook_publisher: Optional[EbookPublisher] = None


def register_ebook_publisher(fn: EbookPublisher) -> None:
    global _ebook_publisher
    _ebook_publisher = fn


def publish_ebook(
    db: Client, author_uid: str, content_id: Optional[str],
    title: str, synopsis: str, is_adult: bool, chapters: list,
    source_work_id: str, source_version_no: int, publish_no: int,
    ai_provenance: dict,
) -> str:
    """등록된 구현으로 전자책을 내거나 갱신하고 content_id를 반환한다."""
    return _required(_ebook_publisher, "ebook publisher")(
        db, author_uid, content_id, title, synopsis, is_adult, chapters,
        source_work_id, source_version_no, publish_no, ai_provenance,
    )


# ── 웹툰·코믹스 (studio 산출물 → universe) ────────────────────
# 전자책과 같은 계보다. 다른 것은 페이지가 이미지라 **클라이언트가 구워 올린 뒤에야**
# 발행이 시작된다는 것뿐이고(업로드 스키마 v1), 그 검증은 studio 쪽에서 끝낸 다음
# 이 포트로 온다 — 여기 오는 `pages`는 이미 확인된 것이다.


class ComicPublisher(Protocol):
    def __call__(
        self, db: Client, author_uid: str, content_id: Optional[str],
        title: str, synopsis: str, is_adult: bool, layout: str, pages: list,
        source_work_id: str, source_version_no: int, publish_no: int,
        ai_provenance: dict,
    ) -> str: ...


_comic_publisher: Optional[ComicPublisher] = None


def register_comic_publisher(fn: ComicPublisher) -> None:
    global _comic_publisher
    _comic_publisher = fn


def publish_comic(
    db: Client, author_uid: str, content_id: Optional[str],
    title: str, synopsis: str, is_adult: bool, layout: str, pages: list,
    source_work_id: str, source_version_no: int, publish_no: int,
    ai_provenance: dict,
) -> str:
    """등록된 구현으로 웹툰을 내거나 갱신하고 content_id를 반환한다."""
    return _required(_comic_publisher, "comic publisher")(
        db, author_uid, content_id, title, synopsis, is_adult, layout, pages,
        source_work_id, source_version_no, publish_no, ai_provenance,
    )


# ── 영상(쇼츠) (studio 산출물 → universe) ─────────────────────
# 웹툰과 같은 계보다. 다른 것은 길이·비율이 **잰 값이 아니라 신고값**이라는 것이고,
# 그 사실이 필드 이름에 드러나 있다(스키마 §4 — 서버는 디코딩하지 않는다).


class ReelPublisher(Protocol):
    def __call__(
        self, db: Client, author_uid: str, content_id: Optional[str],
        title: str, synopsis: str, is_adult: bool, video: dict,
        declared_duration_seconds: float, source_work_id: str,
        source_version_no: int, publish_no: int, ai_provenance: dict,
    ) -> str: ...


_reel_publisher: Optional[ReelPublisher] = None


def register_reel_publisher(fn: ReelPublisher) -> None:
    global _reel_publisher
    _reel_publisher = fn


def publish_reel(
    db: Client, author_uid: str, content_id: Optional[str],
    title: str, synopsis: str, is_adult: bool, video: dict,
    declared_duration_seconds: float, source_work_id: str,
    source_version_no: int, publish_no: int, ai_provenance: dict,
) -> str:
    """등록된 구현으로 쇼츠를 내거나 갱신하고 content_id를 반환한다."""
    return _required(_reel_publisher, "reel publisher")(
        db, author_uid, content_id, title, synopsis, is_adult, video,
        declared_duration_seconds, source_work_id, source_version_no,
        publish_no, ai_provenance,
    )
