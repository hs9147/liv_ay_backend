import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.domains.media.services.canon_media_service import CanonMediaService
from app.domains.play.models import PlayStartRequest
from tests.canon.test_contents import FakeDb
from tests.play.test_play import ScriptedLlm, _library, make, scene


class SubRef:
    """canon_media 하위 문서(FakeDb는 한 단계라 여기서 흉내)."""
    def __init__(self, store, key):
        self.store, self.key = store, key
        self.id = key[-1]

    def get(self):
        d = self.store.get(self.key)

        class S:
            exists = d is not None
            id = self.id

            def to_dict(_):
                return None if d is None else dict(d)
        return S()

    def create(self, data):
        if self.key in self.store:
            raise RuntimeError("AlreadyExists")
        self.store[self.key] = dict(data)

    def set(self, data, merge=False):
        self.store[self.key] = {**(self.store.get(self.key) or {}), **data} if merge else dict(data)


class MediaDb(FakeDb):
    def __init__(self):
        super().__init__()
        self.sub = {}

    def collection(self, coll):
        db, base = self, super().collection(coll)

        class C:
            def document(self, id_):
                ref = base.document(id_)

                class R:
                    get, set = ref.get, ref.set

                    def collection(_, name):
                        class SC:
                            def document(__, sid):
                                return SubRef(db.sub, (coll, id_, name, sid))
                        return SC()
                return R()
        return C()


class SpecLlm:
    def __init__(self):
        self.calls = 0

    async def __call__(self, system, user, max_tokens):
        self.calls += 1
        return '{"appearance": "a red-faced general with a long beard", "gender": "male", "age_group": "중년", "tone": "냉정"}'


def make_media():
    db, store = MediaDb(), _library()
    db.data[("contents_private", "c1")] = {"canon": {"overview": "후한 말 이야기"}}
    painted = []

    async def paint(uid, cid, pos, neg):
        painted.append(pos)
        return f"gs://b/{len(painted)}.webp"
    return CanonMediaService(db, store, paint, llm=SpecLlm()), db, store, painted


def guan_id(store):
    return next(c["character_id"] for c in store.tables["canon_characters"] if c["name"] == "관우")


def test_ensure_generates_once_and_reuses():
    svc, db, store, painted = make_media()
    gid = guan_id(store)
    r = asyncio.run(svc.ensure("u1", "c1", gid))
    assert r["status"] == "ready" and r["image_url"] == "gs://b/1.webp"
    assert r["voice"] == {"gender": "male", "age_group": "중년", "tone": "냉정"}
    assert "long beard" in painted[0]
    again = asyncio.run(svc.ensure("u2", "c1", gid))
    assert again["image_url"] == "gs://b/1.webp" and len(painted) == 1


def test_in_progress_is_returned_and_stale_lock_is_retaken():
    svc, db, store, painted = make_media()
    gid = guan_id(store)
    key = ("contents_private", "c1", "canon_media", gid)
    db.sub[key] = {"status": "generating", "started_at": datetime.now(timezone.utc)}
    assert asyncio.run(svc.ensure("u1", "c1", gid))["status"] == "generating" and painted == []
    db.sub[key]["started_at"] = datetime.now(timezone.utc) - timedelta(minutes=10)
    assert asyncio.run(svc.ensure("u1", "c1", gid))["status"] == "ready"


def test_failure_is_recorded_and_unknown_character():
    svc, db, store, _ = make_media()

    async def boom(*a):
        raise RuntimeError("provider down")
    svc.paint = boom
    gid = guan_id(store)
    with pytest.raises(RuntimeError):
        asyncio.run(svc.ensure("u1", "c1", gid))
    assert db.sub[("contents_private", "c1", "canon_media", gid)]["status"] == "failed"
    with pytest.raises(Exception):
        asyncio.run(svc.ensure("u1", "c1", "nobody"))


def test_play_response_carries_ready_media():
    e, _ = make(ScriptedLlm(scene()))
    gid = guan_id(e.store)
    e.media = lambda cid, ids: {gid: {"image_url": "gs://b/guan.webp", "voice": {"gender": "male"}}}
    r = asyncio.run(e.start("u1", PlayStartRequest(content_id="c1")))
    assert r["present"][0]["image_url"] == "gs://b/guan.webp" and r["present"][0]["voice"]["gender"] == "male"


# ── 작가가 초상화를 화풍을 골라 다시 그린다 ────────────────────────
def _redraw_media():
    svc, db, store, painted = make_media()
    db.data[("contents_public", "c1")] = {"author_uid": "u1"}
    styles, ledger = [], []

    async def paint(uid, cid, pos, neg, style="anime"):
        styles.append(style)
        painted.append(pos)
        return f"gs://b/{len(painted)}.webp"
    svc.paint = paint
    svc.charge = lambda uid, amount, tx, cid: ledger.append((uid, amount, tx)) or {}
    return svc, db, store, styles, ledger


def test_author_redraws_with_style_and_keeps_voice():
    svc, db, store, styles, ledger = _redraw_media()
    gid = guan_id(store)
    asyncio.run(svc.ensure("u1", "c1", gid))
    db.sub[("contents_private", "c1", "canon_media", gid)]["voice"] = {"gender": "male", "tone": "거침"}
    r = asyncio.run(svc.redraw("u1", "c1", gid, "realistic"))
    assert r["image_url"] == "gs://b/2.webp" and styles[-1] == "realistic"
    assert r["voice"]["tone"] == "거침"                                  # 목소리는 그대로
    assert ledger == [("u1", -1, "image_gen")]
    assert svc.portraits("u1", "c1", [gid, "nobody"]) == {gid: "gs://b/2.webp"}


def test_only_author_can_redraw_or_list():
    from app.core.errors import AppPermissionError
    svc, db, store, _, ledger = _redraw_media()
    with pytest.raises(AppPermissionError):
        asyncio.run(svc.redraw("u2", "c1", guan_id(store)))
    with pytest.raises(AppPermissionError):
        svc.portraits("u2", "c1", [])
    assert ledger == []


def test_redraw_failure_refunds():
    svc, db, store, _, ledger = _redraw_media()

    async def boom(*a, **k):
        raise RuntimeError("provider down")
    svc.paint = boom
    with pytest.raises(RuntimeError):
        asyncio.run(svc.redraw("u1", "c1", guan_id(store)))
    assert ledger == [("u1", -1, "image_gen"), ("u1", 1, "image_gen_refund")]
