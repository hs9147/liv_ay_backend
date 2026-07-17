import pytest
from app.domains.game.routes.multi import _strip_other_parties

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
