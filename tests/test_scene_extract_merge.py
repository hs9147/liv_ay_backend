"""씬 추출 동일 인물 병합 — 무엇을 병합하고, 무엇을 병합하지 않는가.

두 가지를 함께 고정한다.

1) **병합 여부**: 문맥 근거(같은 씬에서 AI가 실명/이름/별칭을 함께 등록)로 이어진
   것만 병합한다. 단순히 한 이름이 다른 이름의 부분 문자열이라는 이유로는 병합하지
   않는다 — 서로 다른 인물이 이름 일부만 겹쳐도 합쳐지는 오병합이 있어 그 규칙을
   제거했다(scene_event_extract_service의 해당 주석 참조).
2) **대표 이름**: 병합된 경우 대표는 길이가 아니라 유형 랭크(실명 > 이름 > 성씨 >
   고유명사 별칭)로 고른다. 호칭(title)은 대표 후보가 아니며, 호칭만 관측된 객체는
   추출 자체에서 제외된다.
"""
from unittest.mock import AsyncMock, patch

import pytest

from app.domains.content.services.scene_event_extract_service import SceneEventExtractService


def _scene(sid: str, char_obj: dict) -> dict:
    from app.domains.content.services.scene_event_extract_service import _get_char_ref
    ref = _get_char_ref(char_obj)
    return {
        "scene_id": sid,
        "text": "본문",
        "offset": 0,
        "size": 0,
        "summary": "요약",
        "char_objects": [char_obj],
        "characters": [ref] if ref else [],
        "character_titles": {},
        "character_static": {},
        "character_behavioral": {},
    }


def _event(scene_ids: list[str]) -> dict:
    return {
        "event_id": "evt_001", "name": "사건", "summary": "요약", "priority": 0,
        "scene_ids": scene_ids, "scene_stages": {}, "stage_range": [1, 5],
        "first_occurrence_condition": {"time": "", "character_changes": {}},
        "second_occurrence_condition": {"event_stages": [], "event_results": []},
        "required_characters": [], "forbidden_characters": [],
        "character_locations": [], "character_states": [], "character_relations": [],
        "world_state": {},
    }


async def _run_second_pass(scenes: list[dict]):
    svc = SceneEventExtractService()
    svc.is_adult = False
    with patch("app.domains.content.services.scene_event_extract_service._call_ai",
               new=AsyncMock(return_value="{}")):
        result = await svc._second_pass([_event([s["scene_id"] for s in scenes])], scenes)
    return result


@pytest.mark.asyncio
async def test_real_name_wins_over_longer_alias():
    """실명(성+이름)과 더 긴 고유명사 별칭이 별칭 인덱스로 연결된 경우 — 실명이 대표."""
    scenes = [
        _scene("scene_001", {"full_name": "김민준", "alias": ["먹보대장민준이"]}),
        _scene("scene_002", {"alias": ["먹보대장민준이"]}),
    ]
    _, characters, scene_canonical_map, *_ = await _run_second_pass(scenes)

    names = [c.name for c in characters]
    assert names == ["김민준"]
    merged = characters[0]
    assert "먹보대장민준이" in merged.titles
    assert scene_canonical_map.get("scene_002") == ["김민준"]


@pytest.mark.asyncio
async def test_alias_containing_a_name_is_not_merged_by_itself():
    """"민준"과 "민준바라기"는 별개 인물로 남는다 — 문자열 포함은 근거가 아니다.

    '민준바라기'는 민준을 좋아하는 다른 사람일 수 있다. 문맥 없이 합치면 두 인물의
    설정이 한 캐릭터로 뭉개진다.
    """
    scenes = [
        _scene("scene_001", {"given_name": "민준"}),
        _scene("scene_002", {"alias": ["민준바라기"]}),
    ]
    _, characters, _, *_ = await _run_second_pass(scenes)

    assert sorted(c.name for c in characters) == ["민준", "민준바라기"]


@pytest.mark.asyncio
async def test_a_name_inside_a_full_name_is_not_merged_by_itself():
    """"민준"과 "김민준"도 마찬가지 — 같은 사람이라는 근거가 문자열뿐이면 합치지 않는다."""
    scenes = [
        _scene("scene_001", {"given_name": "민준"}),
        _scene("scene_002", {"full_name": "김민준"}),
    ]
    _, characters, _, *_ = await _run_second_pass(scenes)

    assert sorted(c.name for c in characters) == ["김민준", "민준"]


@pytest.mark.asyncio
async def test_but_a_contextual_link_merges_and_the_fuller_name_wins():
    """같은 씬에서 실명과 이름이 함께 등록되면(문맥 근거) 병합하고, 대표는 실명이다.

    위 두 테스트와 짝을 이룬다 — 병합을 막은 것은 근거 없는 포함 관계이지, 병합 자체가
    아니다.
    """
    scenes = [
        _scene("scene_001", {"full_name": "김민준", "given_name": "민준"}),
        _scene("scene_002", {"given_name": "민준"}),
    ]
    _, characters, scene_canonical_map, *_ = await _run_second_pass(scenes)

    assert [c.name for c in characters] == ["김민준"]
    assert scene_canonical_map.get("scene_002") == ["김민준"]


@pytest.mark.asyncio
async def test_surname_outranks_a_proper_noun_alias_when_they_do_merge():
    """병합된 경우의 대표 선정: 성씨 > 고유명사 별칭 (길이와 무관)."""
    scenes = [
        _scene("scene_001", {"surname": "남궁", "alias": ["남궁팬클럽"]}),
        _scene("scene_002", {"alias": ["남궁팬클럽"]}),
    ]
    _, characters, _, *_ = await _run_second_pass(scenes)

    assert characters[0].name == "남궁"


@pytest.mark.asyncio
async def test_title_only_observation_is_dropped():
    """호칭만 관측된 객체는 캐릭터로 추출되지 않고 대표 이름도 될 수 없다."""
    scenes = [
        _scene("scene_001", {"title": ["야마다 선생님"]}),
        _scene("scene_002", {"full_name": "야마다 타로"}),
    ]
    _, characters, scene_canonical_map, *_ = await _run_second_pass(scenes)

    names = [c.name for c in characters]
    assert names == ["야마다 타로"]
    assert "scene_001" not in scene_canonical_map
