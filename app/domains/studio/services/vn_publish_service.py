"""VN 퍼블리시 — Source Content → contents_* (매핑 명세 v1.0의 코드화, M5).

파이프라인: 검증 → publish 버전 스냅샷(②′) → 문서 생성(기존 create_content 재사용)
→ 에셋 복제·URL 치환(A-2 수명 분리) → 마커·studio_meta(A-4) → 발행 이력.
신규 발행 실패 시 생성 문서 롤백. 발행 문서에 studio_assets/ URL 0건을 검증한다.
"""
import json
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.config import get_settings
from app.core.errors import AppError
from app.domains.studio.services.node_service import StudioNodeService
from app.domains.studio.services.version_service import StudioVersionService

logger = logging.getLogger(__name__)

_STATIC_FIELDS = {
    "name", "name_i18n", "intro", "titles", "gender", "age", "race", "personality", "job",
    "secret", "hidden", "forbidden", "appearance", "face", "body_type", "skin_tone",
    "atmosphere", "speech_style", "talent", "age_group", "voice_profile",
    "required_appearance", "is_playable",
}
_BEHAVIORAL_FIELDS = {"background", "goals", "plans", "tasks", "values", "restrictions",
                      "desires", "abilities", "trauma"}


def _p(node: dict, field: str, primary: str) -> str:
    return ((node.get(field) or {}).get(primary) or "").strip()


def build_publish_request(project: dict, nodes: list[dict], story_node_id: str,
                          asset_url: dict[str, str]) -> dict:
    """story 노드 → ContentCreateRequest kwargs (순수 함수 — 단위 테스트 대상).

    asset_url: asset 노드 ID → 사용할 URL (발행 시 복제본 URL로 재호출해 치환).
    반환 kwargs["scenes"]는 SceneInfo dict 목록(offset/size는 context 합본 기준).
    """
    primary = project.get("primary_locale", "ko")
    by_id = {n["node_id"]: n for n in nodes}
    story = by_id.get(story_node_id)
    if not story or story.get("type") != "story":
        raise AppError("STUDIO_NODE_NOT_FOUND")

    title = _p(story, "title_i18n", primary)
    synopsis = _p(story, "synopsis_i18n", primary)
    if not title:
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="title_i18n")
    if len(synopsis) < 10:
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="synopsis_i18n")

    world = by_id.get(story.get("world_ref") or "")
    if not world or world.get("type") != "world":
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="world_ref")

    char_nodes = [by_id[c] for c in (story.get("character_refs") or []) if c in by_id]
    if not char_nodes:
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="character_refs")

    characters = []
    node_id_to_name = {}
    for c in char_nodes:
        raw_static = c.get("static") or {}
        static = {k: v for k, v in raw_static.items() if k in _STATIC_FIELDS}
        if not static.get("name"):
            raise AppError("STUDIO_PUBLISH_VALIDATION", field=f"character:{c['node_id']}:name")
        static.setdefault("gender", "unknown")
        for src, dst in (("base_image", "base_image_url"), ("closeup_image", "closeup_image_url")):
            if raw_static.get(src) and raw_static[src] in asset_url:
                static[dst] = asset_url[raw_static[src]]
        behavioral = {k: v for k, v in (c.get("behavioral") or {}).items() if k in _BEHAVIORAL_FIELDS}
        node_id_to_name[c["node_id"]] = static["name"]
        characters.append({
            "static": static, "behavioral": behavioral,
            "relationships": c.get("relationships") or {},
            "is_protagonist": bool(c.get("is_protagonist")),
        })

    # context 합본: world lore + scene 본문 (매핑 명세 §3.4). offset/size 계산.
    scene_nodes = sorted(
        [n for n in nodes if n.get("type") == "scene" and n.get("parent_id") == story_node_id],
        key=lambda n: n.get("order") or 0)
    parts = []
    lore = _p(world, "lore_text_i18n", primary)
    if lore:
        parts.append(lore)
    scenes = []
    offset = sum(len(p) + 2 for p in parts)
    for sc in scene_nodes:
        text = _p(sc, "text_i18n", primary)
        scenes.append({
            "scene_id": sc["node_id"],
            "text": text,
            "summary": _p(sc, "summary_i18n", primary),
            "characters": [],
            "canonical_characters": [node_id_to_name[c] for c in (sc.get("character_refs") or [])
                                     if c in node_id_to_name],
            "character_titles": {},
            "event_id": sc.get("event_ref") or "",
            "event_stage_labels": sc.get("event_stage_labels") or [],
            "offset": offset,
            "size": len(text),
        })
        parts.append(text)
        offset += len(text) + 2
    context = "\n\n".join(parts)
    if len(context) < 50:
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="context")

    events = []
    for ev in [n for n in nodes if n.get("type") == "event" and n.get("parent_id") == story_node_id]:
        events.append({
            "event_id": ev["node_id"],
            "name": _p(ev, "name_i18n", primary) or ev["node_id"],
            "description": _p(ev, "description_i18n", primary),
            "triggers": ev.get("triggers") or {},
            "priority": ev.get("priority", 1),
            "allow_repeat": bool(ev.get("allow_repeat")),
            "scene_ids": ev.get("scene_refs") or [],
            "scene_stages": ev.get("scene_stages") or {},
            "stage_range": ev.get("stage_range") or [],
            "first_occurrence_condition": ev.get("first_occurrence_condition"),
        })

    bg_image_id = world.get("background_image")
    background = {
        "era": _p(world, "era_i18n", primary) or "현대",
        "time_of_day": world.get("time_of_day") or "afternoon",
        "special": world.get("special") or "none",
        "description": _p(world, "description_i18n", primary) or synopsis,
    }

    return {
        "kwargs": {
            "title": title,
            "synopsis": synopsis,
            "context": context,
            "characters": characters,
            "background": background,
            "is_adult": bool(story.get("is_adult")),
            "initial_relations": story.get("initial_relations") or [],
            "events": events,
            "scenes": scenes,
            "audio_settings": story.get("audio_settings") or {},
        },
        "i18n": {
            "title_i18n": story.get("title_i18n") or {},
            "synopsis_i18n": story.get("synopsis_i18n") or {},
            "genre_i18n": story.get("genre_i18n") or {},
            "era_i18n": world.get("era_i18n") or {},
        },
        "background_image_id": bg_image_id,
        "referenced_asset_ids": sorted({
            aid for aid in (
                [bg_image_id] +
                [(c.get("static") or {}).get("base_image") for c in char_nodes] +
                [(c.get("static") or {}).get("closeup_image") for c in char_nodes]
            ) if aid
        }),
    }


class StudioVnPublishService:
    def __init__(self, db: Client):
        self.db = db
        self.nodes = StudioNodeService(db)
        self.versions = StudioVersionService(db)

    # ── GCS 복제 (A-2 수명 분리) ─────────────────────────────

    def _copy_asset(self, src_url: str, dest_path: str) -> str:
        from google.cloud import storage
        bucket_name = get_settings().gcs_bucket_name
        prefix = f"https://storage.googleapis.com/{bucket_name}/"
        if not src_url.startswith(prefix):
            raise AppError("STUDIO_PUBLISH_ASSET_COPY_FAILED", url=src_url)
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        src_blob = bucket.blob(src_url[len(prefix):])
        bucket.copy_blob(src_blob, bucket, dest_path)
        return f"{prefix}{dest_path}"

    async def publish(self, uid: str, project_id: str, story_node_id: str) -> dict:
        project = self.nodes._get_owned_project(uid, project_id)
        nodes = [d.to_dict() for d in self.nodes._nodes_ref(project_id).stream()]
        by_id = {n["node_id"]: n for n in nodes}

        # ①  사전 검증 + 매핑 (원본 에셋 URL 기준 1차 조립)
        asset_url = {n["node_id"]: n.get("gcs_url") or "" for n in nodes if n.get("type") == "asset"}
        built = build_publish_request(project, nodes, story_node_id, asset_url)

        # ②′ publish 버전 스냅샷 (버전관리 §2 — 소급 불가 항목)
        version = self.versions.create_version(
            uid, project_id, "publish", project, nodes, meta={"story_node_id": story_node_id})

        # 재발행 판정 (매핑 명세 §4 — 기존 create_content 갱신 경로 재사용)
        existing = next((e for e in project.get("published_contents") or []
                         if e.get("story_node_id") == story_node_id), None)
        publish_no = (existing.get("publish_no", 0) + 1) if existing else 1

        user = self.db.collection("users").document(uid).get().to_dict() or {}
        sub = user.get("subscription") or {}
        grade = user.get("creator_grade") or {}
        user_data = {
            "nickname": user.get("nickname", ""),
            "subscription_plan": sub.get("plan", "free"),
            "creator_grade": grade if isinstance(grade, dict) else {"grade": str(grade)},
        }

        from app.domains.content.services.content_service import ContentService
        from app.models.content import ContentCreateRequest
        content_svc = ContentService(self.db)
        req = ContentCreateRequest(
            content_id=existing.get("content_id") if existing else None, **built["kwargs"])
        content_id = content_svc.create_content(uid, req, user_data=user_data)
        is_new = existing is None

        pub_ref = self.db.collection("contents_public").document(content_id)
        priv_ref = self.db.collection("contents_private").document(content_id)
        try:
            # ② 에셋 복제 → URL 치환 재조립 (발행 문서에 studio_assets/ URL 0건 보장)
            copied: dict[str, str] = {}
            for aid in built["referenced_asset_ids"]:
                src = asset_url.get(aid)
                if not src:
                    continue
                ext = src.rsplit(".", 1)[-1] if "." in src.rsplit("/", 1)[-1] else "png"
                copied[aid] = self._copy_asset(src, f"contents/{uid}/{content_id}/assets/{aid}.{ext}")
            rebuilt = build_publish_request(project, nodes, story_node_id, copied)

            now = datetime.now(timezone.utc)
            priv_updates = {
                "characters": self.db.collection("contents_private").document(content_id).get()
                                  .to_dict().get("characters", []),
                "studio_meta": {
                    "source_project_id": project_id,
                    "source_story_id": story_node_id,
                    "publish_no": publish_no,
                    "source_version_no": version["version_no"],
                },
                "updated_at": now,
            }
            # create_content가 발급한 character_id를 보존하며 복제 URL만 치환
            for stored, mapped in zip(priv_updates["characters"], rebuilt["kwargs"]["characters"]):
                stored["static"]["base_image_url"] = mapped["static"].get("base_image_url")
                stored["static"]["closeup_image_url"] = mapped["static"].get("closeup_image_url")
            bg = rebuilt["kwargs"]["background"]
            bg["image_url"] = copied.get(built["background_image_id"] or "")
            priv_updates["background"] = bg

            pub_updates = {
                "managed_by_studio": True,  # A-4 단일 원본 — 앱 편집 경로 서버 차단의 근거
                **{k: v for k, v in built["i18n"].items() if v},
                "updated_at": now,
            }
            batch = self.db.batch()
            batch.update(pub_ref, pub_updates)
            batch.update(priv_ref, priv_updates)
            batch.commit()

            # 발행 직후 자동 검사 (매핑 명세 §6): 최종 문서에 studio_assets/ 문자열 0건
            for ref in (pub_ref, priv_ref):
                doc_json = json.dumps(ref.get().to_dict(), default=str, ensure_ascii=False)
                if "studio_assets/" in doc_json:
                    raise AppError("STUDIO_PUBLISH_LEAKED_ASSET_URL")
        except Exception:
            if is_new:  # 신규 발행 실패 시 부분 발행 금지 — 생성 문서 롤백
                pub_ref.delete()
                priv_ref.delete()
            raise

        # ⑤ 발행 이력 (project.published_contents)
        entry = {"story_node_id": story_node_id, "content_id": content_id,
                 "publish_no": publish_no, "published_at": datetime.now(timezone.utc)}
        history = [e for e in project.get("published_contents") or []
                   if e.get("story_node_id") != story_node_id] + [entry]
        self.db.collection("studio_projects").document(project_id).update(
            {"published_contents": history, "updated_at": datetime.now(timezone.utc)})

        logger.info(f"VN published: {content_id} (publish_no={publish_no}) from {project_id} by {uid}")
        return {"content_id": content_id, "publish_no": publish_no,
                "source_version_no": version["version_no"], "status": "saved"}
