"""설정문 → Source Content 구조 생성 — 기존 content_structure_extract 중계 (FR-1.1).

기존 서비스가 반환하는 정규화 결과(scenes/events/characters/initial_relations/*_i18n)를
Studio 노드 트리로 변환해 일괄 생성한다. AI 호출은 기존 서비스 소유 — 여기는 매핑만.
"""
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.domains.studio.services.node_service import StudioNodeService, _new_node_id

logger = logging.getLogger(__name__)


def map_extraction_to_nodes(result: dict, story_node_id: str, primary_locale: str) -> dict:
    """추출 결과 → 노드 payload 목록 (순수 함수 — 단위 테스트 대상).

    반환: {"characters": [...], "scenes": [...], "events": [...], "story_updates": {...}}
    각 노드 payload는 node_id를 포함한다 (event.scene_refs가 scene 노드 ID를 참조해야 하므로
    ID를 여기서 선발급하고 저장은 호출자가 batch로 수행).
    """
    p = primary_locale

    characters = []
    for ch in result.get("characters") or []:
        characters.append({
            "node_id": _new_node_id(),
            "type": "character",
            "parent_id": None,
            "data": {
                "static": ch.get("static") or {},
                "behavioral": ch.get("behavioral") or {},
                "relationships": {},
                "is_protagonist": bool(ch.get("is_protagonist")),
            },
        })

    # 추출 scene_id → 신규 노드 ID 매핑 (event.scene_refs 재결선용)
    scene_id_map: dict[str, str] = {}
    scenes = []
    for sc in result.get("scenes") or []:
        node_id = _new_node_id()
        if sc.get("scene_id"):
            scene_id_map[sc["scene_id"]] = node_id
        scenes.append({
            "node_id": node_id,
            "type": "scene",
            "parent_id": story_node_id,
            "data": {
                "title_i18n": {},
                "text_i18n": {p: sc.get("text") or ""},
                "summary_i18n": {p: sc.get("summary") or ""},
                "character_refs": [],  # 이름→노드 ID 해석은 에디터에서 — 추출 이름은 아래 meta로 보존
                "event_ref": None,
                "event_stage_labels": sc.get("event_stage_labels") or [],
            },
        })

    events = []
    for ev in result.get("events") or []:
        events.append({
            "node_id": _new_node_id(),
            "type": "event",
            "parent_id": story_node_id,
            "data": {
                "name_i18n": {p: ev.get("name") or ""},
                "description_i18n": {p: ev.get("summary") or ""},
                "triggers": {},
                "priority": ev.get("priority", 1),
                "allow_repeat": False,
                "scene_refs": [scene_id_map[sid] for sid in (ev.get("scene_ids") or []) if sid in scene_id_map],
                "scene_stages": {scene_id_map[k]: v for k, v in (ev.get("scene_stages") or {}).items() if k in scene_id_map},
                "stage_range": ev.get("stage_range") or [],
                "first_occurrence_condition": ev.get("first_occurrence_condition") or None,
            },
        })

    story_updates: dict = {
        "initial_relations": result.get("initial_relations") or [],
        "character_refs": [c["node_id"] for c in characters],
    }
    for key in ("title_i18n", "synopsis_i18n", "genre_i18n"):
        value = {k: v for k, v in (result.get(key) or {}).items() if v}
        if value:
            story_updates[key] = value

    return {"characters": characters, "scenes": scenes, "events": events, "story_updates": story_updates}


class StudioExtractService:
    def __init__(self, db: Client):
        self.db = db
        self.nodes = StudioNodeService(db)

    async def extract_into_story(self, uid: str, project_id: str, story_node_id: str, *,
                                 context: str, source_language: str,
                                 max_characters: int, max_events: int) -> dict:
        project = self.nodes._get_owned_project(uid, project_id)
        story = self.nodes._get_node(project_id, story_node_id)
        if story.get("type") != "story":
            raise ValueError("STUDIO_NODE_PARENT_TYPE_MISMATCH")
        primary = project.get("primary_locale", "ko")

        # 무거운 AI 의존성은 지연 임포트 (기존 content 라우트와 동일 패턴)
        from app.shared.content_structure_extract_service import (
            ContentStructureExtractService,
        )
        result = await ContentStructureExtractService().extract(
            context=context,
            source_language=source_language,
            max_characters=max_characters,
            max_events=max_events,
        )

        mapped = map_extraction_to_nodes(result, story_node_id, primary)
        now = datetime.now(timezone.utc)
        batch = self.db.batch()
        created = 0
        counts: dict[str, int] = {}
        for payload in mapped["characters"] + mapped["scenes"] + mapped["events"]:
            node = {
                "node_id": payload["node_id"],
                "type": payload["type"],
                "parent_id": payload["parent_id"],
                "order": now.timestamp() + created,
                "created_at": now,
                "updated_at": now,
                **payload["data"],
            }
            batch.set(self.nodes._nodes_ref(project_id).document(payload["node_id"]), node)
            counts[payload["type"]] = counts.get(payload["type"], 0) + 1
            created += 1
        if mapped["story_updates"]:
            batch.update(self.nodes._nodes_ref(project_id).document(story_node_id),
                         {**mapped["story_updates"], "updated_at": now})
        batch.commit()
        self.nodes._touch_project(project_id, counts)

        logger.info(f"Studio extract: {created} nodes into {project_id}/{story_node_id} by {uid}")
        return {
            "story_node_id": story_node_id,
            "created": {k: v for k, v in counts.items()},
            "warnings": result.get("warnings") or [],
        }
