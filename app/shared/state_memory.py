"""Authoritative current-state projection for game prompts.

RAG/history answer "what evidence is relevant?". StateMemory answers
"what is true now?". The persisted Layer2 schema remains unchanged; this module
creates a detached snapshot so prompt construction cannot accidentally mutate
session state.
"""
from __future__ import annotations

from copy import deepcopy


class StateMemory:
    """Project mutable Layer2 state into an explicit current-state snapshot."""

    @staticmethod
    def snapshot(layer2_state: dict) -> dict:
        world = layer2_state.get("world_state") or {}
        events = world.get("events") or {}
        active_ids = list(world.get("active_event_ids") or [])
        possible_ids = list(world.get("possible_event_ids") or [])
        finished_ids = list(world.get("finished_event_ids") or [])

        relevant_event_ids = set(active_ids) | set(possible_ids) | set(finished_ids)
        if relevant_event_ids:
            event_state = {
                event_id: deepcopy(events[event_id])
                for event_id in relevant_event_ids
                if event_id in events
            }
        else:
            event_state = {}

        return {
            "turn_count": int(layer2_state.get("turn_count") or 0),
            "current_time": deepcopy(world.get("current_time") or {}),
            "current_site": deepcopy(world.get("current_site") or {}),
            "events": event_state,
            "active_event_ids": active_ids,
            "possible_event_ids": possible_ids,
            "finished_event_ids": finished_ids,
            "char_states": deepcopy(layer2_state.get("char_states") or {}),
        }
