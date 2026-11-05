from app.shared.context_metrics import context_size_fields


def test_context_size_fields_separates_state_rag_and_history():
    layer2 = {
        "history_reference_need": 0.0,
        "choices_history": [
            {"turn": i, "user_action": f"action-{i}", "dialogue": []}
            for i in range(1, 8)
        ],
    }
    state = {
        "char_states": {"a": {"emotion": {"희": 50}}},
        "active_event_ids": ["evt1"],
        "possible_event_ids": ["evt2"],
    }
    chunks = [{"text": "abc"}, {"text": "defgh"}]

    fields = context_size_fields(
        layer2_state=layer2,
        state_snapshot=state,
        scene_chunks=chunks,
        system_prompt="system",
        user_message="user",
    )

    assert fields["contextSourceChars"]["rag"] == 8
    assert fields["contextChars"]["totalPrompt"] == 10
    assert fields["contextSourceMeta"]["historyTurns"] == 5
    assert fields["contextSourceMeta"]["ragChunks"] == 2
    assert fields["contextSourceMeta"]["stateCharacters"] == 1
    assert fields["contextSourceMeta"]["activeEvents"] == 1
    assert fields["contextSourceMeta"]["possibleEvents"] == 1
    assert fields["contextEstimatedTokens"]["totalPrompt"] == 3


def test_context_size_fields_expands_history_window_for_high_need():
    layer2 = {
        "history_reference_need": 1.0,
        "choices_history": [{"turn": i} for i in range(12)],
    }

    fields = context_size_fields(
        layer2_state=layer2,
        state_snapshot={},
        scene_chunks=[],
        system_prompt="",
        user_message="",
    )

    assert fields["contextSourceMeta"]["historyTurns"] == 10
