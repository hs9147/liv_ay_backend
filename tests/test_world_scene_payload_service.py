"""장면 의도 + 지역 목록 → ScenePayload.

계약: liv_ay_world `schemas/story-adapter/scene-payload.schema.json`.

**여기서 지키는 것은 경계다.** 좌표나 자산을 backend가 지어내면 같은 사실의 두 번째
출처가 되고, 목록 밖 지역을 조용히 보정하면 모델이 계속 틀려도 아무도 모른다.
"""
import json

import pytest

from app.core.errors import AppError
from app.domains.world.services.scene_payload_service import (
    build_region_prompt,
    build_scene_payload,
    parse_region_choice,
)

_REGIONS = [
    {"regionId": "audience_hall", "description": "왕궁의 알현실. 옥좌가 안쪽 끝에 있다."},
    {"regionId": "cottage", "description": "변두리의 오두막. 흙바닥과 낮은 천장."},
    {"regionId": "heaven"},  # 서술 없는 지역도 목록에 있을 수 있다
]


def _intent():
    return {
        "sceneId": "s02",
        "goal": "알현실에서 왕을 만난다",
        "cast": [{"characterId": "char_el"}, {"characterId": "char_roy"}],
        "story": {
            "stateDeltas": [{"characterId": "char_el", "emotions": {"sadness": 90}}],
            "flags": [{"flagId": "met_king", "value": True}],
        },
    }


def test_프롬프트에_지역_서술이_실린다():
    """서술이 없으면 모델은 id의 철자로 짐작할 수밖에 없다 — 한국어 지명이 오면 깨진다."""
    system, user = build_region_prompt("알현실에서 왕을 만난다", _REGIONS)
    assert "왕궁의 알현실" in user
    assert "audience_hall" in user
    assert "알현실에서 왕을 만난다" in user
    # 서술 없는 지역도 빠지지 않는다 — 후보에서 사라지면 고를 수가 없다
    assert "heaven" in user
    assert "하나만" in system


def test_목록_밖_지역은_거절한다():
    """보정하지 않는다. 아무 지역이나 골라 넣으면 모델이 계속 없는 방을 불러도 모른다."""
    with pytest.raises(AppError) as e:
        parse_region_choice(json.dumps({"regionId": "throne_room"}), _REGIONS)
    assert e.value.code == "WORLD_REGION_CHOICE_INVALID"
    assert "throne_room" in e.value.params["reason"]
    # 무엇이 후보였는지 함께 남긴다 — 없으면 왜 틀렸는지 알 수 없다
    assert "audience_hall" in e.value.params["known"]


def test_JSON이_아니면_거절한다():
    with pytest.raises(AppError) as e:
        parse_region_choice("알현실이 좋겠습니다", _REGIONS)
    assert e.value.code == "WORLD_REGION_CHOICE_INVALID"


def test_목록_안이면_통과한다():
    assert parse_region_choice(json.dumps({"regionId": "cottage"}), _REGIONS) == "cottage"


def test_좌표와_자산을_지어내지_않는다():
    """좌표 없는 cast는 world가 등장 지점에서 자리를 받는다. templateId는 world 자산이다."""
    payload = build_scene_payload(_intent(), "audience_hall")
    for member in payload["cast"]:
        assert "spawn" not in member
        assert member["templateId"] == ""
    assert set(payload["cast"][0]) == {"characterId", "templateId"}


def test_story_블록이_평탄해진다():
    """world 계약에서 stateDeltas·flags는 ScenePayload의 최상위 필드다."""
    payload = build_scene_payload(_intent(), "audience_hall")
    assert payload["sceneId"] == "s02"
    assert payload["regionId"] == "audience_hall"
    assert payload["flags"] == [{"flagId": "met_king", "value": True}]
    assert payload["stateDeltas"][0]["characterId"] == "char_el"
    assert "story" not in payload


def test_계약에_없는_필드는_거절한다():
    """world가 모르는 키를 받지 않는다 — 새면 장면이 통째로 거절된다."""
    intent = _intent()
    intent["story"]["mood"] = "tense"
    with pytest.raises(AppError) as e:
        build_scene_payload(intent, "audience_hall")
    assert e.value.code == "WORLD_SCENE_PAYLOAD_INVALID"
    assert "mood" in e.value.params["reason"]


def test_cast가_비어도_모양은_지킨다():
    payload = build_scene_payload(
        {"sceneId": "s", "goal": "g", "cast": [], "story": {}}, "cottage")
    assert payload == {"sceneId": "s", "regionId": "cottage", "cast": []}
