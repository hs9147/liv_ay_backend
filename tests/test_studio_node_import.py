"""이관 — 앱 콘텐츠를 노드 그래프로 되돌린다 (결정 5).

가장 강한 검사는 **왕복**이다: 콘텐츠 → 노드 → 다시 발행 페이로드. 발행 매핑
(`build_publish_request`)을 그대로 통과시켜, 되돌린 노드가 원래와 같은 것을 다시
만들어 내는지 본다. 한쪽만 보면 "빈 값을 넣고도 이관됐다"가 통과한다.
"""
from unittest.mock import patch

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.node_import_service import StudioNodeImportService
from app.domains.studio.services.node_publish_service import build_publish_request

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

UID = "uid1"
CID = "cnt_app_1"

LORE = "달빛 아래 왕국은 오래 전에 갈라졌다."
SCENE1 = "리나는 창백한 달빛 아래에서 세라와 마주쳤다."
SCENE2 = "세라는 아무 말 없이 칼을 내렸다."
CONTEXT = f"{LORE}\n\n{SCENE1}\n\n{SCENE2}"


@pytest.fixture
def svc():
    db = FakeDB()
    return StudioNodeImportService(db, FakeSupabase())


def _seed_content(db, **pub_overrides):
    db.collection("contents_public").document(CID).set({
        "content_id": CID, "author_uid": UID, "title": "달빛 아래",
        "synopsis": "리나의 복수극", "is_adult": False, **pub_overrides})
    db.collection("contents_private").document(CID).set({
        "content_id": CID, "author_uid": UID,
        "context_storage_url": "gs://bucket/contents/ctx.txt",
        "characters": [
            {"character_id": "char_a", "static": {"name": "리나", "gender": "female",
                                                  "base_image_url": "https://cdn/rina.png"},
             "behavioral": {"goals": "복수"}, "is_protagonist": True},
            {"character_id": "char_b", "static": {"name": "세라", "gender": "female"},
             "behavioral": {}, "is_protagonist": False},
        ],
        "initial_relations": [
            {"char_a": "리나", "char_b": "세라", "affection": 10, "hostility": 70,
             "trust": 5, "fear": 20}],
        "background": {"era": "고대", "time_of_day": "night", "special": "none",
                       "description": "갈라진 왕국"},
        "events": [{"event_id": "ev_old", "name": "재회", "description": "둘이 만난다",
                    "triggers": {"current_time": 3}, "priority": 2, "allow_repeat": False,
                    "scene_ids": ["sc_old_1"], "stage_range": [1, 3]}],
        "scenes": [
            {"scene_id": "sc_old_1", "summary": "조우", "canonical_characters": ["리나", "세라"],
             "event_id": "ev_old", "event_stage_labels": ["만남"],
             "offset": len(LORE) + 2, "size": len(SCENE1)},
            {"scene_id": "sc_old_2", "summary": "물러섬", "canonical_characters": ["세라"],
             "event_id": "", "event_stage_labels": [],
             "offset": len(LORE) + len(SCENE1) + 4, "size": len(SCENE2)},
        ],
        "audio_settings": {"theme_bgm": {"url": "https://cdn/theme.mp3"}},
        "max_players": 4, "game_mode": "async", "party_size_limit": 2,
    })


def _import(svc, **pub_overrides):
    _seed_content(svc.db, **pub_overrides)
    # 이름을 직접 import했으므로 그 모듈에 바인딩된 이름을 갈아 끼운다.
    with patch("app.domains.studio.services.node_import_service.download_context",
               return_value=CONTEXT):
        return svc.import_content(UID, CID)


def _nodes_by_type(svc, work_id):
    work = svc.graph.get_node(UID, work_id)
    by_id = {r["node_id"]: svc.graph.get_node(UID, r["node_id"]) for r in work["refs"]}
    return work, by_id


# ── 되돌린 것 ────────────────────────────────────────────────

def test_import_rebuilds_the_graph_and_takes_the_work_under_studio(svc):
    out = _import(svc)

    assert out["created"] == {"work": 1, "world": 1, "character": 2, "scene": 2, "event": 1}
    # A-4: 이관 뒤 편집 원본은 하나다 — 앱 편집 경로가 막힌다.
    assert svc.db.collection("contents_public").document(CID).get().to_dict()["managed_by_studio"] is True
    # 재발행이 **같은 content_id를 고치도록** 이력에 넣는다. 이관은 새 작품을 만드는
    # 일이 아니다.
    published = svc.graph.get_node(UID, out["work_node_id"])["studio"]["published"]
    assert published == [{"content_id": CID, "publish_no": 0, "imported": True}]


def test_import_freezes_a_version_at_the_moment_it_arrived(svc):
    # 결정 7: 버전을 남기는 사건 다섯 중 하나가 import다. 손대기 전으로 돌아갈 수 있어야
    # 이관이 되돌릴 수 있는 동작이 된다.
    out = _import(svc)
    versions = svc.graph.list_versions(UID, out["work_node_id"])

    assert [v["event"] for v in versions] == ["import"]


def test_scene_bodies_are_cut_back_out_of_the_context(svc):
    # 본문은 GCS 한 덩어리이고 씬은 offset/size로만 표시된다. 잘못 자르면 씬이
    # 이웃 문장을 물고 들어오거나 잘린 채로 저작된다.
    out = _import(svc)
    _, by_id = _nodes_by_type(svc, out["work_node_id"])
    scenes = sorted([n for n in by_id.values() if n["type"] == "scene"], key=lambda n: n["order"])

    assert [s["text"] for s in scenes] == [SCENE1, SCENE2]
    assert [s["summary"] for s in scenes] == ["조우", "물러섬"]
    # 앞머리는 세계관 lore가 된다 — 발행이 그 순서로 붙였기 때문이다.
    world = next(n for n in by_id.values() if n["type"] == "world")
    assert world["lore_text"] == LORE
    assert world["era"] == "고대"


def test_references_are_remapped_to_the_new_nodes(svc):
    """옛 scene_id·event_id를 그대로 두면 아무 데도 닿지 않는다."""
    out = _import(svc)
    _, by_id = _nodes_by_type(svc, out["work_node_id"])
    scenes = sorted([n for n in by_id.values() if n["type"] == "scene"], key=lambda n: n["order"])
    event = next(n for n in by_id.values() if n["type"] == "event")

    assert event["scene_refs"] == [scenes[0]["node_id"]]
    assert scenes[0]["event_ref"] == event["node_id"]
    assert scenes[1].get("event_ref") in (None, "")   # 사건이 없던 씬은 없는 채로
    # 씬의 등장인물도 이름이 아니라 node_id로
    characters = {n["static"]["name"]: n["node_id"]
                  for n in by_id.values() if n["type"] == "character"}
    assert scenes[0]["character_refs"] == [characters["리나"], characters["세라"]]


def test_initial_relations_come_back_as_the_first_variable_delta(svc):
    # 발행이 인물의 최초 상태에서 initial_relations를 만든다. 역방향이 없으면
    # 왕복 한 번에 관계가 사라진다.
    out = _import(svc)
    _, by_id = _nodes_by_type(svc, out["work_node_id"])
    characters = {n["static"]["name"]: n for n in by_id.values() if n["type"] == "character"}

    delta = characters["리나"]["variables"][0]["delta"]["relationships"]
    assert delta[characters["세라"]["node_id"]] == {
        "affection": 10, "hostility": 70, "trust": 5, "fear": 20}


def test_publish_settings_are_put_back_where_publishing_reads_them(svc):
    out = _import(svc)
    work = svc.graph.get_node(UID, out["work_node_id"])

    settings = work["publish_settings"]
    assert settings["audio"] == {"theme_bgm": {"url": "https://cdn/theme.mp3"}}
    assert settings["multiplayer"] == {"max_players": 4, "game_mode": "async",
                                       "party_size_limit": 2}


def test_adult_flag_survives_the_import(svc):
    # 이 값은 work 노드에 자리가 없어서 발행이 늘 False로 내보내고 있었다.
    out = _import(svc, is_adult=True)
    assert svc.graph.get_node(UID, out["work_node_id"])["is_adult"] is True


# ── 왕복 ─────────────────────────────────────────────────────

def test_round_trip_produces_the_same_publish_payload(svc):
    """콘텐츠 → 노드 → 발행 페이로드가 원래 콘텐츠와 같은 것을 말하는가."""
    out = _import(svc)
    work, by_id = _nodes_by_type(svc, out["work_node_id"])
    char_states = {n["node_id"]: svc.graph.character_state(UID, n["node_id"], "display")["state"]
                   for n in by_id.values() if n["type"] == "character"}
    bodies = {n["node_id"]: {"text": n.get("text", ""), "summary": n.get("summary", "")}
              for n in by_id.values() if n["type"] == "scene"}

    payload = build_publish_request(work, by_id, char_states, bodies)

    assert payload["title"] == "달빛 아래"
    assert payload["synopsis"] == "리나의 복수극"
    assert payload["context"] == CONTEXT
    assert {c["static"]["name"] for c in payload["characters"]} == {"리나", "세라"}
    assert payload["characters"][0]["static"]["base_image_url"] == "https://cdn/rina.png"
    assert payload["initial_relations"] == [
        {"char_a": "리나", "char_b": "세라", "affection": 10, "hostility": 70,
         "trust": 5, "fear": 20}]
    assert payload["background"]["era"] == "고대"
    assert payload["events"][0]["name"] == "재회"
    assert payload["max_players"] == 4 and payload["game_mode"] == "async"
    assert payload["audio_settings"] == {"theme_bgm": {"url": "https://cdn/theme.mp3"}}
    assert payload["is_adult"] is False


# ── 거절 ─────────────────────────────────────────────────────

def test_other_peoples_content_is_refused(svc):
    _seed_content(svc.db)
    svc.db.collection("contents_public").document(CID).update({"author_uid": "someone_else"})
    with pytest.raises(AppPermissionError):
        svc.import_content(UID, CID)


def test_content_already_under_studio_is_refused(svc):
    # 두 Work가 같은 콘텐츠를 맡으면 편집 원본이 둘이 된다 (A-4가 막는 것).
    _import(svc)
    with pytest.raises(AppError) as e:
        svc.import_content(UID, CID)
    assert e.value.code == "STUDIO_ALREADY_MANAGED"


def test_missing_content_is_refused(svc):
    with pytest.raises(AppError) as e:
        svc.import_content(UID, "nope")
    assert e.value.code == "CONTENT_NOT_FOUND"


# ── 이관 후보 ────────────────────────────────────────────────

def test_candidates_are_my_works_with_their_state_shown(svc):
    """이미 맡은 것도 숨기지 않는다 — 목록에서 사라지면 어디 갔는지 알 수 없다."""
    _seed_content(svc.db)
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
    # 남의 작품·지운 작품은 없다.
    assert all(i["content_id"] not in {"cnt_3", "cnt_4"} for i in items)
