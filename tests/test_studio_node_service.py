"""StudioNodeService 단위 테스트 — 인메모리 Firestore 페이크."""
from datetime import datetime, timezone

import pytest

from app.core.errors import AppError
from app.domains.studio.services.node_service import (
    MAX_NODES_PER_PROJECT,
    StudioNodeService,
)
from app.models.studio import StudioNodeCreateRequest, StudioNodeUpdateRequest


# ── Fake Firestore ───────────────────────────────────────────

def _apply_updates(store: dict, updates: dict) -> None:
    for key, value in updates.items():
        if type(value).__name__ == "Increment":
            parts = key.split(".")
            target = store
            for p in parts[:-1]:
                target = target.setdefault(p, {})
            target[parts[-1]] = target.get(parts[-1], 0) + value.value
        elif "." in key:
            parts = key.split(".")
            target = store
            for p in parts[:-1]:
                target = target.setdefault(p, {})
            target[parts[-1]] = value
        else:
            store[key] = value


class FakeSnapshot:
    def __init__(self, data):
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data else None


class FakeDocRef:
    def __init__(self, coll, doc_id):
        self._coll, self._id = coll, doc_id

    def get(self):
        return FakeSnapshot(self._coll.docs.get(self._id))

    def set(self, data):
        self._coll.docs[self._id] = dict(data)

    def update(self, updates):
        _apply_updates(self._coll.docs[self._id], updates)

    def delete(self):
        self._coll.docs.pop(self._id, None)

    def collection(self, name):
        return self._coll.subs.setdefault((self._id, name), FakeCollection())


class FakeCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.subs: dict = {}

    def document(self, doc_id):
        return FakeDocRef(self, doc_id)

    def stream(self):
        return [FakeSnapshot(d) for d in list(self.docs.values())]


class FakeBatch:
    def __init__(self):
        self.ops = []

    def set(self, ref, data):
        self.ops.append(("set", ref, data))

    def update(self, ref, data):
        self.ops.append(("update", ref, data))

    def delete(self, ref):
        self.ops.append(("delete", ref, None))

    def commit(self):
        for op, ref, data in self.ops:
            if op == "set":
                ref.set(data)
            elif op == "update":
                ref.update(data)
            else:
                ref.delete()


class FakeDB:
    def __init__(self):
        self._colls: dict[str, FakeCollection] = {}

    def collection(self, name):
        return self._colls.setdefault(name, FakeCollection())

    def batch(self):
        return FakeBatch()


# ── 픽스처 ───────────────────────────────────────────────────

UID = "uid1"
PID = "prj_test"


@pytest.fixture
def db():
    db = FakeDB()
    db.collection("studio_projects").document(PID).set({
        "project_id": PID, "owner_uid": UID, "primary_locale": "ko",
        "node_count": {}, "updated_at": datetime.now(timezone.utc),
    })
    return db


@pytest.fixture
def svc(db):
    return StudioNodeService(db)


def _create(svc, node_type="world", parent_id=None, data=None):
    return svc.create_node(UID, PID, StudioNodeCreateRequest(
        type=node_type, parent_id=parent_id, data=data or {}))


# ── 테스트 ───────────────────────────────────────────────────

def test_create_and_list_nodes(svc, db):
    world = _create(svc, "world", data={"name_i18n": {"ko": "세계"}})
    story = _create(svc, "story", data={"title_i18n": {"ko": "스토리"}})
    scene = _create(svc, "scene", parent_id=story["node_id"])
    assert {n["node_id"] for n in svc.list_nodes(UID, PID)} == {
        world["node_id"], story["node_id"], scene["node_id"]}
    project = db.collection("studio_projects").document(PID).get().to_dict()
    assert project["node_count"] == {"world": 1, "story": 1, "scene": 1}


def test_scene_requires_story_parent(svc):
    with pytest.raises(AppError) as e:
        _create(svc, "scene")
    assert e.value.code == "STUDIO_NODE_PARENT_REQUIRED"
    world = _create(svc, "world")
    with pytest.raises(AppError) as e:
        _create(svc, "scene", parent_id=world["node_id"])
    assert e.value.code == "STUDIO_NODE_PARENT_TYPE_MISMATCH"


def test_unknown_field_rejected(svc):
    with pytest.raises(AppError) as e:
        _create(svc, "world", data={"hack": 1})
    assert e.value.code == "STUDIO_NODE_UNKNOWN_FIELDS"


def test_invalid_locale_rejected(svc):
    with pytest.raises(AppError) as e:
        _create(svc, "world", data={"name_i18n": {"fr": "monde"}})
    assert e.value.code == "STUDIO_INVALID_LOCALE"


def test_nested_i18n_validated(svc):
    with pytest.raises(AppError) as e:
        _create(svc, "character", data={"static": {"name": "A", "name_i18n": {"xx": "?"}}})
    assert e.value.code == "STUDIO_INVALID_LOCALE"


def test_autosave_conflict_409_semantics(svc):
    world = _create(svc, "world")
    stale = datetime(2020, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(AppError) as e:
        svc.update_node(UID, PID, world["node_id"], StudioNodeUpdateRequest(
            base_updated_at=stale, data={"name_i18n": {"ko": "x"}}))
    assert e.value.code == "STUDIO_NODE_CONFLICT"

    updated = svc.update_node(UID, PID, world["node_id"], StudioNodeUpdateRequest(
        base_updated_at=world["updated_at"], data={"name_i18n": {"ko": "새 세계"}}))
    assert updated["name_i18n"] == {"ko": "새 세계"}


def test_delete_blocked_by_child_and_reference(svc):
    world = _create(svc, "world")
    story = _create(svc, "story", data={"world_ref": world["node_id"]})
    _create(svc, "scene", parent_id=story["node_id"])

    with pytest.raises(AppError) as e:
        svc.delete_node(UID, PID, story["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"
    assert e.value.params["referrers"][0]["via"] == "parent"

    with pytest.raises(AppError) as e:
        svc.delete_node(UID, PID, world["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"
    assert e.value.params["referrers"][0]["via"] == "world_ref"


def test_delete_character_referenced_as_asset_and_by_story(svc):
    asset = _create(svc, "asset", data={"kind": "character_base", "gcs_url": "gs://x"})
    _create(svc, "character", data={"static": {"name": "A", "base_image": asset["node_id"]}})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, PID, asset["node_id"])
    assert e.value.params["referrers"][0]["via"] == "asset"


def test_delete_unreferenced_succeeds(svc, db):
    world = _create(svc, "world")
    svc.delete_node(UID, PID, world["node_id"])
    assert svc.list_nodes(UID, PID) == []
    project = db.collection("studio_projects").document(PID).get().to_dict()
    assert project["node_count"]["world"] == 0


def test_node_limit(svc, db):
    db.collection("studio_projects").document(PID).update(
        {"node_count": {"world": MAX_NODES_PER_PROJECT}})
    with pytest.raises(AppError) as e:
        _create(svc, "world")
    assert e.value.code == "STUDIO_NODE_LIMIT"
