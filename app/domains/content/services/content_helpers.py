from app.core.errors import AppError
from google.cloud.firestore import Client

def load_content(db: Client, content_id: str) -> tuple[dict, dict]:
    # 두 문서를 따로 get()하면 왕복이 두 번 더해진다. get_all은 한 번에 가져온다.
    # 반환 순서가 보장되지 않으므로 소속 컬렉션으로 구분한다.
    pub_ref = db.collection("contents_public").document(content_id)
    priv_ref = db.collection("contents_private").document(content_id)
    snaps = {s.reference.parent.id: s for s in db.get_all([pub_ref, priv_ref])}

    pub = snaps.get("contents_public")
    if pub is None or not pub.exists:
        raise AppError("CONTENT_NOT_FOUND")
    pub_data = pub.to_dict()
    if pub_data.get("is_deleted"):
        raise AppError("CONTENT_HIDDEN")
    priv = snaps.get("contents_private")
    if priv is None or not priv.exists:
        raise AppError("CONTENT_DATA_NOT_FOUND")
    priv_data = priv.to_dict()
    from app.domains.content.services.content_service import _download_context_cached
    priv_data["context"] = _download_context_cached(priv_data.get("context_storage_url", ""))
    return pub_data, priv_data
