"""멀티 배경 풀 조회는 media 없이 된다.

멀티 턴마다 도는 자리인데 검사가 하나도 없었다. 그 상태로 풀 서비스를
`app.shared`로 옮겼으니, 옮기다 조회가 끊겼어도 아무도 몰랐을 것이다 — 배경이
커버 이미지로 조용히 떨어질 뿐 오류는 안 난다.

여기서 고정하는 것은 두 가지다:

1. **캐시 히트 경로는 media를 import하지 않는다.** 원래는 함수 첫 줄에서
   `ImageGenService`를 불러서, 캐시에 그림이 있든 없든 매 턴 이미지 생성
   의존성(replicate·google-genai·Pillow)을 건드렸다. 그 줄이 다시 위로 올라오면
   이 검사가 깨진다 — media를 import 불가로 막아 두고 조회시키기 때문이다.
2. **조회가 실제로 그림을 꽂는다.** 키 계산이나 필드 이름이 어긋나면 폴백으로
   떨어지는데, 폴백도 그럴듯한 그림이라 눈으로는 구분이 안 된다.
"""
import builtins

import pytest

from app.domains.game.services.party_service import PartyService
from app.models.image import ImageStyle

POOLED = "https://cdn/pool/bg.png"
COVER = "https://cdn/cover.png"


class FakeDoc:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return self._data


class FakeCollection:
    def __init__(self, docs):
        self.docs = docs
        self.seen = []

    def document(self, doc_id):
        self.seen.append(doc_id)
        return type("Ref", (), {"get": lambda _s: FakeDoc(self.docs.get(doc_id))})()


class FakeDB:
    def __init__(self, docs=None):
        self.pool = FakeCollection(docs or {})

    def collection(self, name):
        assert name == "background_image_pool", f"뜻밖의 컬렉션: {name}"
        return self.pool


@pytest.fixture
def no_media(monkeypatch):
    """media import를 막는다 — 조회 경로가 정말 media 없이 도는지 본다."""
    real_import = builtins.__import__

    def guard(name, *args, **kwargs):
        if name.startswith("app.domains.media"):
            raise AssertionError(f"조회 경로가 media를 import했다: {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guard)


def _apply(db, scene_data, *, pub_data=None):
    svc = PartyService.__new__(PartyService)
    svc.db = db
    svc._apply_pool_background(
        scene_data=scene_data,
        content_id="c1",
        priv_data={"background": {"era": "중세"}},
        layer2_state={"world_state": {
            "current_site": {"region": "북부", "place": "성문"},
            "current_time": {"time_period": "밤"},
        }},
        party=None,
        style=ImageStyle.GAME_CG,
        pub_data=pub_data,
    )
    return scene_data


def test_풀에_있으면_그걸_꽂고_끝낸다(no_media):
    db = FakeDB({"중세_북부 성문_game_cg_night": {"image_url": POOLED}})
    scene = _apply(db, {}, pub_data={"thumbnail_url": COVER})

    assert scene["background_image_url"] == POOLED


def test_시간대는_밤낮으로만_접힌다(no_media):
    """'밤'·'저녁'·'새벽'이 각각 다른 키가 되면 풀이 안 모이고 계속 새로 굽는다."""
    db = FakeDB({"중세_북부 성문_game_cg_night": {"image_url": POOLED}})
    _apply(db, {})

    assert db.pool.seen == ["중세_북부 성문_game_cg_night"]


def test_장소가_없으면_조회도_안_한다(no_media):
    db = FakeDB()
    svc = PartyService.__new__(PartyService)
    svc.db = db
    scene = {}
    svc._apply_pool_background(
        scene_data=scene, content_id="c1", priv_data={}, layer2_state={},
        party=None, style=ImageStyle.GAME_CG, pub_data={"thumbnail_url": COVER},
    )

    assert db.pool.seen == []
    assert scene["background_image_url"] == COVER


def test_다음_턴_비교용_맥락을_남긴다(no_media):
    """이게 없으면 장소가 그대로여도 매 턴 다시 조회하고 다시 굽는다."""
    db = FakeDB({"중세_북부 성문_game_cg_night": {"image_url": POOLED}})
    scene = _apply(db, {})

    assert scene["_pool_ctx"] == {"location": "북부 성문", "time_period": "night"}


@pytest.fixture
def fake_media(monkeypatch):
    """캐시 미스 경로 — 여기서만 media가 필요하다. 실제 생성 대신 호출만 받아 둔다."""
    import asyncio
    import sys

    from app.domains.game.services import party_service

    calls = []

    async def _noop():
        pass

    class FakeImageGen:
        def __init__(self, db):
            pass

        def generate_pool_background(self, **kwargs):
            # 코루틴 본문은 돌지 않는다(루프가 없다) — 부를 때 인자를 받아 둔다.
            calls.append(kwargs)
            return _noop()

    monkeypatch.setitem(
        sys.modules, "app.domains.media.services.image_gen_service",
        type("M", (), {"ImageGenService": FakeImageGen}),
    )
    # 실행 중인 루프가 없다 — 코루틴을 만들지 않고 인자만 본다.
    monkeypatch.setattr(
        party_service.asyncio, "create_task",
        lambda coro: (coro.close(), type("T", (), {
            "add_done_callback": lambda _s, _f: None})())[1],
    )
    monkeypatch.setattr(party_service, "_BG_TASKS", set())
    return calls


def test_생성중이면_폴백하고_원본_URL을_쓰지_않는다(fake_media):
    """in_progress 문서에는 image_url이 없다 — 그 자리를 빈 문자열로 꽂으면 화면이 빈다."""
    db = FakeDB({"중세_북부 성문_game_cg_night": {"in_progress": True}})
    scene = _apply(db, {}, pub_data={"thumbnail_url": COVER})

    assert scene["background_image_url"] == COVER


def test_캐시가_비면_폴백을_꽂고_굽기를_건다(fake_media):
    """폴백만 하고 생성을 안 걸면 풀이 영영 안 차고, 멀티 배경은 계속 커버 그림이다."""
    scene = _apply(FakeDB(), {}, pub_data={"thumbnail_url": COVER})

    assert scene["background_image_url"] == COVER
    assert len(fake_media) == 1
    assert fake_media[0]["location"] == "북부 성문"
    assert fake_media[0]["time_period"] == "night"
    # 프롬프트에 들어가는 world_state에도 정규화된 시간대가 실려야 한다.
    assert fake_media[0]["world_state"]["current_time"]["time_period"] == "night"
