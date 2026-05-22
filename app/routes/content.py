from datetime import datetime, timezone
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Optional

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.content import (
    ContentCreateRequest, ContentDraftRequest, ContentStructureExtractRequest,
    ContentStructureExtractResponse, ContentDetail, ContentUpdateRequest,
    RatingRequest, ReportRequest,
)
from app.services.content_service import ContentService, _get_tier_limits, check_and_upgrade_creator_grade

router = APIRouter(prefix="/content", tags=["content"])


def get_content_service() -> ContentService:
    return ContentService(get_db())


# ── Context 구조 추출 ─────────────────────────────────────

@router.post("/extract-structure", response_model=ContentStructureExtractResponse)
async def extract_content_structure(
    body: ContentStructureExtractRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """Context에서 캐릭터·인물관계·사건을 AI로 추출하고 오디오/UI 아이템을 추천."""
    db = get_db()

    from app.models.monitor import RequestType
    from app.services.monitor_service import MonitorService
    monitor = MonitorService(db)
    try:
        monitor.check_and_increment(current_user.uid, RequestType.CONTENT_EXTRACT)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=str(e))

    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    limits = _get_tier_limits(user_data)
    max_chars = min(body.max_characters, limits["max_characters"])
    max_events_allowed = min(body.max_events, limits["max_events"])

    # 상점 아이템 조회 (추천용)
    shop_items = [
        doc.to_dict()
        for doc in db.collection("shop_items").where("is_available", "==", True).stream()
    ]
    # 사용자 보유 아이템 확인
    owned_ids = {
        doc.id
        for doc in db.collection("users").document(current_user.uid)
                     .collection("owned_items").stream()
    }
    for item in shop_items:
        item["owned"] = item.get("item_id") in owned_ids

    from app.services.content_structure_extract_service import (
        ContentStructureExtractionError,
        ContentStructureExtractService,
    )
    extract_svc = ContentStructureExtractService()

    success = False
    try:
        result = await extract_svc.extract(
            context=body.context,
            title=body.title,
            synopsis=body.synopsis,
            max_characters=max_chars,
            max_events=max_events_allowed,
            shop_items=shop_items,
        )
        success = True
        return result
    except ContentStructureExtractionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    finally:
        monitor.log_request(
            current_user.uid,
            RequestType.CONTENT_EXTRACT,
            success=success,
        )


# ── 목록 ──────────────────────────────────────────────

@router.get("/list")
async def list_contents(
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=50),
    featured: bool = Query(default=False),
    trending: bool = Query(default=False),
    adult: bool = Query(default=False),
    q: Optional[str] = Query(default=None, description="키워드 검색 (제목/시놉시스 포함 여부)"),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 목록 조회. q 파라미터로 제목·시놉시스 키워드 검색 가능."""
    svc = get_content_service()

    include_adult = False
    if adult:
        db = get_db()
        user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
        if not user_data.get("is_adult_verified"):
            raise HTTPException(status_code=403, detail="Adult verification required")
        include_adult = True

    return svc.get_content_list(
        page=page,
        size=size,
        featured_only=featured,
        trending_only=trending,
        include_adult=include_adult,
        search_q=q,
    )


# ── 내 콘텐츠 목록 ─────────────────────────────────────────
# NOTE: must be registered before /{content_id} or FastAPI routes
# /me/list to the parameterized handler with content_id="me"

@router.get("/me/list")
async def my_contents(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """내가 만든 콘텐츠 목록 (draft/saved/registered/published 통합)"""
    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    limits = _get_tier_limits(user_data)

    content_docs = (
        db.collection("contents_public")
        .where("author_uid", "==", current_user.uid)
        .where("is_hidden", "==", False)
        .order_by("updated_at", direction="DESCENDING")
        .get()
    )

    items = []
    for doc in content_docs:
        d = doc.to_dict()
        items.append({
            "item_type": "content",
            "id": d.get("content_id"),
            "content_id": d.get("content_id"),
            "title": d.get("title", ""),
            "synopsis": d.get("synopsis", ""),
            "status": d.get("status", "published" if d.get("is_published") else "saved"),
            "thumbnail_url": d.get("thumbnail_url"),
            "is_published": d.get("is_published", False),
            "is_adult": d.get("is_adult", False),
            "eval_score": d.get("eval_score", 0),
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
        })

    items.sort(key=lambda x: x.get("updated_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    used = len(items)
    max_slots = limits["content_slots"]
    return {
        "items": items,
        "total": used,
        "slot_limits": {
            "used": used,
            "max": max_slots,
            "can_create_new": used < max_slots,
        },
    }


# ── 임시저장 ─────────────────────────────────────────
# NOTE: 반드시 /{content_id} 라우트 앞에 등록되어야 합니다.

@router.post("/draft")
async def save_draft_content(
    body: ContentDraftRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """미완성 콘텐츠를 draft 상태로 저장합니다."""
    svc = get_content_service()
    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    try:
        content_id = svc.save_draft_content(
            current_user.uid,
            body,
            user_data=user_data,
        )
        saved = svc.get_my_content(current_user.uid, content_id)
        return {
            "content_id": content_id,
            "status": "draft",
            "characters": saved.get("characters", []),
            "character_ids": saved.get("character_ids", []),
            "message": "임시저장되었습니다.",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── 내 콘텐츠 상세 ─────────────────────────────────────────

@router.get("/me/{content_id}")
async def get_my_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """작성/편집용 콘텐츠 상세 조회 (draft/saved/registered/published)."""
    svc = get_content_service()
    try:
        return svc.get_my_content(current_user.uid, content_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ── 상세 ──────────────────────────────────────────────

@router.get("/{content_id}", response_model=ContentDetail)
async def get_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 상세 조회 (게임 시작용)"""
    svc = get_content_service()
    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    is_adult_verified = user_data.get("is_adult_verified", False)

    try:
        return svc.get_content_detail(content_id, is_adult_verified)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ── 생성 ──────────────────────────────────────────────

@router.post("", status_code=201)
async def create_content(
    body: ContentCreateRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 생성 + RAG 인덱싱 (백그라운드)"""
    svc = get_content_service()
    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    try:
        content_id = svc.create_content(current_user.uid, body, user_data=user_data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))

    db = get_db()
    from app.services.rag_service import RagService
    rag = RagService(db)

    async def _index():
        priv = db.collection("contents_private").document(content_id).get()
        if priv.exists:
            await rag.index_content(content_id, priv.to_dict())

    background_tasks.add_task(_index)

    return {
        "content_id": content_id,
        "status": "saved",
        "message": "콘텐츠가 저장되었습니다. 흥행 기대치 평가 후 등록 가능합니다.",
    }


# ── 수정 ──────────────────────────────────────────────

@router.patch("/{content_id}")
async def update_content(
    content_id: str,
    body: ContentUpdateRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 수정. context/events 변경 시 RAG 재인덱싱. 공개/등록 콘텐츠 수정 시 saved 상태로 변경."""
    svc = get_content_service()
    try:
        svc.update_content(current_user.uid, content_id, body)

        if body.context is not None or body.characters is not None or body.events is not None:
            db = get_db()
            from app.services.rag_service import RagService
            rag = RagService(db)

            async def _reindex():
                priv = db.collection("contents_private").document(content_id).get()
                if priv.exists:
                    await rag.index_content(content_id, priv.to_dict())

            background_tasks.add_task(_reindex)

        return {"message": "수정되었습니다."}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ── 삭제 ──────────────────────────────────────────────

@router.delete("/{content_id}")
async def delete_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 삭제"""
    svc = get_content_service()
    try:
        svc.delete_content(current_user.uid, content_id)
        return {"message": "삭제되었습니다."}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ── 평가 ──────────────────────────────────────────────

@router.post("/{content_id}/evaluate")
async def evaluate_content(
    content_id: str,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """흥행 기대치 AI 평가 (60점+ 등록, 90점+ 기대작)"""
    svc = get_content_service()
    try:
        result = await svc.evaluate_content(current_user.uid, content_id)
        background_tasks.add_task(check_and_upgrade_creator_grade, current_user.uid, get_db())
        return result
    except ValueError as e:
        status = 429 if "not allowed" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ── 수동 퍼블리시 ─────────────────────────────────────────

@router.post("/{content_id}/register")
async def register_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """평가 점수 60점 이상 콘텐츠를 작품등록(비공개) 상태로 전환"""
    svc = get_content_service()
    try:
        return svc.register_content(content_id, current_user.uid)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/{content_id}/publish")
async def publish_content(
    content_id: str,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """수동 퍼블리시: evaluate 후 점수 ≥ 60인 콘텐츠를 작가가 직접 공개"""
    svc = get_content_service()
    try:
        result = svc.publish_content(content_id, current_user.uid)

        # RAG 인덱싱 (Supabase vector DB)
        db = get_db()
        from app.services.rag_service import RagService
        rag = RagService(db)

        async def _index():
            priv = db.collection("contents_private").document(content_id).get()
            if priv.exists:
                await rag.index_content(content_id, priv.to_dict())

        background_tasks.add_task(_index)
        return result
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── 언퍼블리시 ────────────────────────────────────────────

@router.post("/{content_id}/unpublish")
async def unpublish_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """퍼블리시된 콘텐츠를 작품등록(비공개) 상태로 변경"""
    svc = get_content_service()
    try:
        return svc.unpublish_content(content_id, current_user.uid)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── 별점 평가 ─────────────────────────────────────────────

@router.post("/rate")
async def rate_content(
    body: RatingRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """별점 평가 (1~5점, 유저-콘텐츠당 1회)"""
    svc = get_content_service()
    try:
        result = svc.rate_content(current_user.uid, body.content_id, body.score)
        author_uid = svc._pub_ref(body.content_id).get().to_dict().get("author_uid", "")
        if author_uid:
            background_tasks.add_task(check_and_upgrade_creator_grade, author_uid, get_db())
        return result
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


# ── 링크 공유 ─────────────────────────────────────────────

@router.post("/{content_id}/share")
async def share_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """링크 공유 활성화 (모든 등급 사용 가능)"""
    svc = get_content_service()
    try:
        return svc.share_content(content_id, current_user.uid)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── 신고 ──────────────────────────────────────────────

@router.post("/{content_id}/report")
async def report_content(
    content_id: str,
    body: ReportRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """저작권 침해 / 부적절 콘텐츠 신고"""
    svc = get_content_service()
    return svc.report_content(current_user.uid, content_id, body.reason, body.description)


from app.models.image import ImageStyle
from app.services.image_gen_service import ImageGenService


class CoverGenRequest(BaseModel):
    character_ids: list[str] = []
    style: str = "anime"


@router.post("/{content_id}/generate-cover")
async def generate_cover_image(
    content_id: str,
    body: CoverGenRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 표지 이미지 생성 (1💎)."""
    try:
        style = ImageStyle(body.style)
    except ValueError:
        style = ImageStyle.ANIME
    svc = ImageGenService(get_db())
    try:
        return await svc.generate_cover(current_user.uid, content_id, body.character_ids, style)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
