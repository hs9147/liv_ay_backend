"""Studio VN 미리보기 — 초안 원문으로 임시 도서관을 짓고 같은 플레이 엔진으로 돌린다."""
from copy import deepcopy
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.canon.store import MemoryCanonStore
from app.domains.play import preview
from tests.canon.test_canon import TEXT, FakeLlm, fake_embed
from tests.play.test_play import Ledger, ScriptedLlm, scene
from tests.test_studio_node_graph_service import svc as graph_service, UID  # noqa: F401


class Snapshot:
    def __init__(self, ref):
        self.reference, self.id = ref, ref.id
        self.exists = ref.id in ref.coll.docs
        self.data = deepcopy(ref.coll.docs.get(ref.id))
    def to_dict(self): return self.data


class Ref:
    def __init__(self, coll, key): self.coll, self.id = coll, key
    def get(self): return Snapshot(self)
    def set(self, data, merge=False):
        self.coll.docs[self.id] = {**self.coll.docs.get(self.id, {}), **deepcopy(data)} if merge else deepcopy(data)
    def update(self, updates):
        data = self.coll.docs[self.id]
        for key, value in updates.items():
            parts = key.split("."); target = data
            for p in parts[:-1]: target = target.setdefault(p, {})
            target[parts[-1]] = deepcopy(value)
    def delete(self): self.coll.docs.pop(self.id, None)
    def collection(self, key): return self.coll.subs.setdefault((self.id, key), Collection())
    def collections(self): return [v for (parent, _), v in self.coll.subs.items() if parent == self.id]


class Query:
    def __init__(self, refs): self.refs = refs
    def stream(self): return [r.get() for r in self.refs]
    def get(self): return self.stream()
    def limit(self, count): self.refs = self.refs[:count]; return self


class Collection:
    def __init__(self): self.docs, self.subs = {}, {}
    def document(self, key): return Ref(self, key)
    def stream(self): return [self.document(key).get() for key in list(self.docs)]
    def where(self, key=None, op=None, value=None, filter=None):
        if filter is not None: key, op, value = filter.field_path, filter.op_string, filter.value
        return Query([self.document(k) for k, d in self.docs.items()
                      if (value in d.get(key, []) if op == "array_contains" else
                          d.get(key) is not None and d[key] < value if op == "<" else d.get(key) == value)])


class DB:
    def __init__(self): self.colls = {}
    def collection(self, key): return self.colls.setdefault(key, Collection())



class BothLlm:
    """도서관 짓기에는 회 추출을, 장면 만들기에는 장면 JSON을 돌려준다."""
    def __init__(self, *scenes):
        self.canon, self.play = FakeLlm(), ScriptedLlm(*scenes)
        self.builds = 0

    async def __call__(self, system, user, max_tokens, is_adult=False):
        if "이야기의 진행자다" in system:
            return await self.play(system, user, max_tokens)
        if "회의 원문만" in system:
            self.builds += 1
        return await self.canon(system, user, max_tokens)


from app.domains.play.repo import FirestoreSessionRepo  # noqa: E402


class FakeTxRepo(FirestoreSessionRepo):
    """가짜 DB에는 트랜잭션이 없어 비교 후 저장으로 흉내 낸다."""
    def save_if(self, session_id, data, expected_turn):
        cur = self._ref(session_id).get()
        if not cur.exists or (cur.to_dict() or {}).get("turn") != expected_turn:
            return False
        self._ref(session_id).set({**data, **self.extra})
        return True


@pytest.fixture
def env(monkeypatch):
    db, ledger, llm = DB(), Ledger(), BothLlm(scene(), scene(), scene())
    monkeypatch.setattr(preview, "OVERRIDES", {
        "store": MemoryCanonStore(), "llm": llm, "embed": fake_embed, "repo_cls": FakeTxRepo,
        "wiring": {"charge": ledger, "moderate": None, "check_limit": None, "media": None}})
    return db, ledger, llm


PAYLOAD = {"title": "삼국지 초안", "is_adult": False, "text": TEXT}


def test_start_builds_draft_library_once_and_plays(env):
    db, ledger, llm = env
    first = asyncio.run(preview.start_preview(db, "author", "work", PAYLOAD))
    assert first["scene"]["narration"] and first["pointer"] == 1 and ledger.rows == []
    builds = llm.builds
    asyncio.run(preview.start_preview(db, "author", "work", PAYLOAD))
    assert llm.builds == builds                      # 원문이 그대로면 다시 짓지 않는다
    draft = db.collection("studioVnDrafts").document(preview.preview_content_id("author", "work")).get().to_dict()
    assert draft["uid"] == "author" and draft["canon"]["status"] == "ready" and draft["expires_at"]
    session = db.collection("studioVnSessions").document(first["session_id"]).get().to_dict()
    assert session["uid"] == "author" and session["expires_at"]   # 기존 정리 작업이 지운다


def test_changed_source_rebuilds(env):
    db, _, llm = env
    asyncio.run(preview.start_preview(db, "author", "work", PAYLOAD))
    builds = llm.builds
    asyncio.run(preview.start_preview(db, "author", "work", {**PAYLOAD, "text": TEXT + "\n추가"}))
    assert llm.builds > builds


def test_next_charges_like_play_and_enforces_owner(env):
    db, ledger, _ = env
    sid = asyncio.run(preview.start_preview(db, "author", "work", PAYLOAD))["session_id"]
    asyncio.run(preview.next_preview(db, "author", sid, choice_id=0))
    assert ledger.rows == [("author", -3, "text")]
    with pytest.raises(AppPermissionError):
        asyncio.run(preview.next_preview(db, "intruder", sid, choice_id=0))
    with pytest.raises(AppError) as e:
        asyncio.run(preview.next_preview(db, "author", "missing", choice_id=0))
    assert e.value.code == "STUDIO_PREVIEW_NOT_FOUND"


def test_close_removes_session_and_is_quiet_when_gone(env):
    db, _, _ = env
    sid = asyncio.run(preview.start_preview(db, "author", "work", PAYLOAD))["session_id"]
    preview.delete_preview(db, "author", sid)
    assert sid not in db.collection("studioVnSessions").docs
    preview.delete_preview(db, "author", sid)        # 이미 없으면 조용히


def test_owner_cleanup_removes_only_their_preview_data(env):
    from app.shared.vn_preview import delete_owner_preview_data
    db, _, _ = env
    asyncio.run(preview.start_preview(db, "author", "work", PAYLOAD))
    db.collection("studioVnDrafts").document("other").set({"uid": "other"})
    delete_owner_preview_data(db, "author")
    assert not db.collection("studioVnSessions").docs
    assert list(db.collection("studioVnDrafts").docs) == ["other"]


def test_expiry_cleanup_preserves_live_sessions_and_removes_nested_history():
    from app.shared.vn_preview import delete_expired_preview_data
    db = DB()
    now = datetime.now(timezone.utc)
    sessions = db.collection("studioVnSessions")
    sessions.document("old").set({"uid": "author", "expires_at": now - timedelta(seconds=1)})
    history = sessions.document("old").collection("turns")
    history.document("turn").set({"text": "private"})
    sessions.document("live").set({"expires_at": now + timedelta(hours=1)})
    db.collection("studioVnDrafts").document("old").set({"expires_at": now - timedelta(seconds=1)})
    delete_expired_preview_data(db, now)
    assert list(sessions.docs) == ["live"] and not history.docs
    assert not db.collection("studioVnDrafts").docs


def test_payload_is_the_publish_source_of_the_expanded_draft(graph_service):
    from app.models.studio import StudioGraphNodeCreateRequest
    from app.domains.studio.services.vn_preview_service import StudioVnPreviewService
    def create(kind, data): return graph_service.create_node(UID, StudioGraphNodeCreateRequest(type=kind, data=data))
    char = create("character", {"static": {"name": "Hero", "gender": "male"}})
    event = create("event", {"name": "Opening"})
    create("scene", {"title": "Scene", "event_ref": event["node_id"],
                     "character_refs": [char["node_id"]], "text": "Full body " * 20})
    work = create("work", {"kind": "vn", "title": "Draft", "refs": [{"node_id": event["node_id"]}]})
    service = StudioVnPreviewService(graph_service.db, graph_service.sb)
    payload = service.payload(UID, work["node_id"])
    assert payload["title"] == "Draft" and payload["is_adult"] is False
    assert payload["text"].startswith("제1회 Scene\nFull body")
    assert len(graph_service.list_nodes(UID)) == 4  # no publication or node copy
    with pytest.raises(AppPermissionError): service.payload("other", work["node_id"])
