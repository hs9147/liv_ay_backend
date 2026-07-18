"""Source Content CRUD — `studio_sources` (확정 스키마 명세 v2.0 §1~§3).

v1.0 노드 트리(`studio_projects/nodes`)를 대체하는 B안(기존+확장 superset) 구현.
- 소스 = 자기완결 단일 문서 + 임베드 배열(glossary/characters/events/…). 단일 언어(K5).
- scene은 본문 크기(최대 100KB) 탓에 Firestore 1MiB 한도 회피용 서브컬렉션.
- 편집 = 소스 문서 조건부 쓰기(base_updated_at, 409). scene은 문서별 조건부 쓰기.
- E8 glossary(공용 용어집)·E9 인물 상수/변수(variables 델타)·derivation 포함.
"""
import logging
import math
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError
from app.core.supabase_client import get_supabase

logger = logging.getLogger(__name__)

MAX_SOURCES_PER_USER = 20          # v2.0 §5-3
MAX_ENTITIES_PER_SOURCE = 2000     # v2.0 §5-3 (임베드 + scene 합)

# 임베드 엔티티 허용 필드 (단일 언어 — *_i18n 없음, K5)
_WORLD_FIELDS = {"era", "time_of_day", "special", "description",
                 "background_image", "lore_text"}
_ENTITY_FIELDS: dict[str, set[str]] = {
    "glossary": {"term", "definition", "aliases"},
    "character": {"static", "behavioral", "variables", "is_protagonist"},
    "event": {"name", "description", "triggers", "priority", "allow_repeat",
              "scene_refs", "scene_stages", "stage_range", "first_occurrence_condition"},
    "asset": {"kind", "gcs_url", "mime", "width", "height", "bytes", "gen_meta"},
}
_SCENE_FIELDS = {"title", "text", "summary", "character_refs", "event_ref",
                 "event_stage_labels"}
_ID_PREFIX = {"glossary": "gl_", "character": "ch_", "event": "ev_", "asset": "as_"}
_ARRAY = {"glossary": "glossary", "character": "characters",
          "event": "events", "asset": "asset_library"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def _deep_merge(base: dict, overlay: dict) -> None:
    """overlay를 base에 in-place 병합 — 중첩 dict는 재귀, 그 외는 치환(E9 델타 적용)."""
    for key, val in overlay.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], val)
        else:
            base[key] = val


def _as_dt(v):
    """Supabase는 timestamptz를 ISO 문자열로 반환 — 조건부 쓰기 비교용으로 datetime화."""
    return datetime.fromisoformat(v) if isinstance(v, str) else v


class StudioSourceService:
    def __init__(self, db: Client, sb=None):
        self.db = db
        # Supabase 접근은 backend 전용 (v2.0 §1.1). 미주입 시 전역 클라이언트.
        self.sb = sb if sb is not None else get_supabase()

    def _ref(self, source_id: str):
        return self.db.collection("studio_sources").document(source_id)

    # ── Supabase 씬 접근 (studio_scenes — backend 전용) ────────
    def _scene_rows(self, source_id: str) -> list[dict]:
        resp = self.sb.table("studio_scenes").select("*").eq("source_id", source_id).execute()
        return resp.data or []

    def _scene_row(self, source_id: str, scene_id: str) -> dict | None:
        resp = (self.sb.table("studio_scenes").select("*")
                .eq("source_id", source_id).eq("scene_id", scene_id).execute())
        rows = resp.data or []
        return rows[0] if rows else None

    def _get_owned(self, uid: str, source_id: str) -> dict:
        doc = self._ref(source_id).get()
        if not doc.exists:
            raise AppError("STUDIO_SOURCE_NOT_FOUND")
        data = doc.to_dict() or {}
        if data.get("owner_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        return data

    @staticmethod
    def _assert_no_conflict(source: dict, base_updated_at: datetime) -> None:
        stored = source.get("updated_at")
        if stored is not None and stored.replace(microsecond=0) != base_updated_at.replace(microsecond=0):
            raise AppError("STUDIO_SOURCE_CONFLICT", server_updated_at=stored.isoformat())

    @staticmethod
    def _entity_count(source: dict) -> int:
        embedded = sum(len(source.get(arr) or []) for arr in set(_ARRAY.values()))
        return embedded + int(source.get("scene_count") or 0)

    # ── 소스 문서 ─────────────────────────────────────────────

    def list_sources(self, uid: str) -> list[dict]:
        docs = (self.db.collection("studio_sources")
                .where(filter=FieldFilter("owner_uid", "==", uid)).stream())
        sources = [d.to_dict() for d in docs]
        sources.sort(key=lambda s: s.get("updated_at") or s.get("created_at") or _now(), reverse=True)
        return sources

    def create_source(self, uid: str, req) -> dict:
        existing = list(self.db.collection("studio_sources")
                        .where(filter=FieldFilter("owner_uid", "==", uid)).stream())
        if len(existing) >= MAX_SOURCES_PER_USER:
            raise AppError("STUDIO_SOURCE_LIMIT", max_sources=MAX_SOURCES_PER_USER)

        now = _now()
        source_id = _new_id("src_")
        data = {
            "source_id": source_id,
            "owner_uid": uid,
            "primary_locale": req.primary_locale,
            "title": req.title,
            "synopsis": req.synopsis,
            "genre": req.genre,
            "era": req.era,
            "is_adult": req.is_adult,
            "world": {},
            "glossary": [],
            "characters": [],
            "events": [],
            "initial_relations": [],
            "asset_library": [],
            "audio_settings": {},
            "publish_settings": {},
            "source_ref": None,
            "studio": {"status": "active", "current_version_no": 0, "published": []},
            "scene_count": 0,
            "created_at": now,
            "updated_at": now,
        }
        self._ref(source_id).set(data)
        logger.info(f"Studio source created: {source_id} by {uid}")
        return data

    def get_source(self, uid: str, source_id: str) -> dict:
        return self._get_owned(uid, source_id)

    def update_source(self, uid: str, source_id: str, req) -> dict:
        source = self._get_owned(uid, source_id)
        self._assert_no_conflict(source, req.base_updated_at)

        updates: dict = {}
        for field in ("title", "synopsis", "genre", "era", "is_adult",
                      "audio_settings", "publish_settings", "source_ref"):
            val = getattr(req, field)
            if val is not None:
                updates[field] = val
        if req.world is not None:
            unknown = set(req.world) - _WORLD_FIELDS
            if unknown:
                raise AppError("STUDIO_UNKNOWN_FIELDS", entity="world", fields=sorted(unknown))
            updates["world"] = req.world
        if not updates:
            return source
        updates["updated_at"] = _now()
        self._ref(source_id).update(updates)
        return {**source, **updates}

    def delete_source(self, uid: str, source_id: str) -> None:
        """A-2 즉시 삭제 — Supabase 씬(studio_scenes)도 정리."""
        self._get_owned(uid, source_id)
        self.sb.table("studio_scenes").delete().eq("source_id", source_id).execute()
        self._ref(source_id).delete()
        logger.info(f"Studio source deleted: {source_id} by {uid}")

    # ── 임베드 엔티티 (glossary/character/event/asset) ─────────

    def add_entity(self, uid: str, source_id: str, req) -> dict:
        source = self._get_owned(uid, source_id)
        if self._entity_count(source) >= MAX_ENTITIES_PER_SOURCE:
            raise AppError("STUDIO_ENTITY_LIMIT", max_entities=MAX_ENTITIES_PER_SOURCE)
        self._validate_entity(req.kind, req.data)
        entity = {"id": _new_id(_ID_PREFIX[req.kind]), **req.data}
        array = _ARRAY[req.kind]
        items = list(source.get(array) or [])
        items.append(entity)
        self._ref(source_id).update({array: items, "updated_at": _now()})
        return entity

    def update_entity(self, uid: str, source_id: str, kind: str, entity_id: str, req) -> dict:
        source = self._get_owned(uid, source_id)
        self._assert_no_conflict(source, req.base_updated_at)
        self._validate_entity(kind, req.data)
        array = _ARRAY[kind]
        items = list(source.get(array) or [])
        idx = next((i for i, e in enumerate(items) if e.get("id") == entity_id), None)
        if idx is None:
            raise AppError("STUDIO_ENTITY_NOT_FOUND", kind=kind, id=entity_id)
        items[idx] = {**items[idx], **req.data, "id": entity_id}
        self._ref(source_id).update({array: items, "updated_at": _now()})
        return items[idx]

    def remove_entity(self, uid: str, source_id: str, kind: str, entity_id: str) -> None:
        source = self._get_owned(uid, source_id)
        array = _ARRAY[kind]
        items = list(source.get(array) or [])
        if not any(e.get("id") == entity_id for e in items):
            raise AppError("STUDIO_ENTITY_NOT_FOUND", kind=kind, id=entity_id)
        referrers = self._find_referrers(source_id, source, entity_id)
        if referrers:
            raise AppError("STUDIO_ENTITY_REFERENCED", referrers=referrers[:20])
        self._ref(source_id).update(
            {array: [e for e in items if e.get("id") != entity_id], "updated_at": _now()})

    # ── 씬 (Supabase studio_scenes — 본문 보유 · E2 1급) ──────

    def list_scenes(self, uid: str, source_id: str) -> list[dict]:
        self._get_owned(uid, source_id)
        scenes = self._scene_rows(source_id)
        scenes.sort(key=lambda s: s.get("order") or 0)
        return scenes

    def add_scene(self, uid: str, source_id: str, req) -> dict:
        source = self._get_owned(uid, source_id)
        if self._entity_count(source) >= MAX_ENTITIES_PER_SOURCE:
            raise AppError("STUDIO_ENTITY_LIMIT", max_entities=MAX_ENTITIES_PER_SOURCE)
        self._validate_scene(req.data)
        now = _now()
        scene_id = _new_id("sc_")
        order = req.order if req.order is not None else now.timestamp()
        row = {"source_id": source_id, "scene_id": scene_id, "order": order,
               "created_at": now.isoformat(), "updated_at": now.isoformat(), **req.data}
        self.sb.table("studio_scenes").insert(row).execute()
        self._ref(source_id).update({"scene_count": (source.get("scene_count") or 0) + 1,
                                     "updated_at": now})
        return row

    def update_scene(self, uid: str, source_id: str, scene_id: str, req) -> dict:
        self._get_owned(uid, source_id)
        scene = self._scene_row(source_id, scene_id)
        if scene is None:
            raise AppError("STUDIO_SCENE_NOT_FOUND", scene_id=scene_id)
        stored = scene.get("updated_at")
        if stored is not None and _as_dt(stored).replace(microsecond=0) != req.base_updated_at.replace(microsecond=0):
            raise AppError("STUDIO_SCENE_CONFLICT", server_updated_at=_as_dt(stored).isoformat())
        updates: dict = {}
        if req.data is not None:
            self._validate_scene(req.data)
            updates.update(req.data)
        if req.order is not None:
            updates["order"] = req.order
        if not updates:
            return scene
        updates["updated_at"] = _now().isoformat()
        (self.sb.table("studio_scenes").update(updates)
         .eq("source_id", source_id).eq("scene_id", scene_id).execute())
        return {**scene, **updates}

    def remove_scene(self, uid: str, source_id: str, scene_id: str) -> None:
        source = self._get_owned(uid, source_id)
        scene = self._scene_row(source_id, scene_id)
        if scene is None:
            raise AppError("STUDIO_SCENE_NOT_FOUND", scene_id=scene_id)
        referrers = self._find_referrers(source_id, source, scene_id)
        if referrers:
            raise AppError("STUDIO_ENTITY_REFERENCED", referrers=referrers[:20])
        (self.sb.table("studio_scenes").delete()
         .eq("source_id", source_id).eq("scene_id", scene_id).execute())
        self._ref(source_id).update({"scene_count": max(0, (source.get("scene_count") or 0) - 1),
                                     "updated_at": _now()})

    # ── E9 인물 상수/변수 파생 상태 ───────────────────────────

    def character_state(self, uid: str, source_id: str, char_id: str, mode: str = "display") -> dict:
        """원형(상수) + 변수 델타 누적. mode: display=최초 상태(min scene), final=최종 상태(max scene).

        임의 scene 시점 상태 = baseline + (그 이하 scene order 델타 누적) — v2.0 §2.4.2.
        속편(E6)은 final을 참조한다.
        """
        source = self._get_owned(uid, source_id)
        char = next((c for c in (source.get("characters") or []) if c.get("id") == char_id), None)
        if char is None:
            raise AppError("STUDIO_ENTITY_NOT_FOUND", kind="character", id=char_id)

        archetype: dict = {}
        _deep_merge(archetype, char.get("static") or {})
        _deep_merge(archetype, char.get("behavioral") or {})

        variables = char.get("variables") or []  # [{scene_id, delta}]
        scene_order = {r["scene_id"]: (r.get("order") or 0) for r in self._scene_rows(source_id)}
        ordered = sorted(
            variables,
            key=lambda v: (scene_order.get(v.get("scene_id"), math.inf), v.get("scene_id") or ""))

        state: dict = {}
        at_scene = None
        if ordered:
            applied = [ordered[0]] if mode == "display" else ordered
            for v in applied:
                _deep_merge(state, v.get("delta") or {})
            at_scene = (ordered[0] if mode == "display" else ordered[-1]).get("scene_id")
        return {"archetype": archetype, "state": state, "scene_id": at_scene}

    # ── 내부 ─────────────────────────────────────────────────

    def _validate_entity(self, kind: str, data: dict) -> None:
        unknown = set(data) - _ENTITY_FIELDS[kind]
        if unknown:
            raise AppError("STUDIO_UNKNOWN_FIELDS", entity=kind, fields=sorted(unknown))

    def _validate_scene(self, data: dict) -> None:
        unknown = set(data) - _SCENE_FIELDS
        if unknown:
            raise AppError("STUDIO_UNKNOWN_FIELDS", entity="scene", fields=sorted(unknown))

    def _find_referrers(self, source_id: str, source: dict, target_id: str) -> list[dict]:
        """target_id(엔티티/scene)를 참조하는 항목 — 소스 내부 참조 전수 검사."""
        referrers: list[dict] = []
        scenes = self._scene_rows(source_id)

        # scene → character/event 참조
        for sc in scenes:
            if target_id in (sc.get("character_refs") or []):
                referrers.append({"id": sc.get("scene_id"), "type": "scene", "via": "character_refs"})
            if sc.get("event_ref") == target_id:
                referrers.append({"id": sc.get("scene_id"), "type": "scene", "via": "event_ref"})
        # character → asset 참조 / variables → scene 참조
        for ch in source.get("characters") or []:
            static = ch.get("static") or {}
            if target_id in (static.get("base_image"), static.get("closeup_image")):
                referrers.append({"id": ch.get("id"), "type": "character", "via": "asset"})
            if any((v.get("scene_id") == target_id) for v in (ch.get("variables") or [])):
                referrers.append({"id": ch.get("id"), "type": "character", "via": "variables"})
        # event → scene 참조
        for ev in source.get("events") or []:
            if target_id in (ev.get("scene_refs") or []):
                referrers.append({"id": ev.get("id"), "type": "event", "via": "scene_refs"})
        # world → asset 참조 / initial_relations → character 참조
        if (source.get("world") or {}).get("background_image") == target_id:
            referrers.append({"id": "world", "type": "world", "via": "background_image"})
        for rel in source.get("initial_relations") or []:
            if target_id in (rel.get("char_a"), rel.get("char_b")):
                referrers.append({"id": None, "type": "initial_relations", "via": "relation"})
        return referrers
