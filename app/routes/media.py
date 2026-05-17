from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db, get_bucket

router = APIRouter(prefix="/media", tags=["media"])


@router.get("/library")
async def get_media_library(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """사용자의 생성된 미디어(이미지/동영상) 목록 조회"""
    db = get_db()
    docs = list(
        db.collection("media_library")
        .where("uid", "==", current_user.uid)
        .limit(100)
        .stream()
    )
    items = []
    for doc in docs:
        data = doc.to_dict() or {}
        items.append({
            "id": doc.id,
            "type": data.get("type", "image"),
            "url": data.get("url", ""),
            "scene_id": data.get("scene_id"),
            "content_id": data.get("content_id"),
            "storage_path": data.get("storage_path"),
            "context_path": data.get("context_path"),
            "created_at": str(data.get("created_at", "")),
            "expires_at": str(data.get("expires_at", "")),
        })
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return {"items": items}


@router.delete("/{media_id}")
async def delete_media(
    media_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """미디어 삭제 (보석 환불 없음)"""
    db = get_db()
    doc_ref = db.collection("media_library").document(media_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")

    data = doc.to_dict() or {}
    if data.get("uid") != current_user.uid:
        raise HTTPException(status_code=403, detail="접근 권한이 없습니다.")

    bucket = get_bucket()
    for path_key in ("storage_path", "context_path"):
        path = data.get(path_key)
        if path:
            try:
                bucket.blob(path).delete()
            except Exception:
                pass

    doc_ref.delete()
    return {"message": "삭제 완료."}
