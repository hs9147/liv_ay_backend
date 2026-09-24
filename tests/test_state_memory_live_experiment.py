from experiments.state_memory_vs_rag_live import (
    LiveFact,
    _parse_scene_id,
    _pick_latest_for_key,
)


def test_live_fact_round_trip():
    fact = LiveFact(seq=12, key="location", value="library")
    assert fact.scene_id == "state-012-location-library"
    assert _parse_scene_id(fact.scene_id) == (12, "location", "library")


def test_recency_rerank_picks_latest_same_key():
    rows = [
        {"scene_id": "state-003-location-cafe", "text": "character ari location is cafe"},
        {"scene_id": "state-009-location-library", "text": "character ari location is library"},
        {"scene_id": "state-007-emotion-angry", "text": "character ari emotion is angry"},
    ]
    value, tokens = _pick_latest_for_key(rows, "location")
    assert value == "library"
    assert tokens > 0
