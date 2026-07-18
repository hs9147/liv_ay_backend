"""VN 발행 — Work 노드 → contents_* (스키마 명세 v3.0, 기존 create_content 재사용).

파이프라인: 검증·매핑 → publish 버전(Work 노드) → create_content(기존 경로) → A-4 마커·
studio_meta → 발행 이력(Work 노드). 신규 발행 실패 시 생성 문서 롤백.
- 단일 언어(K5): 노드 필드 그대로(i18n 맵 없음).
- **initial_relations = 각 캐릭터의 최초(min-scene) 관계에서 도출**(v3.0 §2.2 — E9 동형).
- 에셋 GCS 복제·URL 치환은 후속(시드엔 asset 노드 없음).
"""
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.errors import AppError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService

logger = logging.getLogger(__name__)

_STATIC_FIELDS = {
    "name", "intro", "titles", "gender", "age", "race", "personality", "job",
    "secret", "hidden", "forbidden", "appearance", "face", "body_type", "skin_tone",
    "atmosphere", "speech_style", "talent", "age_group", "voice_profile",
    "required_appearance", "is_playable", "base_image_url", "closeup_image_url",
}
_BEHAVIORAL_FIELDS = {"background", "goals", "plans", "tasks", "values", "restrictions",
                      "desires", "abilities", "trauma"}


def build_publish_request(work: dict, by_id: dict, char_states: dict, scene_bodies: dict) -> dict:
    """Work 노드 → ContentCreateRequest kwargs (순수 함수 — 단위 테스트 대상).

    char_states: {char node_id → character_state(display).state}  (최초 상태, 관계 포함)
    scene_bodies: {scene node_id → {"text","summary"}}  (Supabase 원문)
    """
    if work.get("type") != "work":
        raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
    ref_ids = [r.get("node_id") for r in (work.get("refs") or [])]

    def _typed(t):
        return [by_id[i] for i in ref_ids if by_id.get(i, {}).get("type") == t]

    title = (work.get("title") or "").strip()
    synopsis = (work.get("synopsis") or "").strip()
    if not title:
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="title")

    char_nodes = _typed("character")
    if not char_nodes:
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="characters")

    characters, id_to_name = [], {}
    for c in char_nodes:
        static = {k: v for k, v in (c.get("static") or {}).items() if k in _STATIC_FIELDS}
        if not static.get("name"):
            raise AppError("STUDIO_PUBLISH_VALIDATION", field=f"character:{c['node_id']}:name")
        static.setdefault("gender", "unknown")
        behavioral = {k: v for k, v in (c.get("behavioral") or {}).items() if k in _BEHAVIORAL_FIELDS}
        id_to_name[c["node_id"]] = static["name"]
        characters.append({"static": static, "behavioral": behavioral,
                           "relationships": {}, "is_protagonist": bool(c.get("is_protagonist"))})

    # initial_relations = 최초(min-scene) 관계 델타 → 이름 기준 (v3.0 §2.2)
    initial_relations = []
    for c in char_nodes:
        rels = (char_states.get(c["node_id"]) or {}).get("relationships") or {}
        for target_id, v in rels.items():
            if target_id in id_to_name:
                initial_relations.append({
                    "char_a": id_to_name[c["node_id"]], "char_b": id_to_name[target_id],
                    "affection": v.get("affection", 0), "hostility": v.get("hostility", 0),
                    "trust": v.get("trust", 0), "fear": v.get("fear", 0)})

    # context 합본: world lore + scene 본문 (offset/size 계산)
    world = (_typed("world") or [None])[0]
    parts, scenes = [], []
    lore = ((world or {}).get("lore_text") or "").strip()
    if lore:
        parts.append(lore)
    offset = sum(len(p) + 2 for p in parts)
    for sc in sorted(_typed("scene"), key=lambda n: n.get("order") or 0):
        body = scene_bodies.get(sc["node_id"]) or {}
        text = body.get("text") or ""
        scenes.append({
            "scene_id": sc["node_id"], "text": text, "summary": body.get("summary") or "",
            "characters": [],
            "canonical_characters": [id_to_name[c] for c in (sc.get("character_refs") or [])
                                     if c in id_to_name],
            "character_titles": {}, "event_id": sc.get("event_ref") or "",
            "event_stage_labels": sc.get("event_stage_labels") or [],
            "offset": offset, "size": len(text),
        })
        parts.append(text)
        offset += len(text) + 2
    context = "\n\n".join(parts)
    if not context.strip():
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="context")

    events = [{
        "event_id": ev["node_id"], "name": (ev.get("name") or ev["node_id"]),
        "description": ev.get("description") or "", "triggers": ev.get("triggers") or {},
        "priority": ev.get("priority", 1), "allow_repeat": bool(ev.get("allow_repeat")),
        "scene_ids": ev.get("scene_refs") or [], "scene_stages": {},
        "stage_range": ev.get("stage_range") or [], "first_occurrence_condition": None,
    } for ev in _typed("event")]

    background = {
        "era": ((world or {}).get("era") or "현대"),
        "time_of_day": (world or {}).get("time_of_day") or "afternoon",
        "special": (world or {}).get("special") or "none",
        "description": ((world or {}).get("description") or synopsis),
    }

    return {
        "title": title, "synopsis": synopsis or title, "context": context,
        "characters": characters, "background": background,
        "is_adult": bool(work.get("is_adult")), "initial_relations": initial_relations,
        "events": events, "scenes": scenes, "audio_settings": {},
    }


class StudioNodePublishService:
    def __init__(self, db: Client, sb=None):
        self.db = db
        self.graph = StudioNodeGraphService(db, sb)

    def _gather(self, uid: str, work: dict):
        """Work가 참조하는 노드들 + 최초 상태(관계) + scene 본문 수집."""
        by_id, char_states, scene_bodies = {}, {}, {}
        for r in work.get("refs") or []:
            nid = r.get("node_id")
            node = self.graph.get_node(uid, nid)   # scene은 Supabase 본문 병합됨
            by_id[nid] = node
            if node.get("type") == "character":
                char_states[nid] = self.graph.character_state(uid, nid, "display")["state"]
            elif node.get("type") == "scene":
                scene_bodies[nid] = {"text": node.get("text", ""), "summary": node.get("summary", "")}
        return by_id, char_states, scene_bodies

    def publish(self, uid: str, work_node_id: str) -> dict:
        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        by_id, char_states, scene_bodies = self._gather(uid, work)
        kwargs = build_publish_request(work, by_id, char_states, scene_bodies)

        # 재발행 판정 (기존 create_content 갱신 경로 재사용)
        published = ((work.get("studio") or {}).get("published")) or []
        existing = published[-1] if published else None
        publish_no = (existing["publish_no"] + 1) if existing else 1

        # publish 버전 스냅샷 (노드 단위 버전)
        version = self.graph.create_version(uid, work_node_id, "publish")

        user = self.db.collection("users").document(uid).get().to_dict() or {}
        sub = user.get("subscription") or {}
        grade = user.get("creator_grade") or {}
        user_data = {
            "nickname": user.get("nickname", ""),
            "subscription_plan": sub.get("plan", "free"),
            "creator_grade": grade if isinstance(grade, dict) else {"grade": str(grade)},
        }

        from pydantic import ValidationError

        from app.domains.content.services.content_service import ContentService
        from app.models.content import ContentCreateRequest
        try:  # content 스키마 제약(synopsis≥10·context≥50 등) → 발행 검증 오류로 변환
            req = ContentCreateRequest(
                content_id=existing["content_id"] if existing else None, **kwargs)
        except ValidationError as e:
            raise AppError("STUDIO_PUBLISH_VALIDATION", detail=str(e))
        content_id = ContentService(self.db).create_content(uid, req, user_data=user_data)
        is_new = existing is None

        pub_ref = self.db.collection("contents_public").document(content_id)
        priv_ref = self.db.collection("contents_private").document(content_id)
        now = datetime.now(timezone.utc)
        try:
            pub_ref.update({"managed_by_studio": True, "updated_at": now})  # A-4 단일 원본
            priv_ref.update({"studio_meta": {
                "source_work_id": work_node_id, "publish_no": publish_no,
                "source_version_no": version["version_no"]}, "updated_at": now})
        except Exception:
            if is_new:
                pub_ref.delete()
                priv_ref.delete()
            raise

        entry = {"content_id": content_id, "publish_no": publish_no, "published_at": now,
                 "source_version_no": version["version_no"]}
        self.graph._ref(work_node_id).update({"studio": {"published": published + [entry]}})

        logger.info(f"VN published: {content_id} (no={publish_no}) from work {work_node_id} by {uid}")
        return {"content_id": content_id, "publish_no": publish_no,
                "source_version_no": version["version_no"], "status": "saved"}
