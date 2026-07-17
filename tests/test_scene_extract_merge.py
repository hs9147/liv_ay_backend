"""씬 추출 동일 인물 병합의 대표 이름(canonical) 선정 테스트

대표 이름은 길이가 아니라 유형 랭크(실명 > 이름 > 성씨 > 고유명사 별칭)로 골라야
하며, 호칭(title)은 대표 이름 후보가 아니다 (호칭만 관측된 객체는 추출 제외).
길이 기준일 때 실명보다 긴 고유명사 별칭이 대표 이름으로 남는 버그가 있었다.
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
async def test_given_name_wins_over_longer_alias_substring():
    """이름이 더 긴 고유명사 별칭에 포함(포함관계 병합)돼도 이름이 대표."""
    scenes = [
        _scene("scene_001", {"given_name": "민준"}),
        _scene("scene_002", {"alias": ["민준바라기"]}),
    ]
    _, characters, _, *_ = await _run_second_pass(scenes)

    names = [c.name for c in characters]
    assert names == ["민준"]
    assert "민준바라기" in characters[0].titles


@pytest.mark.asyncio
async def test_full_name_still_wins_substring_merge():
    """기존 동작 유지: 이름 ⊂ 실명이면 더 완전한 실명이 대표."""
    scenes = [
        _scene("scene_001", {"given_name": "민준"}),
        _scene("scene_002", {"full_name": "김민준"}),
    ]
    _, characters, _, *_ = await _run_second_pass(scenes)

    names = [c.name for c in characters]
    assert names == ["김민준"]
    assert "민준" in characters[0].titles


@pytest.mark.asyncio
async def test_surname_wins_over_alias():
    """성씨 vs 고유명사 별칭(포함관계 병합) — 성씨가 대표 (실명>이름>성씨>고유명사)."""
    scenes = [
        _scene("scene_001", {"surname": "남궁"}),
        _scene("scene_002", {"alias": ["남궁팬클럽"]}),
    ]
    _, characters, _, *_ = await _run_second_pass(scenes)

    names = [c.name for c in characters]
    assert names == ["남궁"]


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
