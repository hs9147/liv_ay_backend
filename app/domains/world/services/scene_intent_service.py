"""story_manager 런타임 상태 → liv_ay_world 장면 의도 (scene intent).

**world가 studio를 직접 읽지 않는 이유가 여기 있다.** studio → `node_publish_service`
→ `contents_*` → `story_manager` 사슬이 이미 있고, `ScenePayload`의 서사 블록이 요구하는
것을 story_manager가 거의 그대로 들고 있다. world가 붙을 자리는 studio가 아니라 이 끝단이다.

**두 축이 나눠 채운다.**

| 채우는 것 | 누가 | 근거 |
|---|---|---|
| `sceneId` · `goal` · `cast[]` · 서사 블록 | **여기** | 인물·감정·관계·사건은 backend가 정본이다 |
| `regionId` · `cast[].spawn` · `cast[].templateId` | world의 `SceneGenerator` | 좌표와 자산은 세계의 것이고 backend는 자연어로만 말한다 |

그래서 이 함수는 **좌표를 만들지 않는다.** backend가 아는 장소는 `current_site{region,
place}` 같은 자연어이고, 그것을 격자 좌표로 옮기는 일은 world의 LLM 축이 한다 — 여기서
지어내면 같은 사실의 두 번째 출처가 생긴다.

어휘는 world가 backend에 맞췄다 (2026-08-25): 감정 `joy/anger/sadness/pleasure`
(= 희/노/애/락), 관계 `affection/hostility/trust/fear` (= 호의/악의/신뢰/두려움).

계약: liv_ay_world `schemas/story-adapter/scene-payload.schema.json` (서사 블록),
`Authoring/SceneIntentLoader.cs` (의도 파일 형태).
"""

_EMOTION_EN = {"희": "joy", "노": "anger", "애": "sadness", "락": "pleasure"}
_RELATION_EN = {"호의": "affection", "악의": "hostility", "신뢰": "trust", "두려움": "fear"}


def build_scene_intent(
    scene_id: str,
    goal: str,
    char_states: dict,
    world_state: dict,
    characters_on_scene: list[dict] | None = None,
    events: list[dict] | None = None,
    char_links: list[tuple[str, str]] | None = None,
) -> dict:
    """장면 의도 1건을 만든다. **순수 함수다** — Firestore도 시각도 보지 않는다.

    Args:
        scene_id: 장면 식별자. world의 `sceneId`가 된다.
        goal: 배치를 정할 근거가 되는 서사 한 줄. world의 LLM 축이 그대로 받는다.
        char_states: Layer2의 인물 상태. `{cid: {emotion, relationships, ...}}`
        world_state: Layer2의 세계 상태. `{events: {eid: {stage}}, finished_event_ids: [...]}`
        characters_on_scene: `GameScene.characters_on_scene`. 없으면 `char_states` 전원.
        events: 콘텐츠의 사건 목록. `stage_range`(0~6 정수 척도)로 진행도를 자른다.
        char_links: `(temp_id, real_id)` 쌍. `_merge_char_link_state`가 병합한 것.
    """
    cast_ids = (
        [c.get("character_id", "") for c in characters_on_scene]
        if characters_on_scene is not None
        else list(char_states)
    )
    cast_ids = [cid for cid in cast_ids if cid and cid in char_states]

    intent: dict = {
        "sceneId": scene_id,
        "goal": goal,
        # templateId·spawn은 넣지 않는다 — 세계의 자산과 좌표라 backend가 알 수 없다.
        "cast": [{"characterId": cid} for cid in cast_ids],
        "story": _story_block(char_states, world_state, cast_ids, events, char_links),
    }
    return intent


def _story_block(
    char_states: dict,
    world_state: dict,
    cast_ids: list[str],
    events: list[dict] | None,
    char_links: list[tuple[str, str]] | None,
) -> dict:
    story: dict = {}

    if char_links:
        story["charLinks"] = [
            {"tempCharacterId": temp, "realCharacterId": real}
            for temp, real in char_links
            if temp.startswith("temp_") and real
        ]

    deltas = [_state_delta(cid, char_states[cid]) for cid in cast_ids]
    deltas = [d for d in deltas if len(d) > 1]  # characterId만 남은 것은 보낼 값이 없다
    if deltas:
        story["stateDeltas"] = deltas

    progress = _progress(world_state, events)
    if progress:
        story["progress"] = progress

    flags = [
        {"flagId": eid, "value": True}
        for eid in (world_state.get("finished_event_ids") or [])
        if eid
    ]
    if flags:
        story["flags"] = flags

    # `exits`는 비운다. world에서 퇴장은 **그 세계에서 사라지는 것**이고 관계·감정을 함께
    # 잊는다(G-6). backend에는 그런 개념이 없다 — 인물이 이번 장면에 없다는 것은 다른
    # 방에 있다는 뜻일 수도 있고, 그것을 퇴장으로 옮기면 잠깐 자리를 비운 인물의 상태가
    # 조용히 지워진다. 사망·영구 이탈 표현이 backend에 생기면 그때 잇는다.
    return story


def _state_delta(character_id: str, state: dict) -> dict:
    delta: dict = {"characterId": character_id}

    emotions = {
        _EMOTION_EN[ko]: _clamp(value)
        for ko, value in (state.get("emotion") or {}).items()
        if ko in _EMOTION_EN
    }
    if emotions:
        delta["emotions"] = emotions

    relations: dict = {}
    for other_id, rel in (state.get("relationships") or {}).items():
        axes = {
            _RELATION_EN[ko]: _clamp(value)
            for ko, value in (rel or {}).items()
            if ko in _RELATION_EN
        }
        if axes:
            relations[other_id] = axes
    if relations:
        delta["relations"] = relations

    return delta


def _progress(world_state: dict, events: list[dict] | None) -> list[dict]:
    """사건 진행도. **정수 척도로 자른다** — story_manager의 `stage`는 float이고
    world 계약(`progress[].value`)은 정수다. `Event.stage_range`가 0~6 정수 척도이므로
    그쪽에 맞춰 내림한다."""
    max_stage = {
        e.get("event_id", ""): e.get("max_stage", 6) for e in (events or []) if e.get("event_id")
    }
    result = []
    for event_id, record in sorted((world_state.get("events") or {}).items()):
        if not event_id:
            continue
        stage = record.get("stage", 0.0) if isinstance(record, dict) else 0.0
        value = int(stage)
        if value < 0:
            value = 0
        ceiling = max_stage.get(event_id, 6)
        if value > ceiling:
            value = ceiling
        result.append({"eventId": event_id, "value": value})
    return result


def _clamp(value: object) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, number))
