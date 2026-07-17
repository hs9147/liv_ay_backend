"""추출 결과 → 노드 매핑 순수 함수 테스트."""
from app.domains.studio.services.extract_service import map_extraction_to_nodes

RESULT = {
    "characters": [
        {"name": "아린", "is_protagonist": True,
         "static": {"name": "아린", "name_i18n": {"ko": "아린"}}, "behavioral": {"goals": "생존"}},
    ],
    "scenes": [
        {"scene_id": "s1", "text": "첫 씬 본문", "summary": "요약1", "event_stage_labels": [1]},
        {"scene_id": "s2", "text": "둘째 씬", "summary": "요약2", "event_stage_labels": []},
    ],
    "events": [
        {"event_id": "e1", "name": "각성", "summary": "아린이 각성한다", "priority": 1,
         "scene_ids": ["s1", "s2", "ghost"], "scene_stages": {"s1": [1, 2]}, "stage_range": [0, 4]},
    ],
    "initial_relations": [{"char_a": "아린", "char_b": "베오", "affection": 50,
                           "hostility": 0, "trust": 30, "fear": 0}],
    "title_i18n": {"ko": "제목", "en": ""},
}


def test_mapping_builds_nodes_and_remaps_scene_refs():
    mapped = map_extraction_to_nodes(RESULT, "nd_story", "ko")

    assert len(mapped["characters"]) == 1
    ch = mapped["characters"][0]
    assert ch["type"] == "character" and ch["parent_id"] is None
    assert ch["data"]["static"]["name"] == "아린" and ch["data"]["is_protagonist"]

    assert [s["parent_id"] for s in mapped["scenes"]] == ["nd_story", "nd_story"]
    assert mapped["scenes"][0]["data"]["text_i18n"] == {"ko": "첫 씬 본문"}

    ev = mapped["events"][0]
    scene_ids = [s["node_id"] for s in mapped["scenes"]]
    # 추출 scene_id가 신규 노드 ID로 재결선되고, 없는 참조(ghost)는 버려진다
    assert ev["data"]["scene_refs"] == scene_ids
    assert list(ev["data"]["scene_stages"].keys()) == [scene_ids[0]]
    assert ev["data"]["name_i18n"] == {"ko": "각성"}

    updates = mapped["story_updates"]
    assert updates["character_refs"] == [ch["node_id"]]
    assert updates["initial_relations"][0]["char_a"] == "아린"
    # 빈 문자열 locale 값은 채우지 않는다
    assert updates["title_i18n"] == {"ko": "제목"}


def test_mapping_empty_result_only_updates_story_refs():
    mapped = map_extraction_to_nodes({}, "nd_story", "ko")
    assert mapped["characters"] == [] and mapped["scenes"] == [] and mapped["events"] == []
    assert mapped["story_updates"]["character_refs"] == []
