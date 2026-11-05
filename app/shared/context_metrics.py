"""Prompt context size metrics.

These metrics are intentionally cheap and side-effect free. Token counts are
estimates (character count / 4) so they can be emitted on every turn without an
extra model/tokenizer call. Character counts remain the canonical raw measure.
"""
from __future__ import annotations

import json
import math


def _chars(value) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _estimated_tokens(chars: int) -> int:
    return math.ceil(chars / 4) if chars > 0 else 0


def context_size_fields(
    *,
    layer2_state: dict,
    state_snapshot: dict,
    scene_chunks: list[dict] | None,
    system_prompt: str,
    user_message: str,
) -> dict:
    """Return structured Cloud Logging fields for prompt composition.

    contextChars measures the actual strings sent to the model. Source metrics
    describe candidates before selection/trimming and are not prompt sections.
    """
    history = layer2_state.get("choices_history") or []
    need = layer2_state.get("history_reference_need", 0.0)
    try:
        need_f = float(need)
    except (TypeError, ValueError):
        need_f = 0.0
    window = 5 if need_f <= 0.5 else round(6 + (min(need_f, 1.0) - 0.5) / 0.5 * 4)
    recent_history = history[-window:] if len(history) > window else history

    rag_chars = sum(len((chunk.get("text") or "")) for chunk in (scene_chunks or []))
    state_chars = _chars(state_snapshot)
    history_chars = _chars(recent_history)
    system_chars = len(system_prompt or "")
    user_chars = len(user_message or "")
    total_chars = system_chars + user_chars

    return {
        "contextSourceChars": {
            "state": state_chars,
            "rag": rag_chars,
            "history": history_chars,
        },
        "contextChars": {
            "systemPrompt": system_chars,
            "userMessage": user_chars,
            "totalPrompt": total_chars,
        },
        "contextEstimatedTokens": {
            "systemPrompt": _estimated_tokens(system_chars),
            "userMessage": _estimated_tokens(user_chars),
            "totalPrompt": _estimated_tokens(total_chars),
        },
        "contextSourceMeta": {
            "historyTurns": len(recent_history),
            "ragChunks": len(scene_chunks or []),
            "stateCharacters": len(state_snapshot.get("char_states") or {}),
            "activeEvents": len(state_snapshot.get("active_event_ids") or []),
            "possibleEvents": len(state_snapshot.get("possible_event_ids") or []),
        },
    }
