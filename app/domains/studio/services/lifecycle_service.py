"""만료 데이터 수명주기 (A-2) — 아카이브/복원 + 버전 복원 (FR-1.6, 버전관리 §4).

아카이브 = 스냅샷 직렬화(공용 모듈) → GCS studio_archive/ 이관 → 노드 삭제 →
프로젝트 archived 마커. 영구 삭제는 GCS lifecycle 규칙(+1년)이 수행한다.
만료 코호트 스캔 트리거는 Cloud Scheduler → admin 라우트 (ops 구성).
"""
import json
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.config import get_settings
from app.core.errors import AppError
from app.domains.studio.services.node_service import StudioNodeService
from app.domains.studio.services.serializer import serialize_project, snapshot_bytes
from app.domains.studio.services.version_service import StudioVersionService

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc)


class StudioLifecycleService:
    def __init__(self, db: Client):
        self.db = db
        self.nodes = StudioNodeService(db)
        self.versions = StudioVersionService(db)

    def _gcs(self):
        from google.cloud import storage
        bucket_name = get_settings().gcs_bucket_name
        return bucket_name, storage.Client().bucket(bucket_name)

    def archive_project(self, uid: str, project_id: str) -> dict:
        """만료 +1개월 이관 (A-2 ②). 재구독 시 restore_archived로 복원."""
        project = self.nodes._get_owned_project(uid, project_id)
        if project.get("status") == "archived":
            return project
        nodes = [d.to_dict() for d in self.nodes._nodes_ref(project_id).stream()]
        data = snapshot_bytes(serialize_project(project, nodes))
        bucket_name, bucket = self._gcs()
        path = f"studio_archive/{uid}/{project_id}.json"
        bucket.blob(path).upload_from_string(data, content_type="application/json")

        batch = self.db.batch()
        for n in nodes:
            batch.delete(self.nodes._nodes_ref(project_id).document(n["node_id"]))
        batch.commit()
        marker = {"status": "archived", "archived_at": _now(), "node_count": {},
                  "archive_url": f"https://storage.googleapis.com/{bucket_name}/{path}",
                  "updated_at": _now()}
        self.db.collection("studio_projects").document(project_id).update(marker)
        logger.info(f"Studio project archived: {project_id}")
        return {**project, **marker}

    def restore_archived(self, uid: str, project_id: str) -> dict:
        project = self.nodes._get_owned_project(uid, project_id)
        if project.get("status") != "archived":
            raise AppError("STUDIO_PROJECT_NOT_ARCHIVED")
        _, bucket = self._gcs()
        blob = bucket.blob(f"studio_archive/{uid}/{project_id}.json")
        snapshot = json.loads(blob.download_as_bytes())
        self._write_nodes(project_id, snapshot.get("nodes") or [])
        updates = {"status": "active", "archived_at": None,
                   "node_count": self._counts(snapshot.get("nodes") or []), "updated_at": _now()}
        self.db.collection("studio_projects").document(project_id).update(updates)
        logger.info(f"Studio project restored from archive: {project_id}")
        return {**project, **updates}

    def restore_version(self, uid: str, project_id: str, version_no: int) -> dict:
        """버전 복원 (버전관리 §4) — 현재 상태를 restore-backup으로 자동 보존 후 덮어쓰기."""
        project = self.nodes._get_owned_project(uid, project_id)
        meta_doc = self.versions._versions_ref(project_id).document(f"v{version_no}").get()
        if not meta_doc.exists:
            raise AppError("STUDIO_VERSION_NOT_FOUND")
        current_nodes = [d.to_dict() for d in self.nodes._nodes_ref(project_id).stream()]
        self.versions.create_version(uid, project_id, "restore-backup", project, current_nodes)

        _, bucket = self._gcs()
        blob = bucket.blob(f"studio_versions/{uid}/{project_id}/v{version_no}.json")
        snapshot = json.loads(blob.download_as_bytes())
        target_nodes = snapshot.get("nodes") or []

        batch = self.db.batch()
        for n in current_nodes:
            batch.delete(self.nodes._nodes_ref(project_id).document(n["node_id"]))
        batch.commit()
        self._write_nodes(project_id, target_nodes)
        self.db.collection("studio_projects").document(project_id).update(
            {"node_count": self._counts(target_nodes), "updated_at": _now()})
        logger.info(f"Studio project {project_id} restored to v{version_no}")
        return {"restored_version_no": version_no, "node_count": self._counts(target_nodes)}

    def _write_nodes(self, project_id: str, nodes: list[dict]) -> None:
        batch = self.db.batch()
        for n in nodes:
            batch.set(self.nodes._nodes_ref(project_id).document(n["node_id"]), n)
        batch.commit()

    @staticmethod
    def _counts(nodes: list[dict]) -> dict:
        counts: dict[str, int] = {}
        for n in nodes:
            counts[n.get("type", "?")] = counts.get(n.get("type", "?"), 0) + 1
        return counts
