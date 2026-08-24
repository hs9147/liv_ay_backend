"""StudioNodeExtractService — 원문→노드 시드 온램프. 추출 엔진은 mock, 매핑을 검증."""
import asyncio
from types import SimpleNamespace

import pytest

import app.shared.content_structure_extract_service as extract_mod
from app.domains.studio.services.node_extract_service import StudioNodeExtractService


# ── Fake Firestore (where + 서브컬렉션) ──────────────────────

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


class FakeAggregate:
    """count()의 결과 모양 — 실물은 [[AggregationResult]]로 감싸 돌려준다."""

    def __init__(self, n):
        self._n = n

    def get(self):
        return [[SimpleNamespace(value=self._n)]]


class FakeQuery:
    def __init__(self, docs):
        self._docs = docs

    def stream(self):
        return [FakeSnapshot(d) for d in self._docs]

    def count(self):
        return FakeAggregate(len(self._docs))


class FakeCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.subs: dict = {}

    def document(self, doc_id):
        return FakeDocRef(self, doc_id)

    def stream(self):
        return [FakeSnapshot(d) for d in list(self.docs.values())]

    def where(self, filter):
        return FakeQuery([d for d in self.docs.values() if d.get(filter.field_path) == filter.value])


class FakeDB:
    def __init__(self):
        self._colls: dict[str, FakeCollection] = {}

    def collection(self, name):
        return self._colls.setdefault(name, FakeCollection())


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

CANNED = {
    "characters": [
        {"static": {"name": "리나"}, "behavioral": {"goals": "복수"}, "is_protagonist": True},
        {"static": {"name": "세라"}, "behavioral": {}, "is_protagonist": False},
    ],
    "scenes": [
        {"scene_id": "s1", "text": "본문1", "summary": "요약1", "event_stage_labels": [1]},
        {"scene_id": "s2", "text": "본문2", "summary": "요약2"},
    ],
    "events": [{"name": "결전", "summary": "설명", "priority": 1,
                "scene_ids": ["s1", "s2"], "stage_range": [0, 6]}],
    "initial_relations": [{"char_a": "리나", "char_b": "세라",
                           "affection": 60, "hostility": 10, "trust": 40, "fear": 5}],
    "warnings": [],
    "title_i18n": {"ko": "달빛"},
    "synopsis_i18n": {"ko": "시놉"},
}


@pytest.fixture
def svc(monkeypatch):
    async def _fake_extract(self, **kwargs):
        return CANNED
    monkeypatch.setattr(extract_mod.ContentStructureExtractService, "extract", _fake_extract)
    return StudioNodeExtractService(FakeDB(), FakeSupabase())


def _run(svc):
    return asyncio.run(svc.extract_to_nodes(
        UID, context="x" * 200, source_language="ko", max_characters=10, max_events=20))


def test_extract_creates_seed_nodes(svc):
    out = _run(svc)
    assert out["created"] == {"character": 2, "scene": 2, "event": 1, "work": 1}
    assert out["work_node_id"].startswith("nd_")


def test_initial_relations_seeded_as_character_variable(svc):
    """관계 = scene id 변수(E9 동형). 최초(min)=initial_relations, 최종=속편."""
    _run(svc)
    graph = svc.graph
    by_name = {(c.get("static") or {}).get("name"): c for c in graph.list_nodes(UID, "character")}
    rina_id, sera_id = by_name["리나"]["node_id"], by_name["세라"]["node_id"]
    # 리나 노드의 order-0 관계 변수에 세라를 향한 관계가 시드됨
    state = graph.character_state(UID, rina_id, mode="display")
    rel = state["state"]["relationships"][sera_id]
    assert rel == {"affection": 60, "hostility": 10, "trust": 40, "fear": 5}


def test_event_scene_refs_remapped_to_node_ids(svc):
    _run(svc)
    graph = svc.graph
    scenes = graph.list_nodes(UID, "scene")
    scene_ids = {s["node_id"] for s in scenes}
    event = graph.list_nodes(UID, "event")[0]
    # 추출 scene_id("s1","s2")가 신규 scene 노드 ID로 재결선됨
    assert len(event["scene_refs"]) == 2
    assert set(event["scene_refs"]) == scene_ids


def test_scene_text_in_supabase_and_work_meta(svc):
    _run(svc)
    graph = svc.graph
    scene = graph.list_nodes(UID, "scene")[0]
    assert graph.get_node(UID, scene["node_id"])["text"] in {"본문1", "본문2"}
    work = graph.list_nodes(UID, "work")[0]
    assert work["kind"] == "vn" and work["title"] == "달빛"
    assert len(work["refs"]) == 5  # 2 scene + 1 event + 2 character


def test_character_archetype_seeded(svc):
    _run(svc)
    rina = next(c for c in svc.graph.list_nodes(UID, "character")
                if (c.get("static") or {}).get("name") == "리나")
    assert rina["static"] == {"name": "리나"} and rina["is_protagonist"] is True


def test_every_extracted_node_carries_the_ai_origin(svc):
    """생성형 AI 산출물 표시의 근거 — 추출로 생긴 노드 전부에 남아야 한다.

    하나라도 빠지면 발행 때 그 축이 안 세어지고, 표시가 조용히 빠진다. Work까지
    포함해 확인하는 이유는 큐레이션 Work도 AI가 묶은 것이기 때문이다.
    """
    _run(svc)
    graph = svc.graph
    nodes = graph.list_nodes(UID)

    assert nodes, "추출이 노드를 하나도 만들지 않았다"
    for node in nodes:
        assert (node.get("origin") or {}).get("kind") == "ai_extract", node["node_id"]
