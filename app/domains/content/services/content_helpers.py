from app.core.errors import AppError
from google.cloud.firestore import Client

def load_content(db: Client, content_id: str) -> tuple[dict, dict]:
    pub = db.collection("contents_public").document(content_id).get()
    if not pub.exists:
        raise AppError("CONTENT_NOT_FOUND")
    pub_data = pub.to_dict()
    if pub_data.get("is_deleted"):
        raise AppError("CONTENT_HIDDEN")
    priv = db.collection("contents_private").document(content_id).get()
    if not priv.exists:
        raise AppError("CONTENT_DATA_NOT_FOUND")
    priv_data = priv.to_dict()
    from app.domains.content.services.content_service import _download_context_cached
    priv_data["context"] = _download_context_cached(priv_data.get("context_storage_url", ""))
    return pub_data, priv_data
