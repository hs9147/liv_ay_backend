from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.content.services.content_service import prepare_content_for_preview
from app.domains.game.services.game_service import GameService
from app.domains.game.services.studio_preview_service import StudioPreviewGameService
from app.models.monitor import RequestType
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
    def set(self, data): self.coll.docs[self.id] = deepcopy(data)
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


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr("app.domains.game.services.game_service.assert_not_banned", lambda *a: None)
    s = StudioPreviewGameService(DB(), "author")
    s.monitor = Mock()
    s._generate_scene = AsyncMock(return_value=({"situation": "Shared engine", "dialogue": [], "choices": []}, 0, [], None, None, None, {}))
    s._get_coin_balance = Mock(return_value=100)
    return s


def content():
    return prepare_content_for_preview("author", {"title": "Draft", "synopsis": "Draft story",
        "context": "A sufficiently long story context with characters and background. " * 2,
        "characters": [{"static": {"name": "Hero", "gender": "male"}, "is_protagonist": True}],
        "background": {"era": "modern", "time_of_day": "morning", "description": "A town"}, "events": [], "scenes": []})


@pytest.mark.asyncio
async def test_start_uses_real_engine_with_sealed_private_snapshot(service):
    public, private = content()
    result = await service.start_preview("work", public, private)
    session = service._owned_session(result["session_id"])
    assert result["first_scene"]["situation"] == "Shared engine"
    assert session["players"] == ["author"] and session["studio_work_id"] == "work"
    assert session["layer2_state"]["char_states"]  # actual shared state initialisation
    assert not service.db.collection("gameSessions").docs
    assert not service.db.collection("contents_public").docs
    assert not service.db.collection("contents_private").docs
    assert not service.db.collection("plays").docs
    service.monitor.check_limit.assert_called_once_with("author", RequestType.GAME_NEXT)
    service.monitor.record_usage.assert_called_once_with("author", RequestType.GAME_NEXT)
    private["context"] = "Changed after start"
    loaded = service._load_content(session["content_id"])[1]
    assert loaded["context"] != private["context"]
    loaded["context"] = "Mutated returned copy"
    assert service._load_content(session["content_id"])[1]["context"] != loaded["context"]


@pytest.mark.asyncio
async def test_restart_and_close_remove_snapshot_and_nested_history(service):
    first = await service.start_preview("work", *content())
    session = service._owned_session(first["session_id"])
    history = service._session_ref(first["session_id"]).collection("history")
    history.document("turn").set({"text": "Private"})
    second = await service.start_preview("work", *content())
    assert not history.docs
    assert not service._draft_ref(session["content_id"]).get().exists
    assert not service._session_ref(first["session_id"]).get().exists
    service.delete_preview(second["session_id"])
    assert not service.db.collection("studioVnDrafts").docs
    assert not service.db.collection("studioVnSessions").docs


@pytest.mark.asyncio
async def test_failed_initial_generation_leaves_no_orphans(service):
    service._generate_scene.side_effect = RuntimeError("AI unavailable")
    with pytest.raises(RuntimeError): await service.start_preview("work", *content())
    assert not service.db.collection("studioVnDrafts").docs
    assert not service.db.collection("studioVnSessions").docs
    service.monitor.record_usage.assert_not_called()


@pytest.mark.asyncio
async def test_start_quota_failure_does_not_call_ai_or_leave_snapshot(service):
    service.monitor.check_limit.side_effect = AppError("DAILY_LIMIT_EXCEEDED")
    with pytest.raises(AppError): await service.start_preview("work", *content())
    service._generate_scene.assert_not_called()
    assert not service.db.collection("studioVnDrafts").docs


@pytest.mark.asyncio
async def test_next_reuses_shared_engine_and_enforces_owner(service, monkeypatch):
    result = await service.start_preview("work", *content())
    next_scene = AsyncMock(return_value={"situation": "Next"})
    monkeypatch.setattr(GameService, "next_scene", next_scene)
    assert await service.next_preview(result["session_id"], 2) == {"situation": "Next"}
    uid, req = next_scene.call_args.args
    assert uid == "author" and req.choice_id == 2 and req.session_id == result["session_id"]
    other = StudioPreviewGameService(service.db, "other")
    with pytest.raises(AppPermissionError): await other.next_preview(result["session_id"], 2)
    with pytest.raises(AppPermissionError): other.delete_preview(result["session_id"])
    assert next_scene.await_count == 1


@pytest.mark.asyncio
async def test_expired_snapshot_rejected_but_close_allowed(service):
    result = await service.start_preview("work", *content())
    session = service._owned_session(result["session_id"])
    service._draft_ref(session["content_id"]).update({"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    with pytest.raises(AppError, match="STUDIO_PREVIEW_EXPIRED"): service._load_content(session["content_id"])
    other = StudioPreviewGameService(service.db, "other")
    with pytest.raises(AppPermissionError): other._load_content(session["content_id"])
    service.delete_preview(result["session_id"])


def test_no_author_reward_or_revenue_for_preview(service):
    service.credit = Mock(); service.settlement = Mock()
    service._record_play_turn("author", "single")
    service._distribute_revenue(content_id="draft", consumer_uid="author", gems_consumed=2)
    assert not service.credit.mock_calls and not service.settlement.mock_calls


def test_content_normalisation_keeps_ids_and_single_player_private():
    public, private = content()
    assert public["author_uid"] == "author" and public["ratings_enabled"] is False
    assert private["character_ids"] == [private["characters"][0]["character_id"]]
    assert private["max_players"] == 1


@pytest.mark.asyncio
async def test_owner_cleanup_removes_only_their_preview_data(service):
    from app.shared.vn_preview import delete_owner_preview_data
    result = await service.start_preview("work", *content())
    service._session_ref(result["session_id"]).collection("history").document("turn").set({"text": "private"})
    service.db.collection("studioVnDrafts").document("other").set({"uid": "other"})
    delete_owner_preview_data(service.db, "author")
    assert not service.db.collection("studioVnSessions").docs
    assert list(service.db.collection("studioVnDrafts").docs) == ["other"]


def test_expiry_cleanup_preserves_live_sessions_and_removes_nested_history(service):
    from app.shared.vn_preview import delete_expired_preview_data
    now = datetime.now(timezone.utc)
    sessions = service.db.collection("studioVnSessions")
    sessions.document("old").set({"uid": "author", "expires_at": now - timedelta(seconds=1)})
    history = sessions.document("old").collection("history")
    history.document("turn").set({"text": "private"})
    sessions.document("live").set({"expires_at": now + timedelta(hours=1)})
    service.db.collection("studioVnDrafts").document("old").set({"expires_at": now - timedelta(seconds=1)})
    delete_expired_preview_data(service.db, now)
    assert list(sessions.docs) == ["live"] and not history.docs
    assert not service.db.collection("studioVnDrafts").docs


def test_payload_includes_reverse_event_scenes_and_their_characters(graph_service):
    from app.models.studio import StudioGraphNodeCreateRequest
    from app.domains.studio.services.vn_preview_service import StudioVnPreviewService
    def create(kind, data): return graph_service.create_node(UID, StudioGraphNodeCreateRequest(type=kind, data=data))
    char = create("character", {"static": {"name": "Hero", "gender": "male"}})
    event = create("event", {"name": "Opening"})
    scene = create("scene", {"title": "Scene", "event_ref": event["node_id"],
                             "character_refs": [char["node_id"]], "text": "Full body " * 20})
    work = create("work", {"kind": "vn", "title": "Draft", "refs": [{"node_id": event["node_id"]}]})
    preview = StudioVnPreviewService(graph_service.db, graph_service.sb)
    payload = preview.payload(UID, work["node_id"])
    assert len(payload["characters"]) == 1
    assert payload["characters"][0]["static"]["name"] == "Hero"
    assert "Full body" in payload["context"] and payload["scenes"][0]["scene_id"] == scene["node_id"]
    assert len(graph_service.list_nodes(UID)) == 4  # no publication or node copy
    with pytest.raises(AppPermissionError): preview.payload("other", work["node_id"])
