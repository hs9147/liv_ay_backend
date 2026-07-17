import pytest
from app.domains.content.services.content_service import (
    _to_extracted_event_dict,
    _to_extracted_character_dict,
    _build_extracted_scenes_meta,
    _normalize_extracted_event_triggers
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
