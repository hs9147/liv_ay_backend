"""StudioNodeGraphService 단위 테스트 (v3.0 노드 그래프) — 인메모리 Firestore+Supabase 페이크."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from google.cloud.firestore import DELETE_FIELD

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.node_graph_service import (
    MAX_NODES_PER_USER,
    StudioNodeGraphService,
)
from app.models.studio import (
    StudioGraphNodeCreateRequest,
    StudioGraphNodeUpdateRequest,
)


# ── Fake Firestore (서브컬렉션 + where) ──────────────────────

class FakeSnapshot:
    def __init__(self, data, doc_id=None):
        self._data = data
        self.id = doc_id

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data else None


class FakeDocRef:
    def __init__(self, coll, doc_id):
        self._coll, self._id = coll, doc_id

    def get(self):
        return FakeSnapshot(self._coll.docs.get(self._id), self._id)

    def set(self, data):
        self._coll.docs[self._id] = dict(data)

    def update(self, updates):
        doc = self._coll.docs[self._id]
        for key, value in updates.items():
            if value is DELETE_FIELD:
                doc.pop(key, None)
            else:
                doc[key] = value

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


def _field(doc, path):
    """`subscription.expires_at` 같은 중첩 경로도 실물처럼 따라간다."""
    value = doc
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _matches(actual, op_string, expected):
    """where가 쓰는 연산자만 흉내 낸다.

    Firestore는 `!= None`을 IS_NOT_NULL로 바꾸고, 그 질의는 **필드가 없는 문서를
    아예 제외한다** — 표식이 붙은 적 없는 사용자가 코호트에 들지 않는 이유다.
    부등호도 마찬가지로 필드가 없는 문서를 제외한다.
    """
    op = getattr(op_string, "name", op_string)
    if op == "IS_NOT_NULL":
        return actual is not None
    if op in ("EQUAL", "=="):
        return actual == expected
    if op in ("LESS_THAN", "<"):
        return actual is not None and actual < expected
    raise NotImplementedError(f"FakeCollection.where: {op}")


class FakeQuery:
    def __init__(self, docs):
        self._docs = docs

    def stream(self):
        return [FakeSnapshot(d, i) for i, d in self._docs]

    def count(self):
        return FakeAggregate(len(self._docs))


class FakeCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.subs: dict = {}

    def document(self, doc_id):
        return FakeDocRef(self, doc_id)

    def stream(self):
        return [FakeSnapshot(d, i) for i, d in list(self.docs.items())]

    def where(self, filter):
        return FakeQuery([(i, d) for i, d in self.docs.items()
                          if _matches(_field(d, filter.field_path),
                                      filter.op_string, filter.value)])


class FakeDB:
    def __init__(self):
        self._colls: dict[str, FakeCollection] = {}

    def collection(self, name):
        return self._colls.setdefault(name, FakeCollection())


# ── Fake Supabase (studio_scene_nodes) ──────────────────────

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
    return StudioNodeGraphService(FakeDB(), FakeSupabase())


def _create(svc, node_type="world", data=None, order=None):
    return svc.create_node(UID, StudioGraphNodeCreateRequest(
        type=node_type, data=data or {}, order=order))


# ── CRUD / defaults ──────────────────────────────────────────

def test_create_defaults_and_list(svc):
    ch = _create(svc, "character", {"static": {"name": "리나"}})
    assert ch["node_id"].startswith("nd_")
    assert ch["version"] == 1 and ch["license"] == {"mode": "private"} and ch["origin"] is None
    wk = _create(svc, "work", {"kind": "vn", "title": "달빛"})
    assert {n["node_id"] for n in svc.list_nodes(UID)} == {ch["node_id"], wk["node_id"]}
    assert [n["node_id"] for n in svc.list_nodes(UID, "work")] == [wk["node_id"]]


def test_get_denies_other_owner(svc):
    ch = _create(svc, "character")
    with pytest.raises(AppPermissionError):
        svc.get_node("other", ch["node_id"])


def test_unknown_field_rejected(svc):
    with pytest.raises(AppError) as e:
        _create(svc, "world", {"hack": 1})
    assert e.value.code == "STUDIO_NODE_UNKNOWN_FIELDS"


def test_node_conflict_409(svc):
    ch = _create(svc, "character")
    stale = datetime(2020, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(AppError) as e:
        svc.update_node(UID, ch["node_id"], StudioGraphNodeUpdateRequest(
            base_updated_at=stale, data={"static": {"name": "x"}}))
    assert e.value.code == "STUDIO_NODE_CONFLICT"
    updated = svc.update_node(UID, ch["node_id"], StudioGraphNodeUpdateRequest(
        base_updated_at=ch["updated_at"], data={"static": {"name": "세라"}}))
    assert updated["static"] == {"name": "세라"}


def test_node_limit(svc, monkeypatch):
    import app.domains.studio.services.node_graph_service as mod
    monkeypatch.setattr(mod, "MAX_NODES_PER_USER", 3)
    for _ in range(3):
        _create(svc, "world")
    with pytest.raises(AppError) as e:
        _create(svc, "world")
    assert e.value.code == "STUDIO_NODE_LIMIT"


# ── scene 노드 본문 → Supabase ───────────────────────────────

def test_scene_body_stored_in_supabase(svc):
    scene = _create(svc, "scene", {"title": "1막", "text": "긴 본문", "character_refs": []})
    # Firestore 노드 문서엔 text 없음, Supabase에 저장
    raw = svc._ref(scene["node_id"]).get().to_dict()
    assert "text" not in raw
    got = svc.get_node(UID, scene["node_id"])
    assert got["text"] == "긴 본문" and got["title"] == "1막"

    upd = svc.update_node(UID, scene["node_id"], StudioGraphNodeUpdateRequest(
        base_updated_at=raw["updated_at"], data={"text": "수정 본문"}))
    assert upd["text"] == "수정 본문"


# ── 노드 단위 버전 ───────────────────────────────────────────

def test_per_node_versioning(svc):
    ch = _create(svc, "character", {"static": {"name": "리나"}})
    nid = ch["node_id"]
    v1 = svc.create_version(UID, nid, event="publish")
    assert v1["version_no"] == 1
    assert svc.get_node(UID, nid)["version"] == 2      # 다음 작업 버전
    svc.create_version(UID, nid, event="publish")
    assert [v["version_no"] for v in svc.list_versions(UID, nid)] == [1, 2]


def test_restore_puts_the_old_content_back(svc):
    ch = _create(svc, "character", {"static": {"name": "리나"}})
    nid = ch["node_id"]
    svc.create_version(UID, nid, event="publish")           # v1 = 리나

    svc.update_node(UID, nid, StudioGraphNodeUpdateRequest(
        base_updated_at=svc.get_node(UID, nid)["updated_at"], data={"static": {"name": "미나"}}))
    assert svc.get_node(UID, nid)["static"]["name"] == "미나"

    restored = svc.restore_version(UID, nid, 1)
    assert restored["static"]["name"] == "리나"


def test_restore_freezes_the_current_state_first(svc):
    # 되돌린 것을 되돌릴 수 없으면 되돌리기가 아니라 덮어쓰기다.
    ch = _create(svc, "character", {"static": {"name": "리나"}})
    nid = ch["node_id"]
    svc.create_version(UID, nid, event="publish")           # v1 = 리나
    svc.update_node(UID, nid, StudioGraphNodeUpdateRequest(
        base_updated_at=svc.get_node(UID, nid)["updated_at"], data={"static": {"name": "미나"}}))

    svc.restore_version(UID, nid, 1)

    versions = svc.list_versions(UID, nid)
    assert [v["version_no"] for v in versions] == [1, 2]
    assert versions[1]["event"] == "restore"
    # 방금 얼린 v2에는 되돌리기 직전 상태(미나)가 들어 있어야 한다.
    assert svc.version_snapshot(nid, 2)["static"]["name"] == "미나"
    assert svc.restore_version(UID, nid, 2)["static"]["name"] == "미나"


def test_restore_does_not_drag_ownership_or_the_counter_backwards(svc):
    ch = _create(svc, "character", {"static": {"name": "리나"}})
    nid = ch["node_id"]
    svc.create_version(UID, nid, event="publish")
    before = svc.get_node(UID, nid)["version"]

    svc.restore_version(UID, nid, 1)
    after = svc.get_node(UID, nid)

    assert after["owner_uid"] == UID
    assert after["type"] == "character"
    assert after["version"] > before            # 카운터는 앞으로만 간다


def test_restoring_a_version_that_is_not_there(svc):
    ch = _create(svc, "character")
    with pytest.raises(AppError) as e:
        svc.restore_version(UID, ch["node_id"], 7)
    assert e.value.code == "STUDIO_VERSION_NOT_FOUND"


def test_restore_denies_other_owner(svc):
    ch = _create(svc, "character")
    svc.create_version(UID, ch["node_id"])
    with pytest.raises(AppPermissionError):
        svc.restore_version("other", ch["node_id"], 1)


# ── E9 인물 상수/변수 파생 ───────────────────────────────────

def test_character_state_display_and_final(svc):
    ch = _create(svc, "character", {
        "static": {"name": "리나"},
        "variables": [
            {"order": 2, "delta": {"emotion": {"기쁨": 70}, "loc": "숲"}},
            {"order": 1, "delta": {"emotion": {"기쁨": 30}, "loc": "성"}},
            {"order": 3, "delta": {"emotion": {"기쁨": 90}}},
        ],
    })
    display = svc.character_state(UID, ch["node_id"], mode="display")
    assert display["archetype"]["name"] == "리나"
    assert display["at_order"] == 1
    assert display["state"] == {"emotion": {"기쁨": 30}, "loc": "성"}

    final = svc.character_state(UID, ch["node_id"], mode="final")
    assert final["at_order"] == 3
    assert final["state"] == {"emotion": {"기쁨": 90}, "loc": "숲"}


def test_character_state_type_mismatch(svc):
    wk = _create(svc, "work", {"kind": "vn"})
    with pytest.raises(AppError) as e:
        svc.character_state(UID, wk["node_id"])
    assert e.value.code == "STUDIO_NODE_TYPE_MISMATCH"


# ── 참조 무결성 (owner 범위) ─────────────────────────────────

def test_delete_blocked_by_scene_ref(svc):
    ch = _create(svc, "character", {"static": {"name": "A"}})
    _create(svc, "scene", {"character_refs": [ch["node_id"]]})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, ch["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"


def test_delete_blocked_by_work_ref(svc):
    ev = _create(svc, "event", {"name": "결전"})
    _create(svc, "work", {"kind": "reel", "refs": [{"node_id": ev["node_id"]}]})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, ev["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"


def test_delete_scene_cleans_supabase_and_versions(svc):
    scene = _create(svc, "scene", {"title": "s", "text": "본문"})
    nid = scene["node_id"]
    svc.create_version(UID, nid)
    svc.delete_node(UID, nid)
    assert svc._ref(nid).get().to_dict() is None
    assert svc.sb.table("studio_scene_nodes").select("*").eq("node_id", nid).execute().data == []


def test_delete_unreferenced_succeeds(svc):
    ch = _create(svc, "character", {"static": {"name": "고립"}})
    svc.delete_node(UID, ch["node_id"])
    assert svc.list_nodes(UID) == []


# ── 웹툰·코믹스 컷 (v3.0 §5.3) ───────────────────────────────

def _cut(background=None, characters=(), bubbles=()):
    return {"cut_id": "cut_1", "background": background,
            "characters": list(characters), "bubbles": list(bubbles)}


def test_cuts_are_stored_on_the_scene_node(svc):
    scene = _create(svc, "scene", {
        "title": "1막",
        "text": "긴 본문",
        "cuts": [_cut(bubbles=[{"speaker": None, "text": "비가 왔다"}])],
    })
    raw = svc._ref(scene["node_id"]).get().to_dict()
    # 구조는 Firestore, 산문은 Supabase — 갈라지는 자리다.
    assert raw["cuts"][0]["bubbles"][0]["text"] == "비가 왔다"
    assert "cuts" not in svc.sb.table("studio_scene_nodes").select("*") \
        .eq("node_id", scene["node_id"]).execute().data[0]


def test_deleting_a_background_used_by_a_cut_is_blocked(svc):
    bg = _create(svc, "asset", {"kind": "background", "gcs_url": "gs://b/x.png"})
    _create(svc, "scene", {"title": "1막", "cuts": [_cut(background=bg["node_id"])]})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, bg["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"


def test_deleting_a_character_placed_in_a_cut_is_blocked(svc):
    # character_refs에는 없고 컷 배치에만 있는 인물 — 컷을 안 보면 놓친다.
    ch = _create(svc, "character", {"static": {"name": "리나"}})
    _create(svc, "scene", {"title": "1막", "character_refs": [],
                           "cuts": [_cut(characters=[{"node_id": ch["node_id"], "x": 0.5}])]})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, ch["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"


def test_deleting_a_speaker_of_a_bubble_is_blocked(svc):
    ch = _create(svc, "character", {"static": {"name": "리나"}})
    _create(svc, "scene", {"title": "1막",
                           "cuts": [_cut(bubbles=[{"speaker": ch["node_id"], "text": "안녕"}])]})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, ch["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"


def test_a_scene_with_no_cuts_blocks_nothing(svc):
    bg = _create(svc, "asset", {"kind": "background", "gcs_url": "gs://b/x.png"})
    _create(svc, "scene", {"title": "1막"})
    svc.delete_node(UID, bg["node_id"])          # 참조가 없으면 지워진다
    assert [n["type"] for n in svc.list_nodes(UID)] == ["scene"]


def test_cuts_survive_a_restore(svc):
    scene = _create(svc, "scene", {"title": "1막",
                                   "cuts": [_cut(bubbles=[{"speaker": None, "text": "첫 판"}])]})
    nid = scene["node_id"]
    svc.create_version(UID, nid, event="publish")
    svc.update_node(UID, nid, StudioGraphNodeUpdateRequest(
        base_updated_at=svc.get_node(UID, nid)["updated_at"], data={"cuts": []}))
    assert svc.get_node(UID, nid)["cuts"] == []

    restored = svc.restore_version(UID, nid, 1)
    assert restored["cuts"][0]["bubbles"][0]["text"] == "첫 판"


# ── 쇼츠 샷 리스트 (v1.3 §5.6) ───────────────────────────────

def _shot(background=None, characters=(), speaker=None):
    return {"shot_id": "shot_1", "cut_id": "cut_1", "background": background,
            "characters": list(characters), "camera": "still", "seconds": 4.0,
            "speaker": speaker, "text": "늦었어."}


def test_shots_live_next_to_cuts_on_the_scene(svc):
    scene = _create(svc, "scene", {"title": "1막", "cuts": [_cut()], "shots": [_shot()]})
    raw = svc._ref(scene["node_id"]).get().to_dict()
    assert raw["shots"][0]["seconds"] == 4.0 and raw["cuts"] == [_cut()]


def test_deleting_a_background_used_only_by_a_shot_is_blocked(svc):
    # 컷을 지우고 샷만 남긴 씬 — 여기서 샷을 안 보면 배경이 지워진다.
    bg = _create(svc, "asset", {"kind": "background", "gcs_url": "gs://b/x.png"})
    _create(svc, "scene", {"title": "1막", "cuts": [], "shots": [_shot(background=bg["node_id"])]})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, bg["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"


def test_deleting_a_shot_voice_or_actor_is_blocked(svc):
    voice = _create(svc, "character", {"static": {"name": "리나"}})
    actor = _create(svc, "character", {"static": {"name": "세라"}})
    _create(svc, "scene", {"title": "1막", "shots": [
        _shot(speaker=voice["node_id"], characters=[{"node_id": actor["node_id"], "x": 0.5}])]})
    for nid in (voice["node_id"], actor["node_id"]):
        with pytest.raises(AppError) as e:
            svc.delete_node(UID, nid)
        assert e.value.code == "STUDIO_NODE_REFERENCED"


# ── POD 굿즈 디자인 (v1.3 §5.2) ──────────────────────────────

def test_goods_are_stored_on_the_work_node(svc):
    art = _create(svc, "asset", {"kind": "illustration", "gcs_url": "gs://b/a.png",
                                 "width": 2000, "height": 3000})
    work = _create(svc, "work", {"kind": "vn", "title": "달빛", "goods": [
        {"goods_id": "gd_1", "product": "photo_card", "asset": art["node_id"], "title": "리나 포토카드"}]})
    assert svc.get_node(UID, work["node_id"])["goods"][0]["product"] == "photo_card"


def test_deleting_an_asset_used_by_goods_is_blocked(svc):
    # 인쇄 파일의 원본이 지워지면 그 굿즈는 만들 수 없다.
    art = _create(svc, "asset", {"kind": "illustration", "gcs_url": "gs://b/a.png"})
    _create(svc, "work", {"kind": "vn", "goods": [
        {"goods_id": "gd_1", "product": "mug", "asset": art["node_id"]}]})
    with pytest.raises(AppError) as e:
        svc.delete_node(UID, art["node_id"])
    assert e.value.code == "STUDIO_NODE_REFERENCED"


# ── 삭제가 남기는 것 ─────────────────────────────────────────

def test_delete_asset_removes_the_object(svc, monkeypatch):
    """노드만 지우면 그림 파일은 아무도 못 찾는 채로 남아 요금만 낸다."""
    deleted: list[str] = []
    monkeypatch.setattr("app.shared.media_storage.delete_by_url",
                        lambda url: deleted.append(url) or True)

    asset = _create(svc, "asset", {"kind": "background", "gcs_url": "https://x/a.webp"})
    svc.delete_node(UID, asset["node_id"])
    assert deleted == ["https://x/a.webp"]


def test_delete_world_removes_its_rag_rows(svc):
    """인덱싱 훅은 저장할 때만 청소한다 — 노드가 사라지면 여기서 지워야 한다."""
    world = _create(svc, "world", {"name": "에테르"})
    svc.sb.table("studio_rag").insert(
        {"node_id": world["node_id"], "unit_type": "lore", "unit_id": "lore"}).execute()

    svc.delete_node(UID, world["node_id"])
    assert svc.sb.table("studio_rag").select("*").execute().data == []


def test_delete_work_removes_its_translations(svc):
    work = _create(svc, "work", {"kind": "vn", "title": "달빛"})
    svc.write_work_translation(UID, work["node_id"], "en", {"nd_x": {"name": "Moon"}})

    svc.delete_node(UID, work["node_id"])
    assert svc.sb.table("studio_work_translations").select("*").execute().data == []


# ── 크기 상한 ────────────────────────────────────────────────

def test_node_too_large_is_refused(svc):
    """한도에 닿으면 저장이 아니라 발행이 먼저 깨진다 — 다 그린 뒤에."""
    import app.domains.studio.services.node_graph_service as mod
    cuts = [{"id": f"c{i}", "bubbles": [{"text": "가" * 200}]} for i in range(3000)]
    with pytest.raises(AppError) as e:
        _create(svc, "scene", {"cuts": cuts})
    assert e.value.code == "STUDIO_NODE_TOO_LARGE"
    assert e.value.params["max_bytes"] == mod.NODE_MAX_BYTES


def test_growing_edits_are_measured_merged_not_per_patch(svc):
    """패치는 작은데 쌓인 쪽이 한도에 닿는다."""
    scene = _create(svc, "scene", {"cuts": [{"id": "c0"}]})
    big = [{"id": f"c{i}", "bubbles": [{"text": "가" * 200}]} for i in range(3000)]
    with pytest.raises(AppError) as e:
        svc.update_node(UID, scene["node_id"], StudioGraphNodeUpdateRequest(
            base_updated_at=scene["updated_at"], data={"cuts": big}))
    assert e.value.code == "STUDIO_NODE_TOO_LARGE"


def test_scene_text_over_the_documented_limit_is_refused(svc):
    import app.domains.studio.services.node_graph_service as mod
    with pytest.raises(AppError) as e:
        _create(svc, "scene", {"text": "가" * mod.SCENE_TEXT_MAX_BYTES})
    assert e.value.code == "STUDIO_SCENE_TEXT_TOO_LARGE"


# ── 출처(provenance) ─────────────────────────────────────────

_PROV = {"source": "orrery", "world": "w1", "event_ids": [3, 7],
         "harvested_at": "2026-11-23T01:02:03.000Z", "member": "noe",
         "touches": {"haru": 0.5}, "intensity": 0.8}


@pytest.mark.parametrize("node_type", ["world", "character", "event", "scene"])
def test_provenance_rides_on_harvested_node_types(svc, node_type):
    node = _create(svc, node_type, {"provenance": _PROV})
    assert svc.get_node(UID, node["node_id"])["provenance"] == _PROV


def test_provenance_minimal_shape_is_enough(svc):
    prov = {"source": "orrery", "world": "w1", "event_ids": [], "harvested_at": "2026-11-23T01:02:03+00:00"}
    assert _create(svc, "event", {"provenance": prov})["provenance"] == prov


def test_provenance_accepts_legacy_society_source(svc):
    """옛 이름(society)으로 저장된 출처도 그대로 받는다 — 이미 거둔 노드와의 호환."""
    prov = {**_PROV, "source": "society"}
    assert _create(svc, "event", {"provenance": prov})["provenance"] == prov


def test_work_has_no_provenance(svc):
    with pytest.raises(AppError) as e:
        _create(svc, "work", {"provenance": _PROV})
    assert e.value.code == "STUDIO_NODE_UNKNOWN_FIELDS"


@pytest.mark.parametrize("bad, field", [
    ("orrery", "provenance"),
    ({**_PROV, "source": "manual"}, "source"),
    ({**_PROV, "world": ""}, "world"),
    ({**_PROV, "event_ids": ["3"]}, "event_ids"),
    ({**_PROV, "event_ids": [True]}, "event_ids"),
    ({**_PROV, "harvested_at": "어제"}, "harvested_at"),
    ({**_PROV, "member": 1}, "member"),
    ({**_PROV, "touches": {"haru": "많이"}}, "touches"),
    ({**_PROV, "intensity": "0.8"}, "intensity"),
    ({**_PROV, "extra": 1}, "extra"),
])
def test_provenance_of_the_wrong_shape_is_refused(svc, bad, field):
    with pytest.raises(AppError) as e:
        _create(svc, "world", {"provenance": bad})
    assert e.value.code == "STUDIO_NODE_INVALID_PROVENANCE"
    assert e.value.params["field"] == field


def test_provenance_update_replaces_the_whole_object(svc):
    """노드 편집은 최상위 필드를 통째로 바꾼다 — 사건을 더할 때는 합친 것을 보낸다."""
    node = _create(svc, "world", {"provenance": _PROV})
    merged = {**_PROV, "event_ids": [3, 7, 9]}
    updated = svc.update_node(UID, node["node_id"], StudioGraphNodeUpdateRequest(
        base_updated_at=node["updated_at"], data={"provenance": {**merged, "touches": {}}}))
    assert updated["provenance"]["event_ids"] == [3, 7, 9] and updated["provenance"]["touches"] == {}
    with pytest.raises(AppError):
        svc.update_node(UID, node["node_id"], StudioGraphNodeUpdateRequest(
            base_updated_at=updated["updated_at"], data={"provenance": {"event_ids": [1]}}))


def test_provenance_survives_fork_and_restore(svc):
    node = _create(svc, "character", {"name": "노에", "provenance": _PROV})
    svc.create_version(UID, node["node_id"])
    current = svc.get_node(UID, node["node_id"])
    svc.update_node(UID, node["node_id"], StudioGraphNodeUpdateRequest(
        base_updated_at=current["updated_at"], data={"provenance": {**_PROV, "event_ids": [1]}}))
    restored = svc.restore_version(UID, node["node_id"], 1)
    assert restored["provenance"] == _PROV
    fork = svc.fork_node(UID, node["node_id"], SimpleNamespace(
        base_updated_at=restored["updated_at"], version_no=None))
    assert fork["provenance"] == _PROV
