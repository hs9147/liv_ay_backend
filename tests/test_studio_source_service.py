"""StudioSourceService 단위 테스트 (v2.0 소스+임베드 모델) — 인메모리 Firestore 페이크."""
from datetime import datetime, timezone

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.source_service import (
    MAX_ENTITIES_PER_SOURCE,
    MAX_SOURCES_PER_USER,
    StudioSourceService,
)
from app.models.studio import (
    StudioEntityCreateRequest,
    StudioEntityUpdateRequest,
    StudioSceneCreateRequest,
    StudioSceneUpdateRequest,
    StudioSourceCreateRequest,
    StudioSourceUpdateRequest,
)


# ── Fake Firestore (서브컬렉션 + where 지원) ─────────────────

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
        self._coll.docs[self._id].update(updates)

    def delete(self):
        self._coll.docs.pop(self._id, None)

    def collection(self, name):
        return self._coll.subs.setdefault((self._id, name), FakeCollection())


class FakeQuery:
    def __init__(self, docs):
        self._docs = docs

    def stream(self):
        return [FakeSnapshot(d) for d in self._docs]


class FakeCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.subs: dict = {}

    def document(self, doc_id):
        return FakeDocRef(self, doc_id)

    def stream(self):
        return [FakeSnapshot(d) for d in list(self.docs.values())]

    def where(self, filter):
        field, value = filter.field_path, filter.value
        return FakeQuery([d for d in self.docs.values() if d.get(field) == value])


class FakeDB:
    def __init__(self):
        self._colls: dict[str, FakeCollection] = {}

    def collection(self, name):
        return self._colls.setdefault(name, FakeCollection())


# ── Fake Supabase (studio_scenes) — postgrest 체인 최소 구현 ──

class FakeResp:
    def __init__(self, data):
        self.data = data


class FakeQB:
    def __init__(self, table, op, payload=None):
        self.table, self.op, self.payload = table, op, payload
        self.filters: list[tuple] = []

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def _match(self, row):
        return all(row.get(f) == v for f, v in self.filters)

    def execute(self):
        rows = self.table.rows
        if self.op == "insert":
            rows.append(dict(self.payload))
            return FakeResp([dict(self.payload)])
        matched = [r for r in rows if self._match(r)]
        if self.op == "select":
            return FakeResp([dict(r) for r in matched])
        if self.op == "update":
            for r in matched:
                r.update(self.payload)
            return FakeResp([dict(r) for r in matched])
        # delete
        self.table.rows = [r for r in rows if not self._match(r)]
        return FakeResp([dict(r) for r in matched])


class FakeTable:
    def __init__(self):
        self.rows: list[dict] = []

    def insert(self, row):
        return FakeQB(self, "insert", row)

    def select(self, cols="*"):
        return FakeQB(self, "select")

    def update(self, patch):
        return FakeQB(self, "update", patch)

    def delete(self):
        return FakeQB(self, "delete")


class FakeSupabase:
    def __init__(self):
        self.tables: dict[str, FakeTable] = {}

    def table(self, name):
        return self.tables.setdefault(name, FakeTable())


UID = "uid1"


@pytest.fixture
def svc():
    return StudioSourceService(FakeDB(), FakeSupabase())


def _new_source(svc, title="세계관"):
    return svc.create_source(UID, StudioSourceCreateRequest(title=title))


def _add(svc, sid, kind, data):
    return svc.add_entity(UID, sid, StudioEntityCreateRequest(kind=kind, data=data))


# ── 소스 CRUD ────────────────────────────────────────────────

def test_create_lists_and_defaults(svc):
    src = _new_source(svc)
    assert src["source_id"].startswith("src_")
    assert src["owner_uid"] == UID and src["primary_locale"] == "ko"
    assert src["studio"]["status"] == "active"
    assert src["glossary"] == [] and src["characters"] == [] and src["scene_count"] == 0
    assert [s["source_id"] for s in svc.list_sources(UID)] == [src["source_id"]]


def test_get_denies_other_owner(svc):
    src = _new_source(svc)
    with pytest.raises(AppPermissionError):
        svc.get_source("other", src["source_id"])


def test_source_limit(svc):
    for _ in range(MAX_SOURCES_PER_USER):
        _new_source(svc)
    with pytest.raises(AppError) as e:
        _new_source(svc)
    assert e.value.code == "STUDIO_SOURCE_LIMIT"


def test_update_source_conflict_409(svc):
    src = _new_source(svc)
    stale = datetime(2020, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(AppError) as e:
        svc.update_source(UID, src["source_id"],
                          StudioSourceUpdateRequest(base_updated_at=stale, title="x"))
    assert e.value.code == "STUDIO_SOURCE_CONFLICT"

    updated = svc.update_source(UID, src["source_id"], StudioSourceUpdateRequest(
        base_updated_at=src["updated_at"], title="새 제목"))
    assert updated["title"] == "새 제목"


def test_update_world_rejects_unknown_field(svc):
    src = _new_source(svc)
    with pytest.raises(AppError) as e:
        svc.update_source(UID, src["source_id"], StudioSourceUpdateRequest(
            base_updated_at=src["updated_at"], world={"hack": 1}))
    assert e.value.code == "STUDIO_UNKNOWN_FIELDS"


# ── E8 세계관 용어집 ─────────────────────────────────────────

def test_glossary_add_update_remove(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    term = _add(svc, sid, "glossary",
                {"term": "에테르", "definition": "마력의 근원", "aliases": ["ether"]})
    assert term["id"].startswith("gl_")
    stored = svc.get_source(UID, sid)
    assert stored["glossary"][0]["term"] == "에테르"

    svc.update_entity(UID, sid, "glossary", term["id"], StudioEntityUpdateRequest(
        base_updated_at=stored["updated_at"], data={"definition": "세계의 마력원"}))
    assert svc.get_source(UID, sid)["glossary"][0]["definition"] == "세계의 마력원"

    svc.remove_entity(UID, sid, "glossary", term["id"])
    assert svc.get_source(UID, sid)["glossary"] == []


def test_entity_unknown_field_rejected(svc):
    src = _new_source(svc)
    with pytest.raises(AppError) as e:
        _add(svc, src["source_id"], "glossary", {"term": "x", "bogus": 1})
    assert e.value.code == "STUDIO_UNKNOWN_FIELDS"


# ── E9 인물 상수/변수 + 파생 상태 ────────────────────────────

def test_character_state_display_and_final(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    # 씬 3개 (order로 정렬)
    s1 = svc.add_scene(UID, sid, StudioSceneCreateRequest(order=1, data={"title": "1막"}))
    s2 = svc.add_scene(UID, sid, StudioSceneCreateRequest(order=2, data={"title": "2막"}))
    s3 = svc.add_scene(UID, sid, StudioSceneCreateRequest(order=3, data={"title": "3막"}))
    char = _add(svc, sid, "character", {
        "static": {"name": "리나", "gender": "female"},
        "is_protagonist": True,
        "variables": [
            {"scene_id": s2["scene_id"], "delta": {"emotion": {"기쁨": 70}, "location": {"place": "숲"}}},
            {"scene_id": s1["scene_id"], "delta": {"emotion": {"기쁨": 30}, "location": {"place": "성"}}},
            {"scene_id": s3["scene_id"], "delta": {"emotion": {"기쁨": 90}}},
        ],
    })

    display = svc.character_state(UID, sid, char["id"], mode="display")
    assert display["archetype"]["name"] == "리나"
    assert display["scene_id"] == s1["scene_id"]          # min scene
    assert display["state"] == {"emotion": {"기쁨": 30}, "location": {"place": "성"}}

    final = svc.character_state(UID, sid, char["id"], mode="final")
    assert final["scene_id"] == s3["scene_id"]            # max scene
    # 델타 누적: 기쁨 30→70→90, place 성→숲
    assert final["state"] == {"emotion": {"기쁨": 90}, "location": {"place": "숲"}}


def test_character_state_no_variables_returns_archetype(svc):
    src = _new_source(svc)
    char = _add(svc, src["source_id"], "character", {"static": {"name": "무명"}})
    state = svc.character_state(UID, src["source_id"], char["id"])
    assert state["archetype"]["name"] == "무명"
    assert state["state"] == {} and state["scene_id"] is None


# ── scene 서브컬렉션 ─────────────────────────────────────────

def test_scene_crud_and_conflict(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    scene = svc.add_scene(UID, sid, StudioSceneCreateRequest(data={"text": "본문", "title": "장면"}))
    assert scene["scene_id"].startswith("sc_")
    assert svc.get_source(UID, sid)["scene_count"] == 1

    with pytest.raises(AppError) as e:
        svc.update_scene(UID, sid, scene["scene_id"], StudioSceneUpdateRequest(
            base_updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc), data={"text": "x"}))
    assert e.value.code == "STUDIO_SCENE_CONFLICT"

    updated = svc.update_scene(UID, sid, scene["scene_id"], StudioSceneUpdateRequest(
        base_updated_at=scene["updated_at"], data={"text": "수정본"}))
    assert updated["text"] == "수정본"

    svc.remove_scene(UID, sid, scene["scene_id"])
    assert svc.get_source(UID, sid)["scene_count"] == 0
    assert svc.list_scenes(UID, sid) == []


# ── 참조 무결성 ──────────────────────────────────────────────

def test_remove_character_blocked_by_scene_ref(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    char = _add(svc, sid, "character", {"static": {"name": "A"}})
    svc.add_scene(UID, sid, StudioSceneCreateRequest(data={"character_refs": [char["id"]]}))
    with pytest.raises(AppError) as e:
        svc.remove_entity(UID, sid, "character", char["id"])
    assert e.value.code == "STUDIO_ENTITY_REFERENCED"
    assert e.value.params["referrers"][0]["via"] == "character_refs"


def test_remove_asset_blocked_by_character_image(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    asset = _add(svc, sid, "asset", {"kind": "character_base", "gcs_url": "gs://x"})
    _add(svc, sid, "character", {"static": {"name": "A", "base_image": asset["id"]}})
    with pytest.raises(AppError) as e:
        svc.remove_entity(UID, sid, "asset", asset["id"])
    assert e.value.params["referrers"][0]["via"] == "asset"


def test_remove_scene_blocked_by_character_variable(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    scene = svc.add_scene(UID, sid, StudioSceneCreateRequest(data={"title": "s"}))
    _add(svc, sid, "character", {"static": {"name": "A"},
                                 "variables": [{"scene_id": scene["scene_id"], "delta": {}}]})
    with pytest.raises(AppError) as e:
        svc.remove_scene(UID, sid, scene["scene_id"])
    assert e.value.params["referrers"][0]["via"] == "variables"


def test_remove_unreferenced_entity_succeeds(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    char = _add(svc, sid, "character", {"static": {"name": "고립"}})
    svc.remove_entity(UID, sid, "character", char["id"])
    assert svc.get_source(UID, sid)["characters"] == []


def test_entity_limit(svc):
    src = _new_source(svc)
    sid = src["source_id"]
    svc._ref(sid).update({"scene_count": MAX_ENTITIES_PER_SOURCE})
    with pytest.raises(AppError) as e:
        _add(svc, sid, "glossary", {"term": "x"})
    assert e.value.code == "STUDIO_ENTITY_LIMIT"
