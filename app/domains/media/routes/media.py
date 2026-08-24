from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from typing import Optional

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db, get_bucket
from app.domains.media.services.stamped_media_service import StampedMediaService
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
        "paired_media_id": data.get("paired_media_id"),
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
    from app.domains.media.services.image_gen_service import ImageGenService
    svc = ImageGenService(get_db())
    try:
        return svc.apply_media(
            current_user.uid, media_id,
            content_id=(b.get("content_id") or None),
            target=(b.get("target") or None),
            character_id=(b.get("character_id") or None),
        )
    except ValueError as e:
        code = getattr(e, "code", None)
        status = 403 if code == "ACCESS_DENIED" else 404 if code in (
            "CONTENT_NOT_FOUND", "MEDIA_NOT_FOUND", "CHARACTER_NOT_FOUND",
        ) else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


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
    from app.domains.media.services.image_gen_service import ImageGenService
    svc = ImageGenService(get_db())
    try:
        return svc.clear_content_image(current_user.uid, content_id, target, character_id)
    except ValueError as e:
        code = getattr(e, "code", None)
        status = 403 if code == "ACCESS_DENIED" else 404 if code in (
            "CONTENT_NOT_FOUND", "MEDIA_NOT_FOUND", "CHARACTER_NOT_FOUND",
        ) else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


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
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND", "params": {}})

    data = doc.to_dict() or {}
    if data.get("uid") != current_user.uid:
        raise HTTPException(status_code=403, detail={"code": "ACCESS_DENIED", "params": {}})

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


# ── 표식본 요청 (다운로드용) ──────────────────────────────────────
@router.post("/{media_id}/stamped")
async def request_stamped_media(
    media_id: str,
    response: Response,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """밖으로 나갈 영상의 표식본을 요청한다 (총괄 확정 2026-08 — 워커에서 큐로 처리).

    **여기서 굽지 않는다.** 인코딩은 5초 영상에 1.7 vCPU-초 / 최대 211MB이고 이
    서비스는 `512Mi / CPU=1 / 동시 80`이다 — 요청 안에서 돌리면 두 건이 겹칠 때
    인스턴스가 넘어가고, 그 인스턴스의 결제 요청까지 함께 죽는다.

    준비되면 클라이언트가 `stamped_media/{media_id}` 문서 구독으로 알게 된다. 상태
    조회 엔드포인트를 따로 두지 않는 이유다.

    **이미지는 여기 오지 않는다.** 앱이 저장하는 순간 기기에서 새긴다 — 원본을 건드리지
    않고, 서버가 할 일도 없다.
    """
    db = get_db()
    doc = db.collection("media_library").document(media_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND", "params": {}})

    data = doc.to_dict() or {}
    if data.get("uid") != current_user.uid:
        raise HTTPException(status_code=403, detail={"code": "ACCESS_DENIED", "params": {}})
    if data.get("type") != "video":
        raise HTTPException(status_code=400, detail={"code": "NOT_A_VIDEO", "params": {}})

    result = StampedMediaService(db).request(current_user.uid, media_id)
    # 준비된 것은 그대로 준다 — 한 번 구운 영상을 다시 굽지 않는다.
    response.status_code = 200 if result["status"] == "ready" else 202
    return result
