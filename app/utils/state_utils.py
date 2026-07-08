def collect_stage_summaries(layer2_state: dict) -> str:
    world_state = layer2_state.get("world_state", {})
    events_state = world_state.get("events", {})
    active_ids = world_state.get("active_event_ids", [])
    if not active_ids:
        return ""
    parts: list[str] = []
    for eid in active_ids:
        ev = events_state.get(eid, {})
        summary = ev.get("stage_summary", "")
        if summary:
            parts.append(f"{eid}: {summary}")
    return "\n".join(parts)
