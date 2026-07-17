"""VN 퍼블리시 — 매핑 순수 함수 + 발행 오케스트레이션 + A-4 마커·URL 치환."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.studio.services.vn_publish_service import (
    StudioVnPublishService,
    build_publish_request,
)
from tests.test_studio_node_service import PID, UID, FakeDB

NOW = datetime.now(timezone.utc)
STUDIO_URL = "https://storage.googleapis.com/bkt/studio_assets/uid1/prj_test/nd_a1.png"

PROJECT = {"project_id": PID, "owner_uid": UID, "primary_locale": "ko",
           "node_count": {}, "published_contents": [], "updated_at": NOW}

NODES = [
    {"node_id": "nd_w", "type": "world", "parent_id": None, "order": 1,
     "era_i18n": {"ko": "중세"}, "time_of_day": "evening", "special": "fantasy",
     "description_i18n": {"ko": "왕국의 변경"}, "lore_text_i18n": {"ko": "세계관 설정 본문 " * 5},
     "background_image": "nd_a1", "updated_at": NOW},
    {"node_id": "nd_c", "type": "character", "parent_id": None, "order": 2,
     "static": {"name": "아린", "gender": "female", "base_image": "nd_a1", "custom_i18n": {"ko": "x"}},
     "behavioral": {"goals": "생존"}, "is_protagonist": True, "updated_at": NOW},
    {"node_id": "nd_s", "type": "story", "parent_id": None, "order": 3,
     "title_i18n": {"ko": "변경의 기사", "en": "Border Knight"},
     "synopsis_i18n": {"ko": "변경을 지키는 기사의 이야기다."},
     "genre_i18n": {"ko": "판타지"}, "world_ref": "nd_w", "character_refs": ["nd_c"],
     "initial_relations": [], "is_adult": False, "updated_at": NOW},
    {"node_id": "nd_sc1", "type": "scene", "parent_id": "nd_s", "order": 1,
     "text_i18n": {"ko": "첫 씬의 본문이다."}, "summary_i18n": {"ko": "도입"},
     "character_refs": ["nd_c"], "event_ref": "nd_e", "event_stage_labels": [1], "updated_at": NOW},
    {"node_id": "nd_e", "type": "event", "parent_id": "nd_s", "order": 1,
     "name_i18n": {"ko": "각성"}, "description_i18n": {"ko": "기사가 각성한다"},
     "priority": 1, "scene_refs": ["nd_sc1"], "updated_at": NOW},
    {"node_id": "nd_a1", "type": "asset", "parent_id": None, "order": 1,
     "kind": "character_base", "gcs_url": STUDIO_URL, "updated_at": NOW},
]


def test_build_request_maps_fields_and_offsets():
    built = build_publish_request(PROJECT, NODES, "nd_s", {"nd_a1": "https://x/copied.png"})
    kw = built["kwargs"]
    assert kw["title"] == "변경의 기사" and kw["background"]["era"] == "중세"
    ch = kw["characters"][0]["static"]
    assert ch["base_image_url"] == "https://x/copied.png"
    assert "custom_i18n" not in ch  # 화이트리스트 외 필드 제거
    assert kw["events"][0]["event_id"] == "nd_e" and kw["events"][0]["scene_ids"] == ["nd_sc1"]
    sc = kw["scenes"][0]
    # offset/size가 context 합본 내 실제 위치를 가리킨다
    assert kw["context"][sc["offset"]:sc["offset"] + sc["size"]] == "첫 씬의 본문이다."
    assert sc["canonical_characters"] == ["아린"]
    assert built["referenced_asset_ids"] == ["nd_a1"]


@pytest.mark.parametrize("mutate,field", [
    (lambda n: n["nd_s"].update({"synopsis_i18n": {"ko": "짧다"}}), "synopsis_i18n"),
    (lambda n: n["nd_s"].update({"character_refs": []}), "character_refs"),
    (lambda n: n["nd_s"].update({"world_ref": None}), "world_ref"),
])
def test_build_request_validation(mutate, field):
    nodes = [dict(n) for n in NODES]
    mutate({n["node_id"]: n for n in nodes})
    with pytest.raises(AppError) as e:
        build_publish_request(PROJECT, nodes, "nd_s", {})
    assert e.value.code == "STUDIO_PUBLISH_VALIDATION"
    assert e.value.params["field"] == field


def _make_db():
    db = FakeDB()
    db.collection("studio_projects").document(PID).set(PROJECT)
    for n in NODES:
        db.collection("studio_projects").document(PID).collection("nodes").document(n["node_id"]).set(n)
    db.collection("users").document(UID).set({
        "nickname": "작가", "subscription": {"plan": "pro"}, "creator_grade": {"grade": "creator"}})
    return db


def _fake_create_content(db):
    def create(uid, req, user_data=None):
        cid = "cnt_test1"
        db.collection("contents_public").document(cid).set({
            "content_id": cid, "author_uid": uid, "title": req.title, "status": "saved"})
        db.collection("contents_private").document(cid).set({
            "content_id": cid,
            "characters": [{"character_id": "char_1", "static": dict(c.static.model_dump())}
                           for c in req.characters]})
        return cid
    return create


@pytest.mark.asyncio
async def test_publish_sets_marker_meta_and_swaps_urls():
    db = _make_db()
    svc = StudioVnPublishService(db)
    content_svc = MagicMock()
    content_svc.create_content.side_effect = _fake_create_content(db)
    with patch.object(svc.versions, "_upload", return_value="https://gcs/studio_versions/v1.json"), \
         patch.object(svc, "_copy_asset",
                      return_value="https://storage.googleapis.com/bkt/contents/uid1/cnt_test1/assets/nd_a1.png") as copy, \
         patch("app.domains.content.services.content_service.ContentService", return_value=content_svc):
        result = await svc.publish(UID, PID, "nd_s")

    assert result["content_id"] == "cnt_test1"
    assert result["publish_no"] == 1 and result["source_version_no"] == 1
    copy.assert_called_once()

    pub = db.collection("contents_public").document("cnt_test1").get().to_dict()
    assert pub["managed_by_studio"] is True  # A-4 마커
    assert pub["title_i18n"] == {"ko": "변경의 기사", "en": "Border Knight"}

    priv = db.collection("contents_private").document("cnt_test1").get().to_dict()
    assert priv["studio_meta"]["publish_no"] == 1
    assert priv["studio_meta"]["source_version_no"] == 1
    # character_id 보존 + 복제 URL 치환, studio_assets/ 잔존 0건
    assert priv["characters"][0]["character_id"] == "char_1"
    assert "contents/uid1/cnt_test1/assets" in priv["characters"][0]["static"]["base_image_url"]
    import json as _json
    assert "studio_assets/" not in _json.dumps(priv, default=str)

    # 발행 이력 + publish 버전 메타 기록
    project = db.collection("studio_projects").document(PID).get().to_dict()
    assert project["published_contents"][0]["content_id"] == "cnt_test1"
    versions = db.collection("studio_projects").document(PID).collection("versions").docs
    assert list(versions.values())[0]["kind"] == "publish"


@pytest.mark.asyncio
async def test_publish_failure_rolls_back_new_docs():
    db = _make_db()
    svc = StudioVnPublishService(db)
    content_svc = MagicMock()
    content_svc.create_content.side_effect = _fake_create_content(db)
    with patch.object(svc.versions, "_upload", return_value="https://gcs/v1.json"), \
         patch.object(svc, "_copy_asset", side_effect=AppError("STUDIO_PUBLISH_ASSET_COPY_FAILED")), \
         patch("app.domains.content.services.content_service.ContentService", return_value=content_svc):
        with pytest.raises(AppError):
            await svc.publish(UID, PID, "nd_s")

    assert db.collection("contents_public").document("cnt_test1").get().to_dict() is None
    assert db.collection("contents_private").document("cnt_test1").get().to_dict() is None
