"""경계 스냅샷 버전 — 버전관리 확정안 v1.0 §2~§3.

버전은 경계 이벤트(import/publish/export/release/restore-backup)의 부수 효과로만 생성된다.
저장: Firestore versions 서브컬렉션(메타) + GCS studio_versions/{uid}/{pid}/v{n}.json.
"""
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.config import get_settings
from app.domains.studio.services.serializer import serialize_project, snapshot_bytes

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class StudioVersionService:
    def __init__(self, db: Client):
        self.db = db

    def _versions_ref(self, project_id: str):
        return self.db.collection("studio_projects").document(project_id).collection("versions")

    def latest_version(self, project_id: str) -> dict | None:
        metas = [d.to_dict() or {} for d in self._versions_ref(project_id).stream()]
        return max(metas, key=lambda m: m.get("version_no", 0)) if metas else None

    def _next_version_no(self, project_id: str) -> int:
        nos = [(d.to_dict() or {}).get("version_no", 0) for d in self._versions_ref(project_id).stream()]
        return (max(nos) + 1) if nos else 1

    def _upload(self, path: str, data: bytes) -> str:
        from google.cloud import storage
        bucket_name = get_settings().gcs_bucket_name
        bucket = storage.Client().bucket(bucket_name)
        blob = bucket.blob(path)
        blob.upload_from_string(data, content_type="application/json")
        return f"https://storage.googleapis.com/{bucket_name}/{path}"

    def create_version(self, uid: str, project_id: str, kind: str,
                       project: dict, nodes: list[dict], meta: dict | None = None) -> dict:
        snapshot = serialize_project(project, nodes)
        data = snapshot_bytes(snapshot)
        version_no = self._next_version_no(project_id)
        path = f"studio_versions/{uid}/{project_id}/v{version_no}.json"
        gcs_url = self._upload(path, data)
        doc = {
            "version_no": version_no,
            "kind": kind,  # import | publish | export | release | restore-backup
            "created_at": _now(),
            "source_updated_at": project.get("updated_at"),
            "gcs_url": gcs_url,
            "bytes": len(data),
            **(meta or {}),
        }
        self._versions_ref(project_id).document(f"v{version_no}").set(doc)
        logger.info(f"Studio version v{version_no} ({kind}) for {project_id}")
        return doc
