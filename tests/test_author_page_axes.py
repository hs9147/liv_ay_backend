"""작가 페이지는 **네 축을 다 모은다** (총괄 확정 2026-08).

전에는 `contents_public`만 읽었다. 작가가 전자책·웹툰·쇼츠를 공개해도 자기 페이지에는
안 나왔고, 독자가 작가를 눌러 들어가면 **그 작가가 낸 것의 일부만** 보였다. 어디서도
실패가 나지 않는다 — 페이지는 멀쩡히 뜨고 목록이 짧을 뿐이다.

비어 있는 축은 화면이 생략한다. 여기서는 서버가 **축을 축대로 돌려주는지**를 본다 —
합쳐서 주면 화면이 축마다 다르게 여는 것(전자책은 읽기, 쇼츠는 재생)을 못 한다.
"""
import pytest

from app.domains.content.services.comic_service import ComicService
from app.domains.content.services.community_service import CommunityService
from app.domains.content.services.ebook_service import EbookService
from app.domains.content.services.reel_service import ReelService
from tests.test_community_service import FakeDb

AUTHOR = "author1"


@pytest.fixture
def db():
    fake = FakeDb()
    fake.collections.setdefault("users", {})[AUTHOR] = {"nickname": "달빛작가"}
    return fake


def _publish_vn(db, content_id="vn1", registered=True):
    db.collections.setdefault("contents_public", {})[content_id] = {
        "content_id": content_id, "title": "달빛 VN", "author_uid": AUTHOR,
        "author_nickname": "달빛작가", "is_registered": registered,
        "created_at": "2026-08-01",
    }


def _publish(svc, publish_fn, public=True):
    cid = publish_fn()
    if public:
        svc.set_public(AUTHOR, cid, True)
    return cid


def _ebook(db, public=True):
    svc = EbookService(db)
    return _publish(svc, lambda: svc.publish(
        AUTHOR, None, "달빛 책", "", False, [{"title": "1장", "text": "본문"}],
        "nd1", 1, 1, {}), public)


def _comic(db, public=True):
    svc = ComicService(db)
    return _publish(svc, lambda: svc.publish(
        AUTHOR, None, "달빛 웹툰", "", False, "webtoon",
        [{"url": "https://cdn/p1.webp"}], "nd1", 1, 1, {}), public)


def _reel(db, public=True):
    svc = ReelService(db)
    return _publish(svc, lambda: svc.publish(
        AUTHOR, None, "달빛 쇼츠", "", False,
        {"url": "https://cdn/v.mp4", "content_type": "video/mp4", "bytes": 1}, 12.0,
        "nd1", 1, 1, {}), public)


def test_네_축이_각자_자리에_온다(db):
    _publish_vn(db)
    _ebook(db)
    _comic(db)
    _reel(db)

    page = CommunityService(db).author_page(AUTHOR)

    assert [w["title"] for w in page["works"]] == ["달빛 VN"]
    assert [w["title"] for w in page["ebooks"]] == ["달빛 책"]
    assert [w["title"] for w in page["comics"]] == ["달빛 웹툰"]
    assert [w["title"] for w in page["reels"]] == ["달빛 쇼츠"]


def test_작품_수는_네_축의_합이다(db):
    """한 축만 세면 "작품 1" 옆에 넷이 보인다."""
    _publish_vn(db)
    _ebook(db)
    _comic(db)
    _reel(db)

    assert CommunityService(db).author_page(AUTHOR)["work_count"] == 4


def test_없는_축은_빈_목록이다(db):
    """화면이 생략할 수 있게 축은 자리를 지킨다 — 키가 없으면 화면이 터진다."""
    _publish_vn(db)

    page = CommunityService(db).author_page(AUTHOR)

    assert page["ebooks"] == []
    assert page["comics"] == []
    assert page["reels"] == []


def test_비공개는_어느_축에서도_안_나온다(db):
    _ebook(db, public=False)
    _comic(db, public=False)
    _reel(db, public=False)

    page = CommunityService(db).author_page(AUTHOR)

    assert page["work_count"] == 0
    assert page["ebooks"] == page["comics"] == page["reels"] == []


def test_VN이_없어도_이름이_있다(db):
    """전에는 닉네임을 contents_public에서만 읽었다 — 웹툰만 낸 작가는 이름 없는
    페이지가 됐다."""
    _comic(db)

    page = CommunityService(db).author_page(AUTHOR)

    assert page["nickname"] == "달빛작가"
    assert page["work_count"] == 1


# ── 세 축의 투영이 같은 바닥을 갖는가 ───────────────────────────

def test_세_축이_같은_공통_필드를_싣는다():
    """축마다 다른 필드가 있는 것은 맞다 — 챕터 수·페이지 수·영상 길이는 갈려야 한다.

    갈리면 안 되는 것은 **바닥**이다. 특히 `ai_provenance`: 목록에서도 AI 생성
    표시를 보여 줘야 한다(§11). 누가 한 축의 투영을 손보다 이 줄을 떨어뜨리면
    **그 축 목록에서만 표시가 사라지고**, 화면은 멀쩡히 그려진다.

    합치지 않고 검사로 묶는 이유: `publish`와 축별 필드가 진짜로 달라서 공통
    투영으로 만들면 분기가 늘고, `ebook_service`는 이미 출시된 경로다.
    """
    from app.domains.content.services import (
        comic_service, ebook_service, reel_service,
    )

    doc = {
        "content_id": "x", "title": "제목", "synopsis": "줄거리",
        "thumbnail_url": "https://cdn/t.png", "author_uid": "u1",
        "author_nickname": "작가", "is_adult": False, "created_at": "2026-08-01",
        "ai_provenance": {"images": True},
        # 축별 필드 — 없어도 투영은 만들어져야 한다.
        "chapters": [], "pages": [], "layout": "webtoon",
    }
    shared = {
        "content_id", "title", "synopsis", "thumbnail_url", "author_uid",
        "author_nickname", "is_adult", "created_at", "ai_provenance",
    }

    for mod in (ebook_service, comic_service, reel_service):
        keys = set(mod._projection(doc))
        assert shared <= keys, f"{mod.__name__}에 없는 공통 필드: {shared - keys}"
        # 근거가 목록까지 따라와야 표시를 붙일 수 있다.
        assert mod._projection(doc)["ai_provenance"] == {"images": True}, mod.__name__
