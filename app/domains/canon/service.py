"""콘텐츠에 도서관을 짓는다 — 원문을 GCS에 두고, 짓고, Firestore에 작은 메타를 남긴다."""
from datetime import datetime, timezone
import logging

from app.domains.canon.build import CanonBuilder
from app.domains.canon.store import CanonStore, get_canon_store

logger = logging.getLogger(__name__)

VERSION = 1


def source_path(content_id: str) -> str:
    return f"canon/{content_id}/source.txt"


def upload_source(content_id: str, text: str) -> str:
    from google.cloud import storage
    from app.core.config import get_settings
    bucket = get_settings().gcs_bucket_name
    storage.Client().bucket(bucket).blob(source_path(content_id)).upload_from_string(
        text, content_type="text/plain; charset=utf-8")
    return f"gs://{bucket}/{source_path(content_id)}"


def _meta_ref(content_id: str):
    from app.core.firebase import get_db
    return get_db().collection("contents_private").document(content_id)


async def build_content(content_id: str, text: str, max_chapters: int | None = None,
                        store: CanonStore | None = None) -> dict:
    """원문으로 콘텐츠의 도서관을 처음부터 짓는다. 실패하면 status=failed로 남기고 예외를 올린다."""
    store = store or get_canon_store()
    if store is None:
        raise RuntimeError("canon store is not configured (POSTGRES_DSN or SUPABASE_URL)")
    url = upload_source(content_id, text)
    ref = _meta_ref(content_id)
    ref.set({"canon": {"source_url": url, "status": "building", "version": VERSION}}, merge=True)
    try:
        result = await CanonBuilder(store).build(content_id, text, max_chapters=max_chapters)
    except Exception:
        ref.set({"canon": {"status": "failed"}}, merge=True)
        raise
    ref.set({"canon": {
        "source_url": url, "status": "ready", "version": VERSION,
        "chapters": result["chapters"], "characters": result["characters"],
        "overview": result["overview"], "failed_chapters": result["failed_chapters"],
        "built_at": datetime.now(timezone.utc).isoformat(),
    }}, merge=True)
    return result
