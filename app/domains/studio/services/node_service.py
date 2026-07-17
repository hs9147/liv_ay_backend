"""Source Content 노드 CRUD — `studio_projects/{pid}/nodes` (스키마 명세 v1.0 §1.2~§2).

- 노드 = 문서 단위 (AD3): 자동 저장·충돌·구독의 단위
- PATCH는 base_updated_at 조건부 쓰기 — 불일치 시 STUDIO_NODE_CONFLICT (AD5)
- 삭제는 참조 무결성 검사 후 즉시 삭제 (스키마 명세 §3-4)
"""
import logging
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.errors import AppError, AppPermissionError
from app.models.studio import STUDIO_LOCALES, StudioNodeCreateRequest, StudioNodeUpdateRequest

logger = logging.getLogger(__name__)

MAX_NODES_PER_PROJECT = 2000  # 스키마 명세 §3-3

# 계층 규칙 (§1.2): world/character/story/asset = 프로젝트 직속, scene/event = story 하위
_PARENT_TYPE = {"world": None, "character": None, "story": None, "asset": None,
                "scene": "story", "event": "story"}

# 타입별 허용 필드 (스키마 명세 §2 — 화이트리스트 외 필드는 거부)
_ALLOWED_FIELDS: dict[str, set[str]] = {
    "world": {"name_i18n", "era_i18n", "time_of_day", "special", "description_i18n",
              "background_image", "lore_text_i18n"},
    "character": {"static", "behavioral", "relationships", "is_protagonist"},
    "story": {"title_i18n", "synopsis_i18n", "genre_i18n", "is_adult", "world_ref",
              "character_refs", "initial_relations", "audio_settings", "publish_settings"},
    "scene": {"title_i18n", "text_i18n", "summary_i18n", "character_refs", "event_ref",
              "event_stage_labels"},
    "event": {"name_i18n", "description_i18n", "triggers", "priority", "allow_repeat",
              "scene_refs", "scene_stages", "stage_range", "first_occurrence_condition"},
    "asset": {"kind", "gcs_url", "mime", "width", "height", "bytes", "gen_meta"},
}

# 삭제 시 참조 무결성 검사 대상: (참조하는 타입, 필드 경로, 단수/복수)
_REF_FIELDS = [
    ("story", "world_ref", False),
    ("story", "character_refs", True),
    ("scene", "character_refs", True),
    ("scene", "event_ref", False),
    ("event", "scene_refs", True),
    ("world", "background_image", False),
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_node_id() -> str:
    return f"nd_{uuid.uuid4().hex[:12]}"


def _validate_data(node_type: str, data: dict) -> None:
    unknown = set(data) - _ALLOWED_FIELDS[node_type]
    if unknown:
        raise AppError("STUDIO_NODE_UNKNOWN_FIELDS", fields=sorted(unknown))
    _validate_i18n_keys(data)


def _validate_i18n_keys(value, path: str = "") -> None:
    """*_i18n 맵의 locale 키 검증 (ko/en/ja/zh — I3). 중첩 dict 재귀."""
    if not isinstance(value, dict):
        return
    for key, sub in value.items():
        sub_path = f"{path}.{key}" if path else str(key)
        if str(key).endswith("_i18n"):
            if not isinstance(sub, dict):
                raise AppError("STUDIO_INVALID_I18N_MAP", field=sub_path)
            invalid = set(sub) - set(STUDIO_LOCALES)
            if invalid:
                raise AppError("STUDIO_INVALID_LOCALE", field=sub_path, locales=sorted(invalid))
        else:
            _validate_i18n_keys(sub, sub_path)


def _character_asset_refs(node: dict) -> list[str]:
    static = (node.get("static") or {}) if node.get("type") == "character" else {}
    return [v for v in (static.get("base_image"), static.get("closeup_image")) if v]


class StudioNodeService:
    def __init__(self, db: Client):
        self.db = db

    def _project_ref(self, project_id: str):
        return self.db.collection("studio_projects").document(project_id)

    def _nodes_ref(self, project_id: str):
        return self._project_ref(project_id).collection("nodes")

    def _get_owned_project(self, uid: str, project_id: str) -> dict:
        doc = self._project_ref(project_id).get()
        if not doc.exists:
            raise AppError("STUDIO_PROJECT_NOT_FOUND")
        data = doc.to_dict() or {}
        if data.get("owner_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        return data

    def _get_node(self, project_id: str, node_id: str) -> dict:
        doc = self._nodes_ref(project_id).document(node_id).get()
        if not doc.exists:
            raise AppError("STUDIO_NODE_NOT_FOUND")
        return doc.to_dict() or {}

    def _touch_project(self, project_id: str, count_delta: dict | None = None) -> None:
        updates: dict = {"updated_at": _now()}
        if count_delta:
            from google.cloud import firestore
            for node_type, delta in count_delta.items():
                updates[f"node_count.{node_type}"] = firestore.Increment(delta)
        self._project_ref(project_id).update(updates)

    # ── CRUD ─────────────────────────────────────────────────

    def list_nodes(self, uid: str, project_id: str) -> list[dict]:
        self._get_owned_project(uid, project_id)
        nodes = [d.to_dict() for d in self._nodes_ref(project_id).stream()]
        nodes.sort(key=lambda n: (n.get("type") or "", n.get("order") or 0))
        return nodes

    def create_node(self, uid: str, project_id: str, req: StudioNodeCreateRequest) -> dict:
        project = self._get_owned_project(uid, project_id)
        total = sum((project.get("node_count") or {}).values())
        if total >= MAX_NODES_PER_PROJECT:
            raise AppError("STUDIO_NODE_LIMIT", max_nodes=MAX_NODES_PER_PROJECT)
        _validate_data(req.type, req.data)
        self._validate_parent(project_id, req.type, req.parent_id)

        now = _now()
        node_id = _new_node_id()
        order = req.order if req.order is not None else now.timestamp()
        node = {
            "node_id": node_id,
            "type": req.type,
            "parent_id": req.parent_id,
            "order": order,
            "created_at": now,
            "updated_at": now,
            **req.data,
        }
        self._nodes_ref(project_id).document(node_id).set(node)
        self._touch_project(project_id, {req.type: 1})
        return node

    def get_node(self, uid: str, project_id: str, node_id: str) -> dict:
        self._get_owned_project(uid, project_id)
        return self._get_node(project_id, node_id)

    def update_node(self, uid: str, project_id: str, node_id: str, req: StudioNodeUpdateRequest) -> dict:
        self._get_owned_project(uid, project_id)
        node = self._get_node(project_id, node_id)

        stored = node.get("updated_at")
        if stored is not None and stored.replace(microsecond=0) != req.base_updated_at.replace(microsecond=0):
            raise AppError("STUDIO_NODE_CONFLICT",
                           server_updated_at=stored.isoformat())

        updates: dict = {}
        if req.data is not None:
            _validate_data(node["type"], req.data)
            updates.update(req.data)
        if req.order is not None:
            updates["order"] = req.order
        if not updates:
            return node
        updates["updated_at"] = _now()
        self._nodes_ref(project_id).document(node_id).update(updates)
        self._touch_project(project_id)
        return {**node, **updates}

    def delete_node(self, uid: str, project_id: str, node_id: str) -> None:
        self._get_owned_project(uid, project_id)
        node = self._get_node(project_id, node_id)
        referrers = self._find_referrers(project_id, node_id)
        if referrers:
            raise AppError("STUDIO_NODE_REFERENCED", referrers=referrers[:20])
        self._nodes_ref(project_id).document(node_id).delete()
        self._touch_project(project_id, {node["type"]: -1})

    # ── 내부 ─────────────────────────────────────────────────

    def _validate_parent(self, project_id: str, node_type: str, parent_id: str | None) -> None:
        required = _PARENT_TYPE[node_type]
        if required is None:
            if parent_id is not None:
                raise AppError("STUDIO_NODE_PARENT_NOT_ALLOWED", type=node_type)
            return
        if not parent_id:
            raise AppError("STUDIO_NODE_PARENT_REQUIRED", type=node_type, parent_type=required)
        parent = self._get_node(project_id, parent_id)
        if parent.get("type") != required:
            raise AppError("STUDIO_NODE_PARENT_TYPE_MISMATCH", type=node_type, parent_type=required)

    def _find_referrers(self, project_id: str, node_id: str) -> list[dict]:
        """node_id를 참조하는 노드 목록 — 자식 노드(parent_id)와 참조 필드 전수 검사."""
        referrers = []
        for doc in self._nodes_ref(project_id).stream():
            n = doc.to_dict() or {}
            if n.get("node_id") == node_id:
                continue
            reason = None
            if n.get("parent_id") == node_id:
                reason = "parent"
            else:
                for ref_type, field, is_list in _REF_FIELDS:
                    if n.get("type") != ref_type:
                        continue
                    value = n.get(field)
                    if (node_id in value) if is_list and value else (value == node_id):
                        reason = field
                        break
                if reason is None and node_id in _character_asset_refs(n):
                    reason = "asset"
            if reason:
                referrers.append({"node_id": n.get("node_id"), "type": n.get("type"), "via": reason})
        return referrers
