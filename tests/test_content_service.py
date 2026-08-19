import pytest
from app.domains.content.services.content_service import (
    _to_extracted_event_dict,
    _to_extracted_character_dict,
    _build_extracted_scenes_meta,
    _normalize_extracted_event_triggers,
    _resolve_character_bgm_keys,
)

def test_to_extracted_event_dict():
    raw_event = {
        "event_id": "ev1",
        "name": "Test Event",
        "summary": "Summary",
        "first_occurrence_condition": {"time": 10},
        "second_occurrence_condition": {"event_stages": ["stage1"]},
        "trigger_required_characters": ["char1"],
    }
    res = _to_extracted_event_dict(raw_event)
    assert res["event_id"] == "ev1"
    assert res["description"] == "Summary"
    assert res["triggers"]["current_time"] == 10
    assert res["triggers"]["event_stages"] == ["stage1"]
    assert res["triggers"]["required_characters"] == ["char1"]

def test_to_extracted_character_dict():
    raw_char = {
        "name": "Alice",
        "static": {"name": "Alice", "gender": "female"},
        "is_protagonist": True
    }
    existing = {"Alice": {"character_id": "existing_id_1"}}
    res = _to_extracted_character_dict(raw_char, existing)
    assert res["character_id"] == "existing_id_1"
    assert res["static"]["name"] == "Alice"
    assert res["static"]["gender"] == "female"
    assert res["is_protagonist"] is True

def test_build_extracted_scenes_meta():
    raw_scenes = [
        {"scene_id": "sc1", "summary": "sc1 summary"},
    ]
    res = _build_extracted_scenes_meta(raw_scenes)
    assert len(res) == 1
    assert res[0]["scene_id"] == "sc1"
    assert res[0]["summary"] == "sc1 summary"

if __name__ == "__main__":
    pytest.main(["-v", "test_content_service.py"])


# ── 인물별 BGM 키 (이름 → character_id) ──────────────────────

def _roster():
    return [
        {"character_id": "char_aaa", "static": {"name": "리나"}},
        {"character_id": "char_bbb", "static": {"name": "세라"}},
    ]


def test_character_bgm_written_by_name_is_resolved_to_ids():
    """새 작품을 처음 저장할 때는 화면에 character_id가 없어 이름이 키로 온다.

    그대로 두면 런타임(`_compute_bgm_hint`)이 character_id로 찾다가 못 찾고, 인물별
    BGM이 **오류 없이** 울리지 않는다. 작가는 왜 안 나오는지 알 방법이 없다.
    """
    out = _resolve_character_bgm_keys(
        {"character_bgm": {"리나": {"희": {"url": "u1"}}}}, _roster())

    assert out["character_bgm"] == {"char_aaa": {"희": {"url": "u1"}}}


def test_keys_that_are_already_ids_are_left_alone():
    # 재저장(편집)에서는 화면이 id를 그대로 보낸다.
    out = _resolve_character_bgm_keys(
        {"character_bgm": {"char_bbb": {"락": {"url": "u2"}}}}, _roster())

    assert out["character_bgm"] == {"char_bbb": {"락": {"url": "u2"}}}


def test_a_name_shared_by_two_characters_is_not_guessed():
    # 겹치는 이름은 build_name_to_id가 빼 버린다. 엉뚱한 인물에 붙이느니 울리지 않는다.
    roster = [{"character_id": "char_a", "static": {"name": "리나"}},
              {"character_id": "char_b", "static": {"name": "리나"}}]
    out = _resolve_character_bgm_keys({"character_bgm": {"리나": {"희": {"url": "u"}}}}, roster)

    assert out["character_bgm"] == {"리나": {"희": {"url": "u"}}}


def test_other_audio_settings_are_untouched():
    out = _resolve_character_bgm_keys(
        {"theme_bgm": {"url": "t"}, "sfx_overrides": {"success": {"url": "s"}}}, _roster())

    assert out == {"theme_bgm": {"url": "t"}, "sfx_overrides": {"success": {"url": "s"}}}
    assert _resolve_character_bgm_keys(None, _roster()) == {}
