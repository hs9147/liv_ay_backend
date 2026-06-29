from fastapi import APIRouter, Body, Depends, HTTPException, Query
from typing import Optional

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db, get_bucket
from google.cloud.firestore_v1.base_query import FieldFilter

router = APIRouter(prefix="/media", tags=["media"])


def _format_item(doc_id: str, data: dict) -> dict:
    return {
        "id": doc_id,
        "type": data.get("type", "image"),
        "url": data.get("url", ""),
        "thumbnail_url": data.get("thumbnail_url"),
        "scene_id": data.get("scene_id"),
        "content_id": data.get("content_id"),
        "character_id": data.get("character_id"),
        "created_at": str(data.get("created_at", "")),
        "expires_at": str(data["expires_at"]) if data.get("expires_at") else None,
    }


# ── 미디어 보관함 (전체, 탭 필터) ────────────────────────────────
@router.get("/library")
async def get_media_library(
    type: Optional[str] = Query(default=None, description="cover | character | image | video"),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """사용자의 생성된 미디어 목록 조회. type 파라미터로 탭 필터링."""
    db = get_db()
    query = db.collection("media_library").where(filter=FieldFilter("uid", "==", current_user.uid))
    if type:
        query = query.where(filter=FieldFilter("type", "==", type))
    docs = list(query.limit(100).stream())
    items = [_format_item(doc.id, doc.to_dict() or {}) for doc in docs]
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return {"items": items}


# ── 콘텐츠 표지 이미지 목록 ───────────────────────────────────────
@router.get("/content/{content_id}/cover")
async def get_cover_images(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """특정 콘텐츠의 표지 이미지 목록 조회."""
    db = get_db()
    docs = list(
        db.collection("media_library")
        .where(filter=FieldFilter("uid", "==", current_user.uid))
        .where(filter=FieldFilter("content_id", "==", content_id))
        .where(filter=FieldFilter("type", "==", "cover"))
        .limit(50)
        .stream()
    )
    items = [_format_item(doc.id, doc.to_dict() or {}) for doc in docs]
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return {"items": items}


# ── 캐릭터 이미지 목록 ────────────────────────────────────────────
@router.get("/content/{content_id}/character/{character_id}")
async def get_character_images(
    content_id: str,
    character_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """특정 콘텐츠의 특정 캐릭터 이미지 목록 조회."""
    db = get_db()
    docs = list(
        db.collection("media_library")
        .where(filter=FieldFilter("uid", "==", current_user.uid))
        .where(filter=FieldFilter("content_id", "==", content_id))
        .where(filter=FieldFilter("character_id", "==", character_id))
        .where(filter=FieldFilter("type", "==", "character"))
        .limit(50)
        .stream()
    )
    items = [_format_item(doc.id, doc.to_dict() or {}) for doc in docs]
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return {"items": items}


# ── 이전 이미지 적용 ─────────────────────────────────────────────
@router.post("/{media_id}/apply")
async def apply_media(
    media_id: str,
    body: dict = Body(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """보관함의 이전 이미지를 콘텐츠에 적용.
    - cover: 콘텐츠 표지(thumbnail_url) 변경
    - character: 캐릭터 이미지(base_image_url) 변경
    body(선택): {content_id, target: 'cover'|'character', character_id} 지정 시
    미디어의 원본 대상이 아니라 현재 편집 대상에 적용(다른 콘텐츠/캐릭터 이미지 재사용).
    """
    b = body or {}
    from app.services.image_gen_service import ImageGenService
    svc = ImageGenService(get_db())
    try:
        return svc.apply_media(
            current_user.uid, media_id,
            content_id=(b.get("content_id") or None),
            target=(b.get("target") or None),
            character_id=(b.get("character_id") or None),
        )
    except ValueError as e:
        status = 403 if "권한" in str(e) else 404 if "찾을 수" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))


# ── 캐릭터 이미지 URL 직접 설정 ─────────────────────────────────
@router.post("/set-character-image")
async def set_character_image(
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """URL로 캐릭터 이미지를 직접 설정 (media_library 항목 없이)."""
    content_id = (body.get("content_id") or "").strip()
    character_id = (body.get("character_id") or "").strip()
    url = (body.get("url") or "").strip()
    if not content_id or not character_id or not url:
        raise HTTPException(status_code=400, detail="content_id, character_id, url required")
    from app.services.image_gen_service import ImageGenService
    svc = ImageGenService(get_db())
    try:
        return svc.set_character_image_url(current_user.uid, content_id, character_id, url)
    except ValueError as e:
        status = 403 if "권한" in str(e) else 404 if "찾을 수" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))


# ── 커버/캐릭터 이미지 없음 처리 ─────────────────────────────────
@router.post("/clear")
async def clear_content_image(
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """커버/캐릭터 이미지를 '없음'으로 초기화.
    body: {content_id, target: 'cover'|'character', character_id?}
    """
    content_id = (body.get("content_id") or "").strip()
    target = body.get("target", "cover")
    character_id = body.get("character_id", "")
    if not content_id:
        raise HTTPException(status_code=400, detail="content_id is required")
    from app.services.image_gen_service import ImageGenService
    svc = ImageGenService(get_db())
    try:
        return svc.clear_content_image(current_user.uid, content_id, target, character_id)
    except ValueError as e:
        status = 403 if "권한" in str(e) else 404 if "찾을 수" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))


# ── 미디어 삭제 ──────────────────────────────────────────────────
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
