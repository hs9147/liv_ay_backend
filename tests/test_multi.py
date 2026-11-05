import pytest
from app.domains.game.routes.multi import _strip_other_parties
from app.domains.game.services.party_service import (
    PartyService, _build_actor_layer2, _fetch_scene_chunks, _fetch_free_play_chunks,
    _save_turn_history,
)
from app.core.errors import AppError
from unittest.mock import MagicMock, AsyncMock, patch
from types import SimpleNamespace
from app.models.party import ActionSubmitRequest

def test_strip_other_parties_empty_data():
    data = {}
    uid = "user1"
    result = _strip_other_parties(data, uid)
    assert result == {}
    assert "layer2_state" not in result

def test_strip_other_parties_removes_layer2_state():
    data = {"layer2_state": "some_state"}
    uid = "user1"
    result = _strip_other_parties(data, uid)
    assert "layer2_state" not in result
    assert result == {}

def test_strip_other_parties_other_party():
    data = {
        "room_players": {
            "user1": {"party_id": "partyA"}
        },
        "parties": {
            "partyB": {
                "current_scene": {
                    "status": "active",
                    "details": "secret_info"
                },
                "display_scene": {"some_data": "to_be_nullified"}
            }
        }
    }
    uid = "user1"
    result = _strip_other_parties(data, uid)
    partyB = result["parties"]["partyB"]
    assert partyB["current_scene"] == {"status": "active"}
    assert partyB["display_scene"] is None

def test_strip_other_parties_other_party_no_status():
    data = {
        "room_players": {
            "user1": {"party_id": "partyA"}
        },
        "parties": {
            "partyB": {
                "current_scene": {
                    "details": "secret_info"
                }
            }
        }
    }
    uid = "user1"
    result = _strip_other_parties(data, uid)
    partyB = result["parties"]["partyB"]
    assert partyB["current_scene"] is None
    assert partyB["display_scene"] is None

def test_strip_other_parties_own_party_merges_display_scene_and_filters_choices():
    my_ds = {"choices": [{"character_id": "char1", "text": "C1"}, {"character_id": "char2", "text": "C2"}, {"text": "Common"}]}
    data = {
        "room_players": {
            "user1": {"party_id": "partyA"}
        },
        "parties": {
            "partyA": {
                "members": {
                    "user1": {"character_id": "char1"}
                },
                "current_scene": {
                    "choices": [
                        {"character_id": "char1", "text": "C1"},
                        {"character_id": "char2", "text": "C2"},
                        {"text": "Common"}
                    ]
                }
            }
        }
    }
    uid = "user1"
    result = _strip_other_parties(data, uid, my_display_scene=my_ds)
    partyA = result["parties"]["partyA"]

    assert len(partyA["display_scene"]["choices"]) == 2
    assert partyA["display_scene"]["choices"][0]["text"] == "C1"
    assert partyA["display_scene"]["choices"][1]["text"] == "Common"

    assert len(partyA["current_scene"]["choices"]) == 2
    assert partyA["current_scene"]["choices"][0]["text"] == "C1"
    assert partyA["current_scene"]["choices"][1]["text"] == "Common"

def test_strip_other_parties_invalid_pdata():
    data = {
        "room_players": {
            "user1": {"party_id": "partyA"}
        },
        "parties": {
            "partyA": "invalid_data"
        }
    }
    uid = "user1"
    result = _strip_other_parties(data, uid)
    assert result["parties"]["partyA"] == "invalid_data"


def test_actor_history_is_scoped_without_changing_shared_history():
    state = {"world_state": {"active_event_ids": ["a", "b"]},
             "party_states": {"partyA": {"active_event_ids": ["a"]}},
             "choices_history": [{"actor_id": "partyA", "turn": 1},
                                 {"actor_id": "partyB", "turn": 1}]}
    actor = _build_actor_layer2(state, "partyA")
    assert actor["choices_history"] == [{"actor_id": "partyA", "turn": 1}]
    assert len(state["choices_history"]) == 2
    assert _build_actor_layer2({"choices_history": []}, "partyA")["choices_history"] == []


def test_history_document_ids_do_not_collide_between_actors():
    db = MagicMock()
    _save_turn_history(db, "room", actor_id="partyA", turn=1, scene={}, choice_text=None)
    _save_turn_history(db, "room", actor_id="solo_user", turn=1, scene={}, choice_text=None)
    col = db.collection.return_value.document.return_value.collection.return_value
    assert col.document.call_args_list[0] != col.document.call_args_list[1]
    assert col.document.return_value.set.call_args.args[0]["actor_id"] == "solo_user"


@pytest.mark.asyncio
async def test_party_rag_does_not_fetch_possible_future_events():
    rag = MagicMock(fetch_scene_chunks=AsyncMock(return_value=[]))
    await _fetch_scene_chunks(rag, "content", {"world_state": {
        "active_event_ids": ["active"], "possible_event_ids": ["future"],
        "events": {"active": {"stage": 1}},
    }})
    assert rag.fetch_scene_chunks.await_args.kwargs["event_ids"] == ["active"]


@pytest.mark.asyncio
async def test_free_play_query_keeps_current_action_when_history_is_long():
    with patch("app.shared.embedding_service.search_similar_scenes", new_callable=AsyncMock) as search:
        search.return_value = []
        await _fetch_free_play_chunks("content", {"choices_history": [
            {"outcome_description": "X" * 1000}]}, "CURRENT_ACTION", {"scenes": []})
    query = search.await_args.args[1]
    assert query.startswith("CURRENT_ACTION") and len(query) <= 500


@pytest.mark.asyncio
async def test_party_builder_receives_own_summary_and_previous_cast():
    svc = PartyService(MagicMock())
    previous_cast = [{"character_id": "char_a"}]
    party = SimpleNamespace(members={}, current_scene={"characters_on_scene": previous_cast})
    room = SimpleNamespace(parties={"partyA": party}, game_language="ko")
    state = {"turn_count": 2, "world_state": {"active_event_ids": ["a", "b"],
             "events": {"a": {"stage": 1, "stage_summary": "OWN_SUMMARY"},
                        "b": {"stage": 4, "stage_summary": "OTHER_SUMMARY"}}},
             "party_states": {"partyA": {"active_event_ids": ["a"]}}, "choices_history": []}
    with patch("app.shared.context_builder.ContextBuilder") as builder, \
         patch("app.shared.rag_service.RagService") as rag:
        rag.return_value.fetch_scene_chunks = AsyncMock(return_value=[])
        builder.return_value.build_game_prompt.side_effect = AppError("CAPTURE_PROMPT")
        with pytest.raises(AppError, match="CAPTURE_PROMPT"):
            await svc._generate_party_scene("room", "partyA", "content", {}, {}, state, [], room)
    args = builder.return_value.build_game_prompt.call_args.kwargs
    assert args["stage_summary"] == "a: OWN_SUMMARY"
    assert args["prev_characters_on_scene"] == previous_cast


@pytest.mark.asyncio
async def test_solo_turn_reuses_history_storage_and_preserves_previous_outfit():
    svc = PartyService(MagicMock())
    svc.monitor = MagicMock()
    svc._apply_pool_background = MagicMock()
    svc._resolve_style = MagicMock()
    svc._id_to_nickname_map = MagicMock(return_value={})
    previous = {"characters_on_scene": [{"character_id": "char_player",
                "current_state": {"outfit": "SOLO_COAT"}}]}
    svc.db.collection.return_value.document.return_value.collection.return_value.document.return_value.get.return_value = MagicMock(
        exists=True, to_dict=MagicMock(return_value={"scene": previous}))
    party = SimpleNamespace(members={"user": SimpleNamespace(character_id="char_player")},
                            current_scene={}, known_characters=[])
    room = SimpleNamespace(content_id="content", game_language="ko", room_players={}, layer2_state={
        "turn_count": 3, "world_state": {}, "party_states": {"user": {}}})
    with patch("app.domains.game.services.party_service.load_content", return_value=({}, {
             "characters": [{"character_id": "char_player"}]})), \
         patch("app.domains.game.services.party_service._charge_coin", return_value=(3, False, 97)), \
         patch("app.domains.game.services.party_service._record_play_turns"), \
         patch("app.shared.vertex_ai_service.VertexAIService") as ai, \
         patch("app.shared.rag_service.RagService") as rag:
        ai.return_value.generate_scene = AsyncMock(return_value=({
            "dialogue": [], "choices": [], "characters_on_scene": []}, 0.0))
        rag.return_value.fetch_scene_chunks = AsyncMock(return_value=[])
        await svc._process_solo_turn("user", "room", "partyA", party, room,
                                     ActionSubmitRequest(custom_text="continue"))
    _, user_prompt = ai.return_value.generate_scene.await_args.args
    assert "SOLO_COAT" in user_prompt
    writes = svc.db.collection.return_value.document.return_value.collection.return_value.document.return_value.set.call_args_list
    saved_history = [call.args[0] for call in writes if call.args[0].get("actor_id") == "user"]
    assert len(saved_history) == 1
    assert saved_history[0]["turn"] == 4
