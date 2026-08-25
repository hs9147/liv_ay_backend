"""웹툰·쇼츠가 **읽히는가** — 발행과 소비 사이가 끊겨 있던 자리.

studio는 `comics`·`reels`에 쓰고 있었고 두 서비스에 `browse()`도 있었는데, **부르는
라우터가 없었다.** 발행은 성공하고, 데이터는 쌓이고, 보는 사람에게는 존재하지 않는다 —
어디서도 실패가 나지 않는 종류다.

더 나쁜 것은 `set_public`이 없었다는 것이다. 두 서비스가 "기본 비공개, 공개는
universe에서"라고 적어 두었는데 켜는 자리가 없었으니, **발행된 웹툰·쇼츠는 영원히
비공개**였다.

전자책(`test_ebook_service.py`)과 같은 규칙을 셋 다 지키는지 한자리에서 본다 — 셋이
같은 서가에 서므로 규칙이 갈리면 화면에서 드러난다.
"""
import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.content.services.comic_service import ComicService
from app.domains.content.services.reel_service import ReelService
from tests.test_community_service import FakeDb

AUTHOR = "author1"
STRANGER = "stranger1"


@pytest.fixture
def db():
    fake = FakeDb()
    fake.collections.setdefault("users", {})[AUTHOR] = {"nickname": "달빛작가"}
    return fake


def _publish_comic(svc, content_id=None, is_adult=False):
    return svc.publish(
        AUTHOR, content_id, "달빛 웹툰", "어느 밤", is_adult, "webtoon",
        [{"url": "https://cdn/p1.webp"}, {"url": "https://cdn/p2.webp"}],
        "nd_work1", 1, 1, {"images": True, "text_ai_assisted": False})


def _publish_reel(svc, content_id=None, is_adult=False):
    return svc.publish(
        AUTHOR, content_id, "달빛 쇼츠", "어느 밤", is_adult,
        {"url": "https://cdn/v.mp4", "content_type": "video/mp4", "bytes": 1024}, 12.5,
        "nd_work1", 1, 1, {"images": True, "text_ai_assisted": False})


@pytest.fixture(params=["comic", "reel"])
def kind(request, db):
    """웹툰과 쇼츠를 같은 검사에 넣는다 — 규칙이 갈리면 여기서 드러난다."""
    if request.param == "comic":
        svc = ComicService(db)
        return svc, lambda **kw: _publish_comic(svc, **kw), "COMIC_NOT_FOUND"
    svc = ReelService(db)
    return svc, lambda **kw: _publish_reel(svc, **kw), "REEL_NOT_FOUND"


# ── 공개 전환 — 이게 없으면 나머지가 다 있어도 보여줄 것이 없다 ────────

def test_발행_직후에는_안_보인다(kind):
    svc, publish, _ = kind
    publish()

    assert svc.browse() == []


def test_작가가_켜면_보인다(kind):
    svc, publish, _ = kind
    cid = publish()

    svc.set_public(AUTHOR, cid, True)

    assert [w["content_id"] for w in svc.browse()] == [cid]


def test_다시_끌_수_있다(kind):
    svc, publish, _ = kind
    cid = publish()
    svc.set_public(AUTHOR, cid, True)

    svc.set_public(AUTHOR, cid, False)

    assert svc.browse() == []


def test_남의_작품은_못_켠다(kind):
    svc, publish, _ = kind
    cid = publish()

    with pytest.raises(AppPermissionError):
        svc.set_public(STRANGER, cid, True)

    assert svc.browse() == []


def test_없는_작품을_켜면_없다고_한다(kind):
    svc, _, code = kind

    with pytest.raises(AppError) as e:
        svc.set_public(AUTHOR, "nope", True)

    assert e.value.code == code


# ── 읽기 ───────────────────────────────────────────────────────

def test_공개된_것은_본문까지_읽힌다(kind):
    svc, publish, _ = kind
    cid = publish()
    svc.set_public(AUTHOR, cid, True)

    out = svc.read(cid)

    assert out["content_id"] == cid
    # 목록 투영에 없는 본문이 실려 온다 — 페이지든 영상 주소든.
    assert out.get("pages") or out.get("video_url")


def test_비공개는_금지가_아니라_없음이다(kind):
    """비공개 작품의 존재를 확인시켜 주는 응답은 비공개가 아니다."""
    svc, publish, code = kind
    cid = publish()

    with pytest.raises(AppError) as e:
        svc.read(cid)

    assert e.value.code == code
    assert not isinstance(e.value, AppPermissionError)


def test_성인물은_공개해도_목록에_없다(kind):
    """성인 인증 경로가 아직 이 표면에 연결돼 있지 않다 — 전자책과 같은 기준."""
    svc, publish, _ = kind
    cid = publish(is_adult=True)
    svc.set_public(AUTHOR, cid, True)

    assert svc.browse() == []
    with pytest.raises(AppError):
        svc.read(cid)


# ── 내 목록 ────────────────────────────────────────────────────

def test_내_목록은_비공개도_보여준다(kind):
    """공개 스위치를 켜는 자리다 — 안 보이면 켤 수가 없다."""
    svc, publish, _ = kind
    hidden = publish()
    shown = publish()
    svc.set_public(AUTHOR, shown, True)

    mine = {w["content_id"]: w["is_public"] for w in svc.mine(AUTHOR)}

    assert mine == {hidden: False, shown: True}


def test_남의_목록은_안_섞인다(kind):
    svc, publish, _ = kind
    publish()

    assert svc.mine(STRANGER) == []


# ── 작가 페이지 — 네 축을 다 모은다 ─────────────────────────────

def test_공개한_것만_작가_페이지에_간다(kind):
    """`mine`은 관리 화면용이라 비공개도 준다 — 그걸 작가 페이지에 쓰면 남의
    비공개 작품이 보인다."""
    svc, publish, _ = kind
    hidden = publish()
    shown = publish()
    svc.set_public(AUTHOR, shown, True)

    assert [w["content_id"] for w in svc.by_author(AUTHOR)] == [shown]
    assert hidden not in [w["content_id"] for w in svc.by_author(AUTHOR)]


def test_남의_것은_작가_페이지에_안_섞인다(kind):
    svc, publish, _ = kind
    cid = publish()
    svc.set_public(AUTHOR, cid, True)

    assert svc.by_author(STRANGER) == []
