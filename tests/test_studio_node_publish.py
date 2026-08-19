"""StudioNodePublish — Work 노드 → contents_* 매핑·발행. create_content은 mock."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.core.errors import AppError
from app.domains.studio.services.node_publish_service import (
    StudioNodePublishService,
    build_publish_request,
)
from app.models.studio import StudioGraphNodeCreateRequest, StudioGraphNodeUpdateRequest

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase


# ── build_publish_request (순수 매핑) ────────────────────────

def test_build_derives_initial_relations_from_char_states():
    work = {"type": "work", "title": "달빛", "synopsis": "복수극",
            "refs": [{"node_id": "c1"}, {"node_id": "c2"}, {"node_id": "s1"}]}
    by_id = {
        "c1": {"node_id": "c1", "type": "character", "static": {"name": "리나"}, "is_protagonist": True},
        "c2": {"node_id": "c2", "type": "character", "static": {"name": "세라"}},
        "s1": {"node_id": "s1", "type": "scene", "order": 0, "character_refs": ["c1"]},
    }
    # 최초(min-scene) 관계: 리나 → 세라
    char_states = {"c1": {"relationships": {"c2": {"affection": 60, "hostility": 10,
                                                   "trust": 40, "fear": 5}}}, "c2": {}}
    scene_bodies = {"s1": {"text": "본문", "summary": "요약"}}

    out = build_publish_request(work, by_id, char_states, scene_bodies)

    assert out["title"] == "달빛"
    assert out["initial_relations"] == [
        {"char_a": "리나", "char_b": "세라", "affection": 60, "hostility": 10, "trust": 40, "fear": 5}]
    # context 합본 + offset/size
    assert out["context"] == "본문"
    assert out["scenes"][0]["offset"] == 0 and out["scenes"][0]["size"] == len("본문")
    assert out["scenes"][0]["canonical_characters"] == ["리나"]
    assert {c["static"]["name"] for c in out["characters"]} == {"리나", "세라"}


def test_build_carries_the_theme_bgm_the_author_picked():
    work = {"type": "work", "title": "달빛", "refs": [{"node_id": "c1"}, {"node_id": "s1"}],
            "publish_settings": {"audio": {"theme_bgm": {
                "url": "https://cdn/track.mp3", "catalog_item_id": "bgm_01"}}}}
    by_id = {"c1": {"node_id": "c1", "type": "character", "static": {"name": "리나"}},
             "s1": {"node_id": "s1", "type": "scene", "order": 0}}

    out = build_publish_request(work, by_id, {"c1": {}}, {"s1": {"text": "본문"}})

    assert out["audio_settings"] == {
        "theme_bgm": {"url": "https://cdn/track.mp3", "catalog_item_id": "bgm_01"}}


def test_build_leaves_audio_empty_when_nothing_was_picked():
    # 빈 dict가 맞는 답이다 — 런타임은 audio_settings가 비면 BGM 힌트를 내지 않는다.
    work = {"type": "work", "title": "달빛", "refs": [{"node_id": "c1"}, {"node_id": "s1"}]}
    by_id = {"c1": {"node_id": "c1", "type": "character", "static": {"name": "리나"}},
             "s1": {"node_id": "s1", "type": "scene", "order": 0}}
    bodies = {"s1": {"text": "본문"}}

    for settings in ({}, {"audio": {}}, {"audio": {"theme_bgm": {"url": "  "}}}):
        work["publish_settings"] = settings
        out = build_publish_request(work, by_id, {"c1": {}}, bodies)
        assert out["audio_settings"] == {}, settings


def test_build_does_not_pass_character_bgm_through():
    """인물별 BGM은 발행 시점에 옮길 수 없다 — 키가 맞지 않는다.

    `character_bgm`의 키는 `create_content`가 그때 새로 매기는 `char_...` id이고
    `audio_settings`는 이름 해소 없이 그대로 저장된다. 스튜디오 노드 id나 이름을
    넣으면 런타임 조회가 조용히 빗나가므로, 작가가 어떻게든 넣어 뒀더라도 싣지 않는다.
    """
    work = {"type": "work", "title": "달빛", "refs": [{"node_id": "c1"}, {"node_id": "s1"}],
            "publish_settings": {"audio": {
                "theme_bgm": {"url": "https://cdn/t.mp3"},
                "character_bgm": {"c1": {"희": {"url": "https://cdn/joy.mp3"}}}}}}
    by_id = {"c1": {"node_id": "c1", "type": "character", "static": {"name": "리나"}},
             "s1": {"node_id": "s1", "type": "scene", "order": 0}}

    out = build_publish_request(work, by_id, {"c1": {}}, {"s1": {"text": "본문"}})

    assert out["audio_settings"] == {"theme_bgm": {"url": "https://cdn/t.mp3"}}


def test_build_carries_the_multiplayer_settings_the_author_chose():
    work = {"type": "work", "title": "달빛", "refs": [{"node_id": "c1"}, {"node_id": "s1"}],
            "publish_settings": {"multiplayer": {
                "max_players": 4, "game_mode": "async", "conflict_resolution": "majority",
                "turn_time_limit": 30, "party_size_limit": 2,
                "individual_activity_allowed": True, "game_rules": "밤에는 이동 금지",
                "unknown_key": "무시된다"}}}
    by_id = {"c1": {"node_id": "c1", "type": "character", "static": {"name": "리나"}},
             "s1": {"node_id": "s1", "type": "scene", "order": 0}}

    out = build_publish_request(work, by_id, {"c1": {}}, {"s1": {"text": "본문"}})

    assert out["max_players"] == 4
    assert out["game_mode"] == "async"
    assert out["conflict_resolution"] == "majority"
    assert out["turn_time_limit"] == 30
    assert out["individual_activity_allowed"] is True
    assert out["game_rules"] == "밤에는 이동 금지"
    # 모르는 키는 버린다 — ContentCreateRequest가 모르는 필드를 받고 터지지 않게.
    assert "unknown_key" not in out


def test_build_leaves_multiplayer_alone_when_the_author_said_nothing():
    # 빠져 있는 것과 1인으로 정한 것은 같은 결과지만 같은 뜻이 아니다. 안 정했으면
    # 아무 키도 넣지 않고, 기본값 판단은 ContentCreateRequest에 맡긴다.
    work = {"type": "work", "title": "달빛", "refs": [{"node_id": "c1"}, {"node_id": "s1"}]}
    by_id = {"c1": {"node_id": "c1", "type": "character", "static": {"name": "리나"}},
             "s1": {"node_id": "s1", "type": "scene", "order": 0}}

    out = build_publish_request(work, by_id, {"c1": {}}, {"s1": {"text": "본문"}})

    for field in ("max_players", "game_mode", "turn_time_limit", "party_size_limit"):
        assert field not in out, field


def test_build_requires_title_and_characters():
    with pytest.raises(AppError) as e:
        build_publish_request({"type": "work", "title": "", "refs": []}, {}, {}, {})
    assert e.value.code == "STUDIO_PUBLISH_VALIDATION"


def test_build_context_concat_with_world_lore():
    work = {"type": "work", "title": "T", "refs": [{"node_id": "w1"}, {"node_id": "c1"},
                                                   {"node_id": "s1"}, {"node_id": "s2"}]}
    by_id = {
        "w1": {"node_id": "w1", "type": "world", "lore_text": "설정", "era": "고대"},
        "c1": {"node_id": "c1", "type": "character", "static": {"name": "A"}},
        "s1": {"node_id": "s1", "type": "scene", "order": 0},
        "s2": {"node_id": "s2", "type": "scene", "order": 1},
    }
    bodies = {"s1": {"text": "씬1"}, "s2": {"text": "씬2"}}
    out = build_publish_request(work, by_id, {"c1": {}}, bodies)
    assert out["context"] == "설정\n\n씬1\n\n씬2"
    assert out["background"]["era"] == "고대"
    # 두 번째 씬 offset = len("설정")+2 + len("씬1")+2
    assert out["scenes"][1]["offset"] == len("설정") + 2 + len("씬1") + 2


# ── 서비스 발행 (create_content mock) ────────────────────────

UID = "uid1"


@pytest.fixture
def svc():
    db = FakeDB()
    db.collection("users").document(UID).set({"subscription": {"plan": "pro"}})
    return StudioNodePublishService(db, FakeSupabase())


def _seed_work(svc):
    g = svc.graph
    c1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "리나"}}))
    c2 = g.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "세라"}}))
    g.update_node(UID, c1["node_id"], StudioGraphNodeUpdateRequest(
        base_updated_at=c1["updated_at"],
        data={"variables": [{"order": 0, "delta": {"relationships": {
            c2["node_id"]: {"affection": 50, "hostility": 0, "trust": 30, "fear": 0}}}}]}))
    scene_text = ("리나는 창백한 달빛 아래에서 오랜 원수인 세라와 마침내 마주쳤다. "
                  "가슴 깊이 묵혀 두었던 복수의 감정이 조용히, 그러나 뜨겁게 피어올랐다.")
    s1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="scene", order=0,
                                                         data={"text": scene_text, "summary": "조우"}))
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛", "synopsis": "리나의 복수극 이야기입니다",
        "refs": [{"node_id": c1["node_id"]}, {"node_id": c2["node_id"]}, {"node_id": s1["node_id"]}]}))
    return work, c2["node_id"]


def test_publish_calls_create_content_and_sets_marker(svc):
    work, sera_id = _seed_work(svc)
    cid = "cnt_1"
    svc.db.collection("contents_public").document(cid).set({})
    svc.db.collection("contents_private").document(cid).set({})

    captured = {}
    def _fake_create(self, uid, req, user_data=None):
        captured["req"] = req
        return cid

    with patch("app.domains.content.services.content_service.ContentService.create_content", _fake_create):
        out = svc.publish(UID, work["node_id"])

    assert out["content_id"] == cid and out["publish_no"] == 1
    # A-4 마커 + studio_meta 기록
    assert svc.db.collection("contents_public").document(cid).get().to_dict()["managed_by_studio"] is True
    meta = svc.db.collection("contents_private").document(cid).get().to_dict()["studio_meta"]
    assert meta["source_work_id"] == work["node_id"] and meta["publish_no"] == 1
    # initial_relations가 최초 관계에서 도출되어 create_content로 전달됨
    rels = captured["req"].initial_relations
    assert rels and rels[0].char_a == "리나" and rels[0].char_b == "세라"
    # Work 노드에 발행 이력
    published = svc.graph.get_node(UID, work["node_id"])["studio"]["published"]
    assert published[0]["content_id"] == cid


def test_publish_copies_assets_and_substitutes_urls(svc):
    g = svc.graph
    asset = g.create_node(UID, StudioGraphNodeCreateRequest(type="asset", data={
        "kind": "character_base",
        "gcs_url": "https://storage.googleapis.com/test-bucket/studio_assets/uid1/nd_a.png"}))
    c1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={
        "static": {"name": "리나", "base_image": asset["node_id"]}}))
    scene_text = ("리나는 창백한 달빛 아래에서 오랜 원수와 마주쳤다. "
                  "가슴 깊이 묵혀 두었던 복수의 감정이 조용히 피어올랐다.")
    s1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="scene", order=0,
                                                         data={"text": scene_text, "summary": "조우"}))
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛", "synopsis": "리나의 복수극 이야기입니다",
        "refs": [{"node_id": c1["node_id"]}, {"node_id": s1["node_id"]}]}))

    cid = "cnt_asset"
    svc.db.collection("contents_public").document(cid).set({})
    # create_content이 캐릭터를 contents_private에 기록한다고 가정
    svc.db.collection("contents_private").document(cid).set({"characters": [{"static": {"name": "리나"}}]})

    copied = "https://storage.googleapis.com/test-bucket/contents/uid1/cnt_asset/assets/a.png"
    with patch("app.domains.content.services.content_service.ContentService.create_content",
               lambda self, uid, req, user_data=None: cid), \
         patch.object(StudioNodePublishService, "_copy_asset", lambda self, src, dest: copied):
        svc.publish(UID, work["node_id"])

    priv = svc.db.collection("contents_private").document(cid).get().to_dict()
    assert priv["characters"][0]["static"]["base_image_url"] == copied
    # 발행물에 studio_assets/ URL 0건
    import json as _json
    assert "studio_assets/" not in _json.dumps(priv, default=str)


def test_publish_rejects_non_work_node(svc):
    ch = svc.graph.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "x"}}))
    with pytest.raises(AppError) as e:
        svc.publish(UID, ch["node_id"])
    assert e.value.code == "STUDIO_NODE_TYPE_MISMATCH"
