"""story_manager 상태 → 장면 의도 변환.

계약: liv_ay_world `schemas/story-adapter/scene-payload.schema.json` (서사 블록),
`Authoring/SceneIntentLoader.cs` (의도 파일 형태).

**여기서 지키는 것은 어휘와 경계다.** 감정·관계 이름이 world와 어긋나면 그 값만
조용히 기본값으로 남고, 좌표나 퇴장을 여기서 지어내면 같은 사실의 두 번째 출처가 된다.
"""
from app.domains.world.services.scene_intent_service import build_scene_intent


def _states():
    return {
        "char_el": {
            "emotion": {"희": 0, "노": 60, "애": 95, "락": 0},
            "relationships": {
                "char_captain": {"호의": 0, "악의": 80, "신뢰": 0, "두려움": 40, "호칭": "그자"},
                "char_father": {"호의": 100, "악의": 0, "신뢰": 90, "두려움": 0},
            },
        },
        "char_captain": {
            "emotion": {"희": 10, "노": 30, "애": 0, "락": 5},
            "relationships": {},
        },
    }


def _world_state():
    return {
        "events": {"ev_name": {"stage": 2.7}, "ev_raid": {"stage": 0.0}},
        "active_event_ids": ["ev_name"],
        "finished_event_ids": ["ev_intro"],
    }


def test_어휘가_world와_일치한다():
    intent = build_scene_intent("s01", "이름을 말한다", _states(), _world_state())
    delta = next(d for d in intent["story"]["stateDeltas"] if d["characterId"] == "char_el")

    # 희/노/애/락 → joy/anger/sadness/pleasure. sorrow가 아니다 (story_manager._EMO_EN_KO).
    assert delta["emotions"] == {"joy": 0, "anger": 60, "sadness": 95, "pleasure": 0}

    # 관계는 상대별 레코드 4축. 축별 맵으로 쪼개지 않는다 — backend가 낼 수 없는
    # "호의만 있고 신뢰는 없는 상대"를 표현 가능하게 만들지 않기 위해서다.
    assert delta["relations"]["char_captain"] == {
        "affection": 0, "hostility": 80, "trust": 0, "fear": 40,
    }
    # 호칭은 world 계약에 없는 필드다 — 넘기면 additionalProperties=false에 걸린다.
    assert "호칭" not in delta["relations"]["char_captain"]


def test_진행도는_정수로_자른다():
    """story_manager의 stage는 float이고 world 계약의 progress[].value는 정수다."""
    intent = build_scene_intent("s01", "goal", _states(), _world_state())
    progress = {p["eventId"]: p["value"] for p in intent["story"]["progress"]}
    assert progress == {"ev_name": 2, "ev_raid": 0}


def test_진행도는_사건의_상한을_넘지_않는다():
    ws = {"events": {"ev_name": {"stage": 9.9}}}
    events = [{"event_id": "ev_name", "max_stage": 5}]
    intent = build_scene_intent("s01", "goal", _states(), ws, events=events)
    assert intent["story"]["progress"] == [{"eventId": "ev_name", "value": 5}]


def test_좌표와_자산은_만들지_않는다():
    """backend가 아는 장소는 자연어뿐이다. 좌표·템플릿을 지어내면 두 번째 출처가 된다."""
    intent = build_scene_intent("s01", "goal", _states(), _world_state())
    assert "regionId" not in intent
    for member in intent["cast"]:
        assert set(member) == {"characterId"}


def test_퇴장은_비운다():
    """world에서 퇴장은 그 세계에서 사라지는 것이고 관계·감정을 함께 잊는다(G-6).

    backend에는 사망·영구 이탈 개념이 없다. 장면에 없다는 것을 퇴장으로 옮기면 잠깐
    자리를 비운 인물의 상태가 조용히 지워진다.
    """
    on_scene = [{"character_id": "char_el"}]
    intent = build_scene_intent(
        "s01", "goal", _states(), _world_state(), characters_on_scene=on_scene)

    assert [m["characterId"] for m in intent["cast"]] == ["char_el"]
    assert "exits" not in intent["story"]
    # 빠진 인물의 상태도 보내지 않는다 — 장면에 없는 인물을 세계에 세울 이유가 없다
    assert [d["characterId"] for d in intent["story"]["stateDeltas"]] == ["char_el"]


def test_char_links는_temp_접두어만_통과한다():
    """world 계약의 tempCharacterId는 ^temp_ 패턴이다."""
    intent = build_scene_intent(
        "s01", "goal", _states(), _world_state(),
        char_links=[("temp_guard_male_adult_npc", "char_captain"), ("char_x", "char_y")])
    assert intent["story"]["charLinks"] == [
        {"tempCharacterId": "temp_guard_male_adult_npc", "realCharacterId": "char_captain"},
    ]


def test_빈_블록은_넣지_않는다():
    """world의 생성기는 story 블록의 모르는 키를 거절한다 — 빈 배열을 보낼 이유가 없다."""
    intent = build_scene_intent("s01", "goal", {}, {})
    assert intent["story"] == {}
    assert intent["cast"] == []


def test_계약에_없는_필드를_흘리지_않는다():
    """story 블록은 world의 StoryOwnedFields 허용 목록을 넘지 않아야 한다.

    `SceneGenerator`가 모르는 키를 거절하므로, 여기서 새면 장면 생성이 통째로 실패한다.
    """
    allowed = {"charLinks", "stateDeltas", "progress", "flags", "exits"}
    intent = build_scene_intent(
        "s01", "goal", _states(), _world_state(),
        char_links=[("temp_a", "char_el")])
    assert set(intent["story"]) <= allowed
    assert set(intent) == {"sceneId", "goal", "cast", "story"}


def test_범위_밖_값은_클램핑한다():
    """신뢰 경계를 넘어가는 값이다. world의 Command 검증도 다시 보지만 여기서 먼저 막는다."""
    states = {"c": {"emotion": {"희": 150, "노": -20}, "relationships": {"o": {"호의": 999}}}}
    intent = build_scene_intent("s01", "goal", states, {})
    delta = intent["story"]["stateDeltas"][0]
    assert delta["emotions"] == {"joy": 100, "anger": 0}
    assert delta["relations"]["o"] == {"affection": 100}
