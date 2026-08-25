"""EbookService — studio 산출물이 universe로 읽히는 자리 (총괄 확정 2026-08).

VN과 갈라지는 두 지점이 검사의 중심이다: 평가 관문이 없다는 것, 공개 전환이
**여기서만** 된다는 것.
"""
import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.content.services.ebook_service import EbookService
from app.domains.content.services.publication import is_readable
from tests.test_community_service import FakeDb

AUTHOR = "author1"
STRANGER = "stranger1"


@pytest.fixture
def db():
    fake = FakeDb()
    fake.collections.setdefault("users", {})[AUTHOR] = {"nickname": "달빛작가"}
    return fake


@pytest.fixture
def svc(db):
    return EbookService(db)


def _publish(svc, content_id=None, title="달빛 아래", is_adult=False, publish_no=1,
             provenance=None):
    return svc.publish(
        AUTHOR, content_id, title, "어느 밤의 이야기", is_adult,
        [{"title": "1장", "text": "본문"}], "nd_work1", 1, publish_no,
        provenance if provenance is not None else {"images": False, "text_ai_assisted": False})


# ── 발행 ─────────────────────────────────────────────────────

def test_publish_creates_a_private_book_with_the_authors_nickname(svc, db):
    cid = _publish(svc)
    doc = db.collections["ebooks"][cid]

    assert doc["title"] == "달빛 아래"
    assert doc["author_nickname"] == "달빛작가"
    assert doc["is_public"] is False           # 안전 기본값
    assert doc["chapters"] == [{"title": "1장", "text": "본문"}]


def test_republishing_with_the_same_content_id_updates_it(svc, db):
    first = _publish(svc)
    second = _publish(svc, content_id=first, title="달빛 아래 (개정)", publish_no=2)

    assert second == first
    assert len(db.collections["ebooks"]) == 1
    assert db.collections["ebooks"][first]["title"] == "달빛 아래 (개정)"


def test_republishing_does_not_touch_is_public(svc, db):
    cid = _publish(svc)
    db.collections["ebooks"][cid]["is_public"] = True

    _publish(svc, content_id=cid, publish_no=2)
    assert db.collections["ebooks"][cid]["is_public"] is True


# ── 판정 ─────────────────────────────────────────────────────

def test_is_readable_requires_public_and_not_adult():
    assert is_readable({"is_public": True}) is True
    assert is_readable({"is_public": False}) is False
    assert is_readable({}) is False
    assert is_readable({"is_public": True, "is_adult": True}) is False


# ── 열람 ─────────────────────────────────────────────────────

def test_browse_lists_only_public_books(svc):
    public = _publish(svc, title="공개작")
    _publish(svc, title="비공개작")
    svc.set_public(AUTHOR, public, True)

    books = svc.browse()
    assert [b["title"] for b in books] == ["공개작"]


def test_browse_excludes_adult(svc):
    cid = _publish(svc, is_adult=True)
    svc.set_public(AUTHOR, cid, True)
    assert svc.browse() == []


def test_read_returns_chapters_for_a_public_book(svc):
    cid = _publish(svc)
    svc.set_public(AUTHOR, cid, True)

    page = svc.read(cid)
    assert page["chapters"] == [{"title": "1장", "text": "본문"}]


def test_a_private_book_is_not_found_not_forbidden(svc):
    # 비공개 책의 존재를 확인시켜 주는 응답은 비공개가 아니다.
    cid = _publish(svc)
    with pytest.raises(AppError) as e:
        svc.read(cid)
    assert e.value.code == "EBOOK_NOT_FOUND"


def test_reading_a_book_that_never_existed(svc):
    with pytest.raises(AppError) as e:
        svc.read("book_nope")
    assert e.value.code == "EBOOK_NOT_FOUND"


# ── 내 서재 · 공개 전환 ────────────────────────────────────────

def test_my_books_lists_everything_regardless_of_visibility(svc):
    public = _publish(svc, title="공개작")
    private = _publish(svc, title="비공개작", publish_no=1)
    svc.set_public(AUTHOR, public, True)

    mine = svc.mine(AUTHOR)
    by_title = {b["title"]: b["is_public"] for b in mine}
    assert by_title == {"공개작": True, "비공개작": False}


def test_only_the_author_can_flip_visibility(svc):
    cid = _publish(svc)
    with pytest.raises(AppPermissionError):
        svc.set_public(STRANGER, cid, True)


def test_flipping_visibility_on_an_unknown_book(svc):
    with pytest.raises(AppError) as e:
        svc.set_public(AUTHOR, "book_nope", True)
    assert e.value.code == "EBOOK_NOT_FOUND"


def test_visibility_can_be_turned_back_off(svc):
    cid = _publish(svc)
    svc.set_public(AUTHOR, cid, True)
    svc.set_public(AUTHOR, cid, False)

    with pytest.raises(AppError):
        svc.read(cid)
