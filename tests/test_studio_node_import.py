"""이관 — 앱 콘텐츠(원문 + 원작 도서관)를 노드 그래프로 되돌린다 (결정 5).

가장 강한 검사는 **왕복**이다: 원문 → 도서관 → 노드 → 다시 발행 원문. 발행이 만드는
원문(`studio_source_text`)이 처음 원문과 같은지 본다. 한쪽만 보면 "빈 값을 넣고도
이관됐다"가 통과한다.
"""
import asyncio
from unittest.mock import patch

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.canon.build import CanonBuilder
from app.domains.canon.store import MemoryCanonStore
from app.domains.studio.services.node_import_service import StudioNodeImportService
from app.domains.studio.services.node_publish_service import StudioNodePublishService, studio_source_text

from tests.canon.test_canon import fake_embed
from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

UID = "uid1"
CID = "cnt_app_1"

LORE = "달빛 아래 왕국은 오래 전에 갈라졌다."
SOURCE = (f"{LORE}\n\n제1회 조우\n리나는 창백한 달빛 아래에서 세라와 마주쳤다.\n\n"
          "제2회 물러섬\n세라는 아무 말 없이 칼을 내렸다.")

EXTRACT = {
    "제1회": {"summary": "리나와 세라가 마주친다.",
             "characters": [{"name": "리나", "aliases": ["달의 검"], "faction": "왕국", "description": "복수를 꿈꾸는 검사",
                             "role": "세라와 마주침"},
                            {"name": "세라", "description": "리나의 원수", "role": "마주침"}],
             "events": [{"summary": "달빛 아래 조우", "characters": ["리나", "세라"], "place": "성벽"}]},
    "제2회": {"summary": "세라가 칼을 내린다.",
             "characters": [{"name": "세라", "role": "칼을 내림"}],
             "events": [{"summary": "세라가 물러선다", "characters": ["세라"]}]},
}


async def fake_llm(system, user, max_tokens):
    import json
    for key in ("제2회", "제1회"):
        if f"[{key}" in user:
            return json.dumps(EXTRACT[key], ensure_ascii=False)
    return '{"summary": "줄거리"}'


@pytest.fixture
def svc():
    return StudioNodeImportService(FakeDB(), FakeSupabase())


def _seed_content(svc, status="ready", **pub_overrides):
    store = MemoryCanonStore()
    asyncio.run(CanonBuilder(store, fake_llm, fake_embed).build(CID, SOURCE))
    svc.db.collection("contents_public").document(CID).set({
        "content_id": CID, "author_uid": UID, "title": "달빛 아래",
        "synopsis": "리나의 복수극", "is_adult": False, **pub_overrides})
    svc.db.collection("contents_private").document(CID).set({
        "content_id": CID, "author_uid": UID,
        "canon": {"status": status, "source_url": "gs://bucket/canon/cnt_app_1/source.txt"}})
    return store


def _import(svc, **pub_overrides):
    store = _seed_content(svc, **pub_overrides)
    with patch("app.domains.studio.services.node_import_service.download_context", return_value=SOURCE):
        return asyncio.run(svc.import_content(UID, CID, store=store))


def _nodes_by_type(svc, work_id):
    work = svc.graph.get_node(UID, work_id)
    out = {}
    for r in work["refs"]:
        node = svc.graph.get_node(UID, r["node_id"])
        out.setdefault(node["type"], []).append(node)
    return work, out


def test_import_rebuilds_the_graph_and_takes_the_work_under_studio(svc):
    out = _import(svc)
    assert out["created"] == {"work": 1, "world": 1, "character": 2, "scene": 2, "event": 2}
    assert svc.db.collection("contents_public").document(CID).get().to_dict()["managed_by_studio"] is True
    work = svc.graph.get_node(UID, out["work_node_id"])
    assert work["studio"]["published"] == [{"content_id": CID, "publish_no": 0, "imported": True}]


def test_import_freezes_a_version_at_the_moment_it_arrived(svc):
    out = _import(svc)
    versions = svc.graph.list_versions(UID, out["work_node_id"])
    assert [v["event"] for v in versions] == ["import"]


def test_chapters_come_back_as_scenes_with_title_body_and_cast(svc):
    out = _import(svc)
    _, nodes = _nodes_by_type(svc, out["work_node_id"])
    scenes = sorted(nodes["scene"], key=lambda n: n["order"])
    assert [s["title"] for s in scenes] == ["조우", "물러섬"]
    assert scenes[0]["text"] == "리나는 창백한 달빛 아래에서 세라와 마주쳤다."
    assert scenes[0]["summary"] == "리나와 세라가 마주친다."
    names = {c["node_id"]: c["name"] for c in nodes["character"]}
    assert sorted(names[c] for c in scenes[0]["character_refs"]) == ["리나", "세라"]
    assert [names[c] for c in scenes[1]["character_refs"]] == ["세라"]
    assert nodes["world"][0]["lore_text"] == LORE


def test_cards_and_events_map_onto_nodes(svc):
    out = _import(svc)
    _, nodes = _nodes_by_type(svc, out["work_node_id"])
    rina = next(c for c in nodes["character"] if c["name"] == "리나")
    assert rina["static"] == {"name": "리나", "intro": "복수를 꿈꾸는 검사", "titles": ["달의 검"], "job": "왕국"}
    scene_ids = {s["node_id"] for s in nodes["scene"]}
    assert all(set(e["scene_refs"]) <= scene_ids and len(e["scene_refs"]) == 1 for e in nodes["event"])


def test_adult_flag_survives_the_import(svc):
    out = _import(svc, is_adult=True)
    assert svc.graph.get_node(UID, out["work_node_id"])["is_adult"] is True


def test_round_trip_produces_the_same_source(svc):
    """이관한 노드를 그대로 다시 발행하면 원래 원문이 나와야 한다."""
    out = _import(svc)
    work = svc.graph.get_node(UID, out["work_node_id"])
    by_id, bodies = StudioNodePublishService(svc.db, svc.graph.sb)._gather(UID, work)
    assert studio_source_text(work, by_id, bodies) == SOURCE


def test_unbuilt_library_is_refused(svc):
    _seed_content(svc, status="building")
    with pytest.raises(AppError) as e:
        asyncio.run(svc.import_content(UID, CID, store=MemoryCanonStore()))
    assert e.value.code == "CANON_NOT_READY"


def test_other_peoples_content_is_refused(svc):
    _seed_content(svc)
    svc.db.collection("contents_public").document(CID).update({"author_uid": "someone_else"})
    with pytest.raises(AppPermissionError):
        asyncio.run(svc.import_content(UID, CID, store=MemoryCanonStore()))


def test_content_already_under_studio_is_refused(svc):
    # 두 Work가 같은 콘텐츠를 맡으면 편집 원본이 둘이 된다 (A-4가 막는 것).
    _import(svc)
    with pytest.raises(AppError) as e:
        asyncio.run(svc.import_content(UID, CID, store=MemoryCanonStore()))
    assert e.value.code == "STUDIO_ALREADY_MANAGED"


def test_missing_content_is_refused(svc):
    with pytest.raises(AppError) as e:
        asyncio.run(svc.import_content(UID, "nope", store=MemoryCanonStore()))
    assert e.value.code == "CONTENT_NOT_FOUND"


# ── 이관 후보 ────────────────────────────────────────────────

def test_candidates_are_my_works_with_their_state_shown(svc):
    """이미 맡은 것도 숨기지 않는다 — 목록에서 사라지면 어디 갔는지 알 수 없다."""
    _seed_content(svc)
    svc.db.collection("contents_public").document("cnt_2").set(
        {"content_id": "cnt_2", "author_uid": UID, "title": "가", "managed_by_studio": True})
    svc.db.collection("contents_public").document("cnt_3").set(
        {"content_id": "cnt_3", "author_uid": "other", "title": "남의 작품"})
    svc.db.collection("contents_public").document("cnt_4").set(
        {"content_id": "cnt_4", "author_uid": UID, "title": "지운 것", "is_deleted": True})

    items = svc.candidates(UID)

    assert [i["content_id"] for i in items] == ["cnt_2", CID]     # 제목순
    assert items[0]["managed_by_studio"] is True
    assert items[1]["managed_by_studio"] is False
    assert all(i["content_id"] not in {"cnt_3", "cnt_4"} for i in items)
