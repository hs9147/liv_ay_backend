from app.shared.context_builder import ContextBuilder
from app.shared.state_memory import StateMemory
from app.shared.rag_service import RagService
from app.core.errors import AppError
from unittest.mock import MagicMock
import pytest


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


@pytest.fixture
def scene_inputs():
    return {
        "characters": [
            {"character_id": cid, "is_protagonist": cid == "char_player",
             "static": {"name": name, "personality": f"PROFILE_{cid}"}}
            for cid, name in [("char_player", "Player"), ("char_old", "Old"),
                              ("char_new", "New"), ("char_remote", "Remote")]
        ],
        "background": {}, "is_adult": False, "choice_text": "continue",
        "events": [{"event_id": eid, "name": eid, "description": f"DESC_{eid}"}
                   for eid in ["event_active", "event_finished", "event_future"]],
        "layer2_state": {
            "turn_count": 7, "choices_history": [],
            "char_states": {"char_old": {"emotion": {"희": 30},
                "revealed_secrets": ["FACT_HOME_MOONPORT"]}},
            "world_state": {"active_event_ids": ["event_active"],
                "possible_event_ids": [], "finished_event_ids": ["event_finished"],
                "events": {"event_active": {"stage": 1.25}},
                "current_site": {"place": "Cafe"}},
        },
        "scene_chunks": [{"scene_id": "scene_selected", "event_id": "event_active",
                           "event_stage": 1, "text": "New enters."}],
        "scenes_meta": [
            {"scene_id": "scene_selected", "event_id": "event_active", "canonical_characters": ["New"]},
            {"scene_id": "scene_future", "event_id": "event_active", "canonical_characters": ["Remote"]},
        ],
        "prev_characters_on_scene": [{"character_id": "char_old",
            "current_state": {"outfit": "BLUE_COAT", "appearance": "WET_HAIR"}}],
    }


@pytest.mark.parametrize("active_ids", [[], ["missing_event"]])
def test_no_active_event_never_includes_all_event_descriptions(scene_inputs, active_ids):
    scene_inputs["layer2_state"]["world_state"]["active_event_ids"] = active_ids
    system, _ = ContextBuilder().build_game_prompt(**scene_inputs)
    assert all(f"DESC_{eid}" not in system for eid in ("event_active", "event_finished", "event_future"))


@pytest.mark.parametrize("free_play", [False, True])
def test_selected_scene_character_is_included_without_future_scene_cast(scene_inputs, free_play):
    if free_play:
        scene_inputs["layer2_state"]["world_state"]["active_event_ids"] = []
    system, _ = ContextBuilder().build_game_prompt(**scene_inputs)
    assert "[Character: char_new]" in system
    assert "PROFILE_char_remote" not in system
    assert "char_new enters." in system


def test_fact_outfit_and_exact_event_state_reach_prompt(scene_inputs):
    _, user = ContextBuilder().build_game_prompt(**scene_inputs)
    for value in ("FACT_HOME_MOONPORT", "BLUE_COAT", "WET_HAIR", "event_active", "1.25"):
        assert value in user
    assert "event_finished" not in user


def test_onstage_temp_identity_and_state_are_preserved(scene_inputs):
    cid = "temp_merchant_female_성인_A"
    scene_inputs["prev_characters_on_scene"].append({"character_id": cid,
        "temp_role": {"name": "Tara", "role_hint": "merchant", "gender": "female"}})
    scene_inputs["layer2_state"]["char_states"][cid] = {"goals": "RECOVER_PARCEL"}
    system, user = ContextBuilder().build_game_prompt(**scene_inputs)
    assert f"[Character: {cid}]" in system
    assert "Tara" in system
    assert "RECOVER_PARCEL" in user


def test_history_is_evidence_and_old_oversized_items_are_dropped(scene_inputs):
    scene_inputs["layer2_state"]["choices_history"] = [
        {"turn": 1, "outcome_description": "X" * 20_000},
        {"turn": 2, "outcome_description": "LATEST_RESULT", "user_action": "LATEST_ACTION"},
    ]
    _, user = ContextBuilder().build_game_prompt(**scene_inputs)
    assert "X" * 20_000 not in user
    assert "LATEST_ACTION" in user and "LATEST_RESULT" in user
    assert user.index("LATEST_RESULT") < user.index("[Authoritative current state]")


def test_oversized_latest_history_or_required_state_fails_explicitly(scene_inputs):
    scene_inputs["layer2_state"]["choices_history"] = [{"turn": 7, "outcome_description": "X" * 40_000}]
    with pytest.raises(AppError, match="CONTEXT_BUDGET_EXCEEDED"):
        ContextBuilder().build_game_prompt(**scene_inputs)
    scene_inputs["layer2_state"]["choices_history"] = []
    scene_inputs["layer2_state"]["char_states"]["char_old"]["revealed_secrets"] = ["X" * 40_000]
    with pytest.raises(AppError, match="CONTEXT_BUDGET_EXCEEDED"):
        ContextBuilder().build_game_prompt(**scene_inputs)


def test_source_budget_is_shared_per_event_and_continues_at_last_position(scene_inputs):
    scene_inputs["scene_chunks"] = [
        {"scene_id": "anchor", "event_id": "event_active", "event_stage": 1,
         "role": "anchor", "last_position": 0.5, "text": "X" * 5000 + "A" * 5000},
        {"scene_id": "adjacent", "event_id": "event_active", "event_stage": 2,
         "role": "adjacent", "text": "B" * 10000},
    ]
    system, _ = ContextBuilder().build_game_prompt(**scene_inputs)
    source = system.split("[Scene source text]", 1)[-1]
    assert "X" * 100 not in source
    assert "A" * 1200 in source and "B" * 300 in source
    assert "B" * 301 not in source
    assert scene_inputs["scene_chunks"][0]["text"].startswith("X" * 5000)


@pytest.mark.asyncio
async def test_rag_uses_each_event_stage_and_only_advances_forward():
    rows = [{"event_id": eid, "scene_id": f"{eid}_{stage}", "event_stage": stage,
             "offset": 0, "size": 10} for eid in ("a", "b") for stage in (1, 4)]
    db = MagicMock()
    db.collection.return_value.document.return_value.collection.return_value.where.return_value.stream.return_value = [
        MagicMock(to_dict=MagicMock(return_value=row)) for row in rows
    ]
    chunks = await RagService(db).fetch_scene_chunks("content", ["a", "b"],
        {"a": {"stage": 1}, "b": {"stage": 4, "last_scene_id": "b_4", "stuck_count": 1}})
    assert [(c["event_id"], c["event_stage"]) for c in chunks] == [("a", 1), ("b", 4)]
