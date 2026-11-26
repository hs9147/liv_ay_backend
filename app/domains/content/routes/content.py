from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from typing import Optional

from app.core.dependencies import get_current_user, get_current_user_optional, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from google.cloud.firestore_v1.base_query import FieldFilter
from app.models.content import ContentDetail, RatingRequest, ReportRequest
from app.domains.content.services.content_service import (
    ContentService, _get_tier_limits, _localized_genre, _localized_era, _localized_synopsis,
)

router = APIRouter(prefix="/content", tags=["content"])


def get_content_service() -> ContentService:
    return ContentService(get_db())


async def _assert_content_text_allowed(
    db, uid: str, text: str, is_adult: bool, surface: str, content_id: Optional[str] = None,
) -> None:
    """콘텐츠 텍스트 모더레이션 — 차단 시 400.
    성인 콘텐츠는 절대 금지선 판정이 필수라 판정 실패 시에도 차단(fail-closed)."""
    if is_adult:
        return
    from app.shared.moderation_service import check_text
    mod = await check_text(db, uid, surface, text, is_adult=False, content_id=content_id)
    if not mod.allowed:
        raise HTTPException(
            status_code=400,
            detail={"code": "CONTENT_MODERATION_BLOCKED", "params": {
                "categories": [{"key": d.key, "confidence": d.confidence} for d in mod.category_details],
            }},
        )


# ── 검색/작가 트렌딩 ────────────────────────────

@router.get("/search/trending")
async def trending_queries(
    size: int = Query(default=100, ge=1, le=100),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """인기 검색어 목록. meta/trending_queries 문서의 queries 배열 반환."""
    db = get_db()
    doc = db.collection("meta").document("trending_queries").get()
    queries: list[str] = []
    if doc.exists:
        queries = (doc.to_dict() or {}).get("queries", [])
    return {"queries": queries[:size]}


@router.get("/authors/trending")
async def trending_authors(
    size: int = Query(default=100, ge=1, le=100),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """인기 작가 목록. 콘텐츠 플레이 수 합산 기준."""
    db = get_db()
    docs = (
        db.collection("contents_public")
        .where(filter=FieldFilter("is_published", "==", True))
        .order_by("play_count", direction="DESCENDING")
        .limit(size * 3)
        .get()
    )

    seen: set[str] = set()
    author_play: dict[str, int] = {}
    for doc in docs:
        d = doc.to_dict() or {}
        author_uid = d.get("author_uid", "")
        if author_uid and author_uid not in seen:
            seen.add(author_uid)
            author_play[author_uid] = d.get("play_count", 0)
        elif author_uid in author_play:
            author_play[author_uid] += d.get("play_count", 0)

    top_uids = sorted(author_play, key=lambda u: author_play[u], reverse=True)[:size]

    authors = []
    for uid in top_uids:
        user_doc = db.collection("users").document(uid).get()
        if user_doc.exists:
            u = user_doc.to_dict() or {}
            authors.append({
                "uid": uid,
                "nickname": u.get("nickname", ""),
                "avatar_url": u.get("avatar_url"),
                "total_play_count": author_play[uid],
            })

    return {"authors": authors}


# ── 목록 ────────────────────────────────────

@router.get("/list")
async def list_contents(
    background_tasks: BackgroundTasks,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=50),
    featured: bool = Query(default=False),
    trending: bool = Query(default=False),
    adult: bool = Query(default=False),
    q: Optional[str] = Query(default=None, description="키워드 검색 (제목/시노프시스 포함 여부)"),
    category: Optional[str] = Query(default=None, description="female|male"),
    play_mode: Optional[str] = Query(default=None, description="single|multi"),
    current_user: Optional[AuthenticatedUser] = Depends(get_current_user_optional),
):
    """콘텐츠 목록 조회. q 파라미터로 제목·시노프시스 키워드 검색 가능.
    로그인 없이도 조회 가능(웹 비로그인 홈 화면 등) — 이 경우 게임 언어는 기본값(ko)을
    쓰고, 성인 콘텐츠는 인증 여부를 확인할 수 없으므로 항상 제외한다."""
    svc = get_content_service()

    db = get_db()
    user_data = (
        db.collection("users").document(current_user.uid).get().to_dict() or {}
        if current_user else {}
    )
    game_language = user_data.get("game_language") or "ko"

    include_adult = False
    if adult:
        if not current_user or not user_data.get("is_adult_verified"):
            raise HTTPException(status_code=403, detail="Adult verification required")
        include_adult = True

    if q and q.strip():
        background_tasks.add_task(_record_search_query, q.strip().lower(), get_db())

    result = svc.get_content_list(
        page=page,
        size=size,
        featured_only=featured,
        trending_only=trending,
        include_adult=include_adult,
        search_q=q,
        category=category,
        play_mode=play_mode,
        lang=game_language,
    )

    # 유저별 차단 필터 — 목록 캐시는 유저 공용이므로 캐시된 결과를 변형하지 않고
    # 새 dict로 반환한다.
    blocked_ids = set(user_data.get("blocked_content_ids") or [])
    blocked_uids = set(user_data.get("blocked_uids") or [])
    if blocked_ids or blocked_uids:
        result = {
            **result,
            "items": [
                it for it in result["items"]
                if it["content_id"] not in blocked_ids
                and it["author_uid"] not in blocked_uids
            ],
        }
    return result


def _is_complete_hangul_query(q: str) -> bool:
    """한글 자모(초성/중성/종성/호환 자모) 등 미완성 문자가 포함되어 있는지 검사."""
    for char in q:
        code = ord(char)
        # Hangul Jamo (0x1100-0x11FF), Hangul Compatibility Jamo (0x3130-0x318F),
        # Hangul Jamo Extended-A (0xA960-0xA97F), Hangul Jamo Extended-B (0xD7B0-0xD7FF)
        if (0x1100 <= code <= 0x11FF) or \
           (0x3130 <= code <= 0x318F) or \
           (0xA960 <= code <= 0xA97F) or \
           (0xD7B0 <= code <= 0xD7FF):
            return False
    return True


def _record_search_query(query: str, db) -> None:
    """검색어 카운트 증가 + 상위 100개를 trending_queries에 반영."""
    if not _is_complete_hangul_query(query):
        return

    from google.cloud.firestore import Increment
    counts_ref = db.collection("meta").document("search_counts")
    counts_ref.set({query: Increment(1)}, merge=True)

    counts_doc = counts_ref.get()
    if counts_doc.exists:
        counts = counts_doc.to_dict() or {}
        top = sorted(counts, key=lambda k: counts[k], reverse=True)[:100]
        db.collection("meta").document("trending_queries").set({"queries": top})


# ── 내 콘텐츠 목록 ───────────────────────────

@router.get("/me/list")
async def my_contents(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """내가 만든 콘텐츠 목록 (draft/saved/registered/published 통합)"""
    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    limits = _get_tier_limits(user_data)
    game_language = user_data.get("game_language") or "ko"

    content_docs = (
        db.collection("contents_public")
        .where(filter=FieldFilter("author_uid", "==", current_user.uid))
        .where(filter=FieldFilter("is_deleted", "==", False))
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
            "title": d.get("title", ""),  # 창작 허브(내 작품 목록)는 번역 아닌 원본 제목으로 표시
            "synopsis": _localized_synopsis(d, game_language),
            "background_description": d.get("background_description", ""),
            "era": _localized_era(d, game_language),
            "genre": _localized_genre(d, game_language),
            "status": d.get("status", "published" if d.get("is_published") else "registered" if d.get("is_registered") else "saved"),
            "thumbnail_url": d.get("thumbnail_url"),
            "is_adult": d.get("is_adult", False),
            "eval_score": d.get("eval_score", 0),
            "max_players": d.get("max_players", 1),
            "avg_rating": d.get("avg_rating", 0.0),
            "rating_count": d.get("rating_count", 0),
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
        })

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


# ── 임시저장 ───────────────────────────

# ── 내 콘텐츠 상세 ───────────────────────────

# ── 상세 ────────────────────────────────────

@router.get("/{content_id}", response_model=ContentDetail)
async def get_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 상세 조회 (게임 시작용)."""
    svc = get_content_service()
    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    is_adult_verified = user_data.get("is_adult_verified", False)

    try:
        return svc.get_content_detail(content_id, is_adult_verified)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 삭제 ────────────────────────────────────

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
        raise HTTPException(status_code=404, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 평가 ────────────────────────────────────

@router.post("/{content_id}/evaluate")
async def evaluate_content(
    content_id: str,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """흥행 기대치 AI 평가 (60점+ 등록, 90점+ 기대작)"""
    from app.models.monitor import RequestType
    from app.shared.monitor_service import MonitorService
    from app.domains.content.services.content_service import CooldownError
    from fastapi.responses import JSONResponse
    monitor = MonitorService(get_db())
    try:
        monitor.check_and_increment(current_user.uid, RequestType.CONTENT_EVAL)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))

    svc = get_content_service()
    try:
        result = await svc.evaluate_content(current_user.uid, content_id)
        return result
    except CooldownError as e:
        d = e.eval_detail
        return JSONResponse(
            status_code=429,
            content={
                "detail": str(e),
                "next_evaluation_at": e.next_allowed_at.isoformat(),
                "total": d.get("total"),
                "originality": d.get("originality"),
                "immersion": d.get("immersion"),
                "character_appeal": d.get("character_appeal"),
                "interactivity": d.get("interactivity"),
                "is_nsfw": d.get("is_nsfw", False),
                "copyright_flagged": d.get("copyright_flagged", False),
                "copyright_note": d.get("copyright_note", ""),
                "reason": d.get("reason", ""),
            },
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── What if / 속편 작성 ──────────────────────────────────────

class WhatIfEventsRequest(BaseModel):
    change_request: str = Field(..., min_length=1, max_length=1000)


class SequelRequest(BaseModel):
    sequel_request: str = Field(..., min_length=1, max_length=1000)


# ── 작품 등록 ──────────────────────────────────────

@router.post("/{content_id}/register")
async def register_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """평가 점수 60점 이상 등록."""
    svc = get_content_service()
    try:
        result = svc.register_content(content_id, current_user.uid)
        return result
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/{id}/publish")
async def publish_content(
    id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """수동 퍼블리시: evaluate 후 점수 ≥ 60인 콘텐츠를 작가가 직접 공개"""
    svc = get_content_service()
    db = get_db()

    # 공개 직전 검사: 본문 백그라운드 판정 결과(플래그) + 제목/시놉시스 재판정
    pub = db.collection("contents_public").document(id).get().to_dict() or {}
    if pub.get("moderation_flagged"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CONTENT_MODERATION_BLOCKED",
                "params": {"categories": pub.get("moderation_categories") or []},
            },
        )
    await _assert_content_text_allowed(
        db, current_user.uid,
        f"{pub.get('title', '')}\n{pub.get('synopsis', '')}",
        is_adult=pub.get("is_adult", False), surface="content_meta", content_id=id,
    )
    try:
        return svc.publish_content(id, current_user.uid)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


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
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


# ── 별점 평가 ─────────────────────────────────────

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
        return result
    except ValueError as e:
        raise HTTPException(status_code=409, detail=error_detail(e))


# ── 링크 공유 ───────────────────────────────────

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
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))


# ── 신고 ────────────────────────────────────

@router.post("/{content_id}/report")
async def report_content(
    content_id: str,
    body: ReportRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """저작권 침해 / 부적절 콘텐츠 신고"""
    svc = get_content_service()
    return svc.report_content(current_user.uid, content_id, body.reason, body.description)


# ── 차단 ────────────────────────────────────

@router.post("/{content_id}/block")
async def block_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 차단 — 이후 이 유저의 콘텐츠 목록에서 숨겨진다."""
    from google.cloud.firestore import ArrayUnion
    db = get_db()
    if not db.collection("contents_public").document(content_id).get().exists:
        raise HTTPException(status_code=404, detail={"code": "CONTENT_NOT_FOUND", "params": {}})
    db.collection("users").document(current_user.uid).update({
        "blocked_content_ids": ArrayUnion([content_id]),
    })
    return {"blocked": True, "content_id": content_id}


@router.delete("/{content_id}/block")
async def unblock_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 차단 해제"""
    from google.cloud.firestore import ArrayRemove
    get_db().collection("users").document(current_user.uid).update({
        "blocked_content_ids": ArrayRemove([content_id]),
    })
    return {"blocked": False, "content_id": content_id}


class MergeCharactersRequest(BaseModel):
    char_a_id: str
    char_b_id: str


# 표지 이미지 생성(`/content/generate/cover`)은 media 도메인이 갖는다.
# 경로는 그대로고 구현만 `media/routes/generation.py`에 있다.
