import pytest
from app.domains.game.services.story_manager import StoryManager

def test_apply_state_changes_basic():
    sm = StoryManager()

    layer2 = {
                "char_states": {
            "char_1": {
                "is_protagonist": False,
                "values": "",
                "emotion": {"희": 50, "노": 50, "애": 50, "락": 50},
                "energy": {"체력": 100, "이성": 100, "의지": 100},
                "impairment": {"부상": 0, "스트레스": 0, "피로": 0},
                "relationships": {},
                "revealed_secrets": [],
                "location": {"region": "", "place": ""}
            }
        },
        "world_state": {
            "events": {"event_1": {"stage": 1.0}},
            "active_event_ids": ["event_1"],
            "finished_event_ids": [],
            "possible_event_ids": [],
            "current_time": {},
            "current_site": {}
        }
    }

    state_changes = {
        "char_states": [
            {
                "character_id": "char_1",
                "emotion_delta": {"희": 10},
                "energy_delta": {"체력": -5},
                "impairment_delta": {"부상": 5},
                "location": {"region": "Seoul", "place": "Gangnam"},
                "relationship_delta": [
                    {"character_id": "char_2", "호의": 20, "호칭": "친구"}
                ],
                "reveal_secret": "secret_1"
            }
        ],
        "current_time": {"year": "2023", "time_period": "아침"},
        "current_site": {"region": "Busan"}
    }

    events = [
        {"event_id": "event_1", "priority": 1, "max_stage": 5, "triggers": {}}
    ]

    stage_advances = sm.apply_state_changes(
        layer2=layer2,
        state_changes=state_changes,
        events=events,
        estimated_change=10,
        estimated_risk=10,
        actor_id=None,
        player_character_ids=["char_1"]
    )

    assert layer2["char_states"]["char_1"]["emotion"]["희"] == 51 # 50 + 10 * (10/100) = 51
    assert layer2["char_states"]["char_1"]["energy"]["체력"] == 100 # 100 + (-5) * 0.1 = 99.5 => 100
    assert layer2["char_states"]["char_1"]["location"]["region"] == "Seoul"
    assert "secret_1" in layer2["char_states"]["char_1"]["revealed_secrets"]
    assert layer2["world_state"]["current_time"]["year"] == "2023"
    assert layer2["world_state"]["current_site"]["region"] == "Busan"
    assert stage_advances == [] # risk 10 => 0.1 => 1.0 -> 1.1
