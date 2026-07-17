"""Studio 프로젝트 CRUD — Firestore `studio_projects` (Source Content 스키마 명세 v1.0 §1.1).

쓰기는 전부 이 서비스(studio-api) 경유 — 클라이언트 직접 쓰기는 firestore.rules로 차단.
"""
import logging
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError
from app.models.studio import StudioProjectCreateRequest, StudioProjectUpdateRequest

logger = logging.getLogger(__name__)

MAX_PROJECTS_PER_USER = 20  # 스키마 명세 v1.0 §3-3 (운영 조정 가능)
_DELETE_BATCH_SIZE = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_project_id() -> str:
    return f"prj_{uuid.uuid4().hex[:12]}"


class StudioProjectService:
    def __init__(self, db: Client):
        self.db = db

    def _ref(self, project_id: str):
        return self.db.collection("studio_projects").document(project_id)

    def _get_owned(self, uid: str, project_id: str) -> dict:
        doc = self._ref(project_id).get()
        if not doc.exists:
            raise AppError("STUDIO_PROJECT_NOT_FOUND")
        data = doc.to_dict() or {}
        if data.get("owner_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        return data

    def list_projects(self, uid: str) -> list[dict]:
        docs = (
            self.db.collection("studio_projects")
            .where(filter=FieldFilter("owner_uid", "==", uid))
            .stream()
        )
        projects = [d.to_dict() for d in docs]
        projects.sort(key=lambda p: p.get("updated_at") or p.get("created_at") or _now(), reverse=True)
        return projects

    def create_project(self, uid: str, req: StudioProjectCreateRequest) -> dict:
        if not (req.title_i18n.get(req.primary_locale) or "").strip():
            raise AppError("STUDIO_TITLE_REQUIRED", locale=req.primary_locale)
        existing = list(
            self.db.collection("studio_projects")
            .where(filter=FieldFilter("owner_uid", "==", uid))
            .stream()
        )
        if len(existing) >= MAX_PROJECTS_PER_USER:
            raise AppError("STUDIO_PROJECT_LIMIT", max_projects=MAX_PROJECTS_PER_USER)

        now = _now()
        project_id = _new_project_id()
        data = {
            "project_id": project_id,
            "owner_uid": uid,
            "title_i18n": req.title_i18n,
            "description_i18n": req.description_i18n,
            "primary_locale": req.primary_locale,
            "status": "active",
            "node_count": {},
            "published_contents": [],
            "created_at": now,
            "updated_at": now,
        }
        self._ref(project_id).set(data)
        logger.info(f"Studio project created: {project_id} by {uid}")
        return data

    def get_project(self, uid: str, project_id: str) -> dict:
        return self._get_owned(uid, project_id)

    def update_project(self, uid: str, project_id: str, req: StudioProjectUpdateRequest) -> dict:
        data = self._get_owned(uid, project_id)
        updates: dict = {}
        if req.title_i18n is not None:
            updates["title_i18n"] = req.title_i18n
        if req.description_i18n is not None:
            updates["description_i18n"] = req.description_i18n
        if req.primary_locale is not None:
            updates["primary_locale"] = req.primary_locale
        primary = updates.get("primary_locale", data.get("primary_locale", "ko"))
        title = updates.get("title_i18n", data.get("title_i18n") or {})
        if not (title.get(primary) or "").strip():
            raise AppError("STUDIO_TITLE_REQUIRED", locale=primary)
        if not updates:
            return data
        updates["updated_at"] = _now()
        self._ref(project_id).update(updates)
        return {**data, **updates}

    def delete_project(self, uid: str, project_id: str) -> None:
        """즉시 영구 삭제 (A-2 즉시 삭제 — Studio 결과물 한정). 노드 하위 컬렉션 포함."""
        self._get_owned(uid, project_id)
        nodes_ref = self._ref(project_id).collection("nodes")
        while True:
            batch_docs = list(nodes_ref.limit(_DELETE_BATCH_SIZE).stream())
            if not batch_docs:
                break
            batch = self.db.batch()
            for d in batch_docs:
                batch.delete(d.reference)
            batch.commit()
        self._ref(project_id).delete()
        logger.info(f"Studio project deleted: {project_id} by {uid}")
