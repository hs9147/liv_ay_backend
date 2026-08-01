from datetime import datetime, timezone
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from typing import Optional

from app.core.dependencies import get_current_user, get_current_user_optional, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from google.cloud.firestore_v1.base_query import FieldFilter
from app.models.content import (
    ContentCreateRequest, ContentDraftRequest, ContentStructureExtractRequest,
    ContentDetail, ContentUpdateRequest,
    RatingRequest, ReportRequest,
)
from app.domains.content.services.content_service import (
    ContentService, _get_tier_limits, check_and_upgrade_creator_grade, ExtractionInProgressError,
    _is_extraction_stale, _localized_genre, _localized_era, _localized_synopsis,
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
    from app.domains.trust.services.moderation_service import check_text
    mod = await check_text(db, uid, surface, text, is_adult=False, content_id=content_id)
    if not mod.allowed:
        raise HTTPException(
            status_code=400,
            detail={"code": "CONTENT_MODERATION_BLOCKED", "params": {
                "categories": [{"key": d.key, "confidence": d.confidence} for d in mod.category_details],
            }},
        )


async def _moderate_context_bg(
    db, uid: str, content_id: str, context: str, is_adult: Optional[bool],
) -> None:
    """본문(context) 백그라운드 모더레이션 — 저장 응답을 지연시키지 않는다.
    차단 시 moderation_flagged 표시(퍼블리시에서 차단), 통과 시 플래그 해제.
    성인 콘텐츠는 모더레이션 건너뜀."""
    if is_adult is None:
        pub = db.collection("contents_public").document(content_id).get().to_dict() or {}
        is_adult = bool(pub.get("is_adult", False))
    if is_adult:
        return
    from app.domains.trust.services.moderation_service import check_text
    mod = await check_text(db, uid, "content_context", context, is_adult=False, content_id=content_id)
    if mod.error:
        return
    try:
        db.collection("contents_public").document(content_id).update({
            "moderation_flagged": not mod.allowed,
            "moderation_categories": [
                {"key": d.key, "confidence": d.confidence} for d in mod.category_details
            ] if not mod.allowed else [],
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"moderation_flagged update failed: {e}")


# ── Context 구조 추출 ───────────────────────

@router.post("/extract-structure")
async def extract_content_structure(
    body: ContentStructureExtractRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """Context에서 캐릭터·사건을 AI로 추출 후 저장. 결과는 콘텐츠 상세 조회로 확인."""
    db = get_db()

    from app.models.monitor import RequestType
    from app.shared.monitor_service import MonitorService
    monitor = MonitorService(db)
    try:
        monitor.check_and_increment(current_user.uid, RequestType.CONTENT_EXTRACT)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))

    # 추출 시작 전 입력 텍스트 모더레이션 (성인 콘텐츠는 절대 금지선 판정 필수)
    await _assert_content_text_allowed(
        db, current_user.uid,
        f"{body.title or ''}\n{body.synopsis or ''}\n{body.context}",
        is_adult=body.is_adult, surface="content_context", content_id=body.content_id,
    )

    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    # 무료 추출은 등급과 무관하게 크리에이터 한도로 고정
    creator_limits = _get_tier_limits({"creator_grade": {"grade": "creator"}})
    max_chars = min(body.max_characters, creator_limits["max_characters"])
    max_events_allowed = min(body.max_events, creator_limits["max_events"])

    svc = get_content_service()
    try:
        content_id, context_url = svc.prepare_extraction(
            uid=current_user.uid,
            title=body.title or "",
            synopsis=body.synopsis or "",
            context=body.context,
            content_id=body.content_id,
            user_data=user_data,
        )
    except ExtractionInProgressError as e:
        raise HTTPException(status_code=409, detail=error_detail(e))
    except (ValueError, PermissionError, RuntimeError) as e:
        raise HTTPException(status_code=403 if isinstance(e, PermissionError) else 400, detail=error_detail(e))
    svc.set_extracting_flag(content_id, True)

    from app.shared.content_structure_extract_service import (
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
            genre=body.genre,
            era=body.era,
            max_characters=max_chars,
            max_events=max_events_allowed,
            source_language=body.source_language,
        )
        success = True

        svc.auto_save_extraction(
            uid=current_user.uid,
            title=body.title or "",
            synopsis=body.synopsis or "",
            context=body.context,
            extraction_result=result,
            content_id=content_id,
            context_url=context_url,
            era=body.era,
            genre=body.genre,
            background_description=body.background_description,
            is_adult=body.is_adult,
        )

        return {"content_id": content_id}
    except ContentStructureExtractionError as e:
        svc.set_extracting_flag(content_id, False)
        raise HTTPException(status_code=502, detail=error_detail(e))
    finally:
        monitor.log_request(
            current_user.uid,
            RequestType.CONTENT_EXTRACT,
            success=success,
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
            "is_extracting": bool(d.get("is_extracting")) and not _is_extraction_stale(d),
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

@router.post("/draft")
async def save_draft_content(
    body: ContentDraftRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """미완성 콘텐츠를 draft 상태로 저장합니다."""
    _assert_not_studio_managed(body.content_id)
    svc = get_content_service()
    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    try:
        content_id, characters, character_ids = svc.save_draft_content(
            current_user.uid,
            body,
            user_data=user_data,
        )
        return {
            "content_id": content_id,
            "status": "draft",
            "characters": characters,
            "character_ids": character_ids,
            "message": "임시저장되었습니다.",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


# ── 내 콘텐츠 상세 ───────────────────────────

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
        raise HTTPException(status_code=404, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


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


# ── 생성 ────────────────────────────────────

def _assert_not_studio_managed(content_id: str | None) -> None:
    """A-4 단일 원본: Studio 관할(managed_by_studio) 콘텐츠는 앱 사용자 편집 경로를 차단.
    admin·모더레이션 경로는 대상이 아니다 (마커는 편집권 표시)."""
    if not content_id:
        return
    doc = get_db().collection("contents_public").document(content_id).get()
    if doc.exists and (doc.to_dict() or {}).get("managed_by_studio"):
        raise HTTPException(status_code=403, detail={"code": "STUDIO_MANAGED_CONTENT", "params": {}})


@router.post("", status_code=201)
async def create_content(
    body: ContentCreateRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 생성"""
    _assert_not_studio_managed(body.content_id)
    svc = get_content_service()
    db = get_db()

    # 저장 전 제목/시놉시스 동기 판정 (짧아 지연 미미). 본문은 백그라운드 판정.
    await _assert_content_text_allowed(
        db, current_user.uid,
        f"{body.title}\n{body.synopsis}",
        is_adult=body.is_adult, surface="content_meta", content_id=body.content_id,
    )

    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    try:
        content_id = svc.create_content(current_user.uid, body, user_data=user_data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))

    background_tasks.add_task(
        _moderate_context_bg, db, current_user.uid, content_id, body.context, body.is_adult,
    )
    if body.scenes:
        background_tasks.add_task(_index_scene_chunks_bg, db, content_id, body.scenes)
    background_tasks.add_task(_record_tutorial_bg, db, current_user.uid, "first_content_create")

    return {
        "content_id": content_id,
        "status": "saved",
        "message": "콘텐츠가 저장되었습니다. 흥행 기대치 평가 후 등록 가능합니다.",
    }


def _record_tutorial_bg(db, uid: str, step_id: str) -> None:
    from app.shared.credit_engine import CreditEngine
    CreditEngine(db).record_tutorial_step(uid, step_id)


async def _index_scene_chunks_bg(db, content_id: str, scenes: list[dict]) -> None:
    from app.shared.rag_service import RagService
    rag_svc = RagService(db)
    await rag_svc.index_scene_chunks(content_id, scenes)


# ── 수정 ────────────────────────────────────

@router.patch("/{content_id}")
async def update_content(
    content_id: str,
    body: ContentUpdateRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 수정. 공개/등록 콘텐츠 수정 시 saved 상태로 변경."""
    _assert_not_studio_managed(content_id)
    svc = get_content_service()
    try:
        char_ids = svc.update_content(current_user.uid, content_id, body)
        if body.context is not None:
            # 본문 변경 시 백그라운드 재판정 (차단 시 플래그, 정상화 시 해제)
            background_tasks.add_task(
                _moderate_context_bg, get_db(), current_user.uid, content_id,
                body.context, body.is_adult,
            )
        return {"message": "수정되었습니다.", "character_ids": char_ids}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 복제 ────────────────────────────────────

@router.post("/{content_id}/duplicate", status_code=201)
async def duplicate_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 복제 — draft 상태로 신규 생성."""
    svc = get_content_service()
    try:
        return svc.duplicate_content(current_user.uid, content_id)
    except ValueError as e:
        status = 409 if "slot" in str(e).lower() else 404
        raise HTTPException(status_code=status, detail=error_detail(e))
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


# ── 편집 스냅샷 ────────────────────────────────

@router.post("/{content_id}/snapshot")
async def save_snapshot(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """편집 진입 시 현재 상태를 스냅샷으로 저장"""
    svc = get_content_service()
    try:
        svc.save_entry_snapshot(current_user.uid, content_id)
        return {"message": "Snapshot saved"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


@router.post("/{content_id}/restore-snapshot")
async def restore_snapshot(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """스냅샷으로 복원 (편집 취소)"""
    svc = get_content_service()
    try:
        restored = svc.restore_entry_snapshot(current_user.uid, content_id)
        return {"restored": restored}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 에피소드 삭제 ──────────────────────────────

@router.delete("/{content_id}/episodes/{episode_id}")
async def delete_episode(
    content_id: str,
    episode_id: str,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """에피소드 삭제 + RAG 정리"""
    svc = get_content_service()
    try:
        result = svc.delete_episode(current_user.uid, content_id, episode_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))

    background_tasks.add_task(_cleanup_episode_rag, content_id, episode_id)
    return result


async def _cleanup_episode_rag(content_id: str, episode_id: str) -> None:
    """에피소드의 RAG scene_chunks + embeddings 정리"""
    try:
        db = get_db()
        scenes_col = db.collection("scene_chunks").document(content_id).collection("scenes")
        docs = scenes_col.where("scene_id", ">=", f"{episode_id}_s").where(
            "scene_id", "<=", f"{episode_id}_s￿"
        ).stream()
        batch = db.batch()
        count = 0
        for doc in docs:
            batch.delete(doc.reference)
            count += 1
        if count:
            batch.commit()
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Episode RAG cleanup failed: {e}")

    try:
        from app.core.supabase_client import get_supabase
        sb = get_supabase()
        if sb:
            sb.rpc(
                "delete_episode_scene_embeddings",
                {"p_content_id": content_id, "p_episode_id_prefix": f"{episode_id}_s%"}
            ).execute()
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Episode embedding cleanup failed: {e}")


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


async def _whatif_charge_run(uid, content_id, amount, tx_type, refund_type, coro_factory):
    """monitor 한도 확인 + 보석 charge(실패 시 자동 환불)로 whatif 작업 실행."""
    from app.core.errors import AppError
    from app.models.monitor import RequestType
    from app.shared.monitor_service import MonitorService
    from app.shared.credit_engine import CreditEngine
    from app.shared.credit_guard import charge

    db = get_db()
    try:
        MonitorService(db).check_and_increment(uid, RequestType.WHATIF)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))
    try:
        async with charge(
            CreditEngine(db), uid=uid, amount=amount, currency="gem",
            tx_type=tx_type, refund_type=refund_type, content_id=content_id,
        ):
            return await coro_factory(db)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except AppError as e:
        code = getattr(e, "code", "")
        if code == "INSUFFICIENT_GEM_BALANCE":
            raise HTTPException(status_code=402, detail=error_detail(e))
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/{content_id}/whatif/events")
async def whatif_events(
    content_id: str,
    body: WhatIfEventsRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """What if 1단계: 변경 설정에 따라 사건 재구성 (보석 1). 등록된 콘텐츠면 복제본에서 진행."""
    from app.models.transaction import TransactionType
    from app.domains.game.services.whatif_service import WhatIfService
    return await _whatif_charge_run(
        current_user.uid, content_id, 1,
        TransactionType.WHATIF_EVENTS, TransactionType.WHATIF_EVENTS_REFUND,
        lambda db: WhatIfService(db).rebuild_events(current_user.uid, content_id, body.change_request),
    )


@router.post("/{content_id}/whatif/story")
async def whatif_story(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """What if 2단계: 재구성된 사건 초안에 맞춰 스토리(시놉시스·장면 설명) 재작성 (보석 2)."""
    from app.models.transaction import TransactionType
    from app.domains.game.services.whatif_service import WhatIfService
    return await _whatif_charge_run(
        current_user.uid, content_id, 2,
        TransactionType.WHATIF_STORY, TransactionType.WHATIF_STORY_REFUND,
        lambda db: WhatIfService(db).rewrite_story(current_user.uid, content_id),
    )


@router.post("/{content_id}/sequel")
async def write_sequel(
    content_id: str,
    body: SequelRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """속편 작성: 캐릭터 인계 + 이어지는 이야기 생성 (보석 2). 등록된 콘텐츠면 복제본에서 진행."""
    from app.models.transaction import TransactionType
    from app.domains.game.services.whatif_service import WhatIfService
    return await _whatif_charge_run(
        current_user.uid, content_id, 2,
        TransactionType.SEQUEL_WRITE, TransactionType.SEQUEL_WRITE_REFUND,
        lambda db: WhatIfService(db).write_sequel(current_user.uid, content_id, body.sequel_request),
    )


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


@router.post("/{content_id}/characters/merge", status_code=200)
async def merge_characters(
    content_id: str,
    body: MergeCharactersRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """캐릭터 A를 캐릭터 B에 병합. A는 제거되고 B가 존재 유지.

    A의 호칭·미보유 static/behavioral 정보·관계·이벤트 참조·트리거 조건이 B로 이전된다.
    """
    try:
        get_content_service().merge_characters(
            content_id=content_id,
            author_uid=current_user.uid,
            char_a_id=body.char_a_id,
            char_b_id=body.char_b_id,
        )
        return {"merged": True, "char_a_id": body.char_a_id, "char_b_id": body.char_b_id}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.get("/{content_id}/characters/merge-candidates")
async def get_character_merge_candidates(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """짧은 이름이 정확히 하나의 긴 실명에만 포함되는 캐릭터 병합 후보 목록.
    자동 병합하지 않으며, 사용자가 항목별로 확인 후 /characters/merge로 반영한다."""
    try:
        candidates = get_content_service().find_character_merge_candidates(
            content_id=content_id, author_uid=current_user.uid,
        )
        return {"candidates": candidates}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


from app.models.image import CoverGenRequest
from app.domains.media.services.image_gen_service import ImageGenService


@router.post("/generate/cover")
async def generate_cover_image(
    body: CoverGenRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """콘텐츠 표지 이미지 생성 (1💎)."""
    svc = ImageGenService(get_db())
    try:
        return await svc.generate_cover(current_user.uid, body.content_id, body.character_ids, body.style)
    except ValueError as e:
        code = getattr(e, "code", None)
        status = 404 if code == "CONTENT_NOT_FOUND" else 402 if code == "INSUFFICIENT_GEM_BALANCE" else 400
        raise HTTPException(status_code=status, detail=error_detail(e))
