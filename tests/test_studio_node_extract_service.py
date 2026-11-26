"""StudioNodeExtractService — 원문→노드 시드 온램프. 도서관 LLM은 가짜, 매핑을 검증."""
import asyncio
from types import SimpleNamespace

import pytest

from tests.canon.test_canon import TEXT, FakeLlm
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


@pytest.fixture
def svc():
    return StudioNodeExtractService(FakeDB(), FakeSupabase(), llm=FakeLlm())


def _run(svc, max_characters=10, max_events=20):
    return asyncio.run(svc.extract_to_nodes(
        UID, context=TEXT, source_language="ko", max_characters=max_characters, max_events=max_events))


def test_extract_creates_seed_nodes_from_library(svc):
    out = _run(svc)
    assert out["created"] == {"character": 7, "scene": 3, "event": 3, "work": 1}
    assert out["work_node_id"].startswith("nd_") and out["warnings"] == []


def test_limits_keep_most_frequent_characters_and_first_events(svc):
    out = _run(svc, max_characters=2, max_events=1)
    assert out["created"]["character"] == 2 and out["created"]["event"] == 1
    names = {(c.get("static") or {}).get("name") for c in svc.graph.list_nodes(UID, "character")}
    assert "장비" in names                     # 두 회에 나온 인물이 먼저


def test_chapters_become_scenes_and_events_point_at_their_chapter(svc):
    _run(svc)
    graph = svc.graph
    scenes = sorted(graph.list_nodes(UID, "scene"), key=lambda n: n.get("order") or 0)
    assert graph.get_node(UID, scenes[0]["node_id"])["text"].startswith("第一回")
    assert graph.get_node(UID, scenes[0]["node_id"])["summary"].startswith("유비")
    taoyuan = next(e for e in graph.list_nodes(UID, "event") if e["description"] == "도원결의")
    assert taoyuan["scene_refs"] == [scenes[0]["node_id"]]


def test_character_card_mapping_and_work_meta(svc):
    _run(svc)
    guan = next(c for c in svc.graph.list_nodes(UID, "character")
                if (c.get("static") or {}).get("name") == "관우")
    assert guan["static"] == {"name": "관우", "intro": "붉은 얼굴의 장수", "titles": ["운장"], "job": "의용군"}
    work = svc.graph.list_nodes(UID, "work")[0]
    assert work["kind"] == "vn" and work["synopsis"] and len(work["refs"]) == 13


def test_every_extracted_node_carries_the_ai_origin(svc):
    """생성형 AI 산출물 표시의 근거 — 추출로 생긴 노드 전부에 남아야 한다."""
    _run(svc)
    nodes = svc.graph.list_nodes(UID)
    assert nodes
    for node in nodes:
        assert (node.get("origin") or {}).get("kind") == "ai_extract", node["node_id"]
