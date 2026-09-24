from app.shared.context_builder import ContextBuilder
from app.shared.state_memory import StateMemory


def test_state_memory_snapshot_is_detached_from_layer2():
    layer2 = {
        "turn_count": 7,
        "world_state": {
            "current_time": {"date": "9/24", "time_period": "밤"},
            "current_site": {"region": "서울", "place": "옥상"},
            "events": {
                "evt_active": {"stage": 3.0, "stage_summary": "위기"},
                "evt_unused": {"stage": 0.0},
            },
            "active_event_ids": ["evt_active"],
            "possible_event_ids": [],
            "finished_event_ids": [],
        },
        "char_states": {
            "char_a": {
                "location": {"region": "서울", "place": "옥상"},
                "emotion": {"희": 10, "노": 70, "애": 20, "락": 10},
            }
        },
    }

    snapshot = StateMemory.snapshot(layer2)
    snapshot["current_site"]["place"] = "카페"
    snapshot["char_states"]["char_a"]["emotion"]["노"] = 0

    assert layer2["world_state"]["current_site"]["place"] == "옥상"
    assert layer2["char_states"]["char_a"]["emotion"]["노"] == 70
    assert "evt_active" in snapshot["events"]
    assert "evt_unused" not in snapshot["events"]


def test_context_builder_uses_explicit_state_snapshot_as_current_truth():
    builder = ContextBuilder()
    layer2 = {
        "turn_count": 2,
        "choices_history": [
            {
                "turn": 1,
                "outcome_description": "과거에는 카페에 있었다.",
                "dialogue": [],
                "user_action": "밖으로 나왔다",
            }
        ],
        "world_state": {
            "current_time": {"date": "9/23", "time_period": "오후"},
            "current_site": {"region": "서울", "place": "카페"},
        },
        "char_states": {},
    }
    snapshot = {
        "turn_count": 2,
        "current_time": {"date": "9/24", "time_period": "밤"},
        "current_site": {"region": "서울", "place": "옥상"},
        "events": {},
        "active_event_ids": [],
        "possible_event_ids": [],
        "finished_event_ids": [],
        "char_states": {},
    }
    characters = [{
        "character_id": "char_a",
        "is_protagonist": True,
        "static": {"name": "아리"},
    }]

    message = builder._build_user_message(
        layer2,
        choice_text=None,
        chars_to_show=characters,
        state_snapshot=snapshot,
        all_characters=characters,
    )

    assert "[Authoritative current state]" in message
    assert "9/24 밤" in message
    assert "서울 옥상" in message
    assert "과거에는 카페에 있었다." in message
