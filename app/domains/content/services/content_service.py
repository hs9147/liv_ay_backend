"""
콘텐츠 서비스
- contents_public / contents_private 동시 관리
- 흥행 기대치 평가 (Vertex AI)
- 홈화면 노출 로직 (오늘의 기대작 / 최신 인기작)
- 별점 평가
- 키워드 검색 (제목/시노프시스 인메모리 필터)
- 콘텐츠 상태(status=draft/saved/registered/published) 관리
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import secrets
import time
import uuid
import logging

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError
from app.models.content import ContentStatus, EvalResponse

logger = logging.getLogger(__name__)

# 홈 화면 목록 캐시 (인스턴스 메모리 TTL). 기대작/인기작은 1시간, 신작(그 외)은 10분.
# search_q(키워드 검색)가 있으면 결과가 요청마다 달라지므로 캐시하지 않는다.
_CONTENT_LIST_CACHE_TTL_FEATURED_TRENDING = 3600
_CONTENT_LIST_CACHE_TTL_DEFAULT = 600
_content_list_cache: dict[tuple, tuple[float, dict]] = {}




def _localized_title(pub_data: dict, lang: str) -> str:
    """title_i18n에 lang 번역이 있으면 사용, 없으면 원본 title로 폴백."""
    return (pub_data.get("title_i18n") or {}).get(lang) or pub_data.get("title", "")


def _localized_synopsis(pub_data: dict, lang: str) -> str:
    """synopsis_i18n에 lang 번역이 있으면 사용, 없으면 원본 synopsis로 폴백."""
    return (pub_data.get("synopsis_i18n") or {}).get(lang) or pub_data.get("synopsis", "")


def _localized_genre(pub_data: dict, lang: str) -> str:
    """genre_i18n에 lang 번역이 있으면 사용, 없으면 첫 번째 값 또는 빈 문자열로 폴백."""
    g_map = pub_data.get("genre_i18n") or {}
    if not g_map:
        return ""
    return g_map.get(lang) or g_map.get("ko") or g_map.get("en") or next(iter(g_map.values()), "")


def _localized_era(pub_data: dict, lang: str) -> str:
    """era_i18n에 lang 번역이 있으면 사용, 없으면 원본 era로 폴백."""
    e_map = pub_data.get("era_i18n") or {}
    return e_map.get(lang) or pub_data.get("era", "")


def _get_tier_limits(user_data: dict) -> dict:
    plan = user_data.get("subscription_plan", "free")
    grade = user_data.get("creator_grade", {})
    grade_name = grade.get("grade", "player") if isinstance(grade, dict) else str(grade)
    is_pro = plan == "pro"
    is_pro_creator = grade_name == "pro_creator"
    is_creator = grade_name in ("creator", "pro_creator")
    # 프로 구독(pro) 또는 pro_creator 등급은 최상위 작성 한도를 동일하게 적용
    is_pro_tier = is_pro or is_pro_creator
    content_slots = 10 if is_pro_tier else (5 if is_creator else 3)
    return {
        "content_slots": content_slots,
        "context_max_length": 100_000 if is_pro_tier else (12_000 if is_creator else 5_000),
        "max_characters": 30 if is_pro_tier else (5 if is_creator else 3),
        "max_events": 100 if is_pro_tier else (12 if is_creator else 9),
    }


class CooldownError(Exception):
    def __init__(self, next_allowed_at: datetime, eval_detail: dict | None = None):
        self.next_allowed_at = next_allowed_at
        self.eval_detail = eval_detail or {}
        super().__init__(f"Re-evaluation not allowed until {next_allowed_at.isoformat()}")


# ── 상수 ───────────────────────────────────────────
EVAL_MIN_PUBLISH = 60
EVAL_MIN_FEATURED = 90
CREATOR_CONDITIONS = {"attendance_days": 7, "eval_score": 80, "unique_users": 10}
PRO_CREATOR_CONDITIONS = {"play_count": 100, "unique_users": 30, "rating_count": 15, "avg_rating": 3.5}
EVAL_COOLDOWN_MINUTES: dict[str, int] = {
    "user": 10,
    "creator": 3,
    "pro_user": 0,
    "pro_creator": 0,
}
FEATURED_HOURS = 24
TRENDING_EXTEND_HOURS = 24
TRENDING_MAX_DAYS = 7
TRENDING_MIN_NEW_USERS = 5
TRENDING_MIN_PLAYS = 20

# 콘텐츠 평가 결과 메시지 (ui_language별)
_EVAL_MESSAGES: dict[str, dict[str, str]] = {
    "ko": {
        "featured": "오늘의 기대작으로 등록되었습니다!",
        "published": "공개 등록되었습니다.",
        "eligible": "작품등록 가능한 점수입니다. '작품 등록'을 눌러 등록할 수 있습니다.",
        "inappropriate": "콘텐츠 적합성 검사 미통과. 비성인작에 성인 전용 내용이 포함되어 있습니다.",
        "insufficient": "점수 미달({total}점). {min_score}점 이상 필요합니다.",
    },
    "en": {
        "featured": "Registered as today's featured work!",
        "published": "Published successfully.",
        "eligible": "Your score qualifies for registration. Tap 'Register Work' to register.",
        "inappropriate": "Failed the content appropriateness check. This non-adult work contains adult-only content.",
        "insufficient": "Score below threshold ({total} pts). {min_score}+ points required.",
    },
    "ja": {
        "featured": "本日の期待作として登録されました！",
        "published": "公開登録されました。",
        "eligible": "作品登録が可能なスコアです。「作品登録」を押して登録できます。",
        "inappropriate": "コンテンツ適合性検査に不合格。非成人向け作品に成人向け限定の内容が含まれています。",
        "insufficient": "スコア未達（{total}点）。{min_score}点以上が必要です。",
    },
    "zh": {
        "featured": "已被评为今日期待作品！",
        "published": "已公开注册。",
        "eligible": "分数已达到注册标准，点击“作品注册”即可注册。",
        "inappropriate": "内容合规性检测未通过。非成人向作品中包含成人专属内容。",
        "insufficient": "分数不足（{total}分）。需要{min_score}分以上。",
    },
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_content_id() -> str:
    return f"cnt_{uuid.uuid4().hex[:12]}"


# 추출 백그라운드 태스크가 인스턴스 재기동 등으로 소실됐을 때 is_extracting이
# 영구히 남지 않도록, 마지막 진행 이벤트로부터 이 시간이 지나면 유효하지 않은
# 플래그로 간주한다.
_EXTRACTION_STALE_MINUTES = 10


class ContentService:
    def __init__(self, db: Client):
        self.db = db

    def _pub_ref(self, content_id: str):
        return self.db.collection("contents_public").document(content_id)

    def _priv_ref(self, content_id: str):
        return self.db.collection("contents_private").document(content_id)

    def _enforce_content_slot_limit(self, author_uid: str, limit: int) -> None:
        existing_docs = (
            self.db.collection("contents_public")
            .where(filter=FieldFilter("author_uid", "==", author_uid))
            .where(filter=FieldFilter("is_deleted", "==", False))
            .get()
        )
        if len(existing_docs) >= limit:
            raise AppError("CONTENT_SLOT_LIMIT_REACHED", limit=limit)

    # ── 생성 ───────────────────────────────────────────
    # ── 조회 ───────────────────────────────────────────
    def get_content_list(
        self,
        page: int = 1,
        size: int = 20,
        featured_only: bool = False,
        trending_only: bool = False,
        include_adult: bool = False,
        search_q: Optional[str] = None,
        category: Optional[str] = None,
        play_mode: Optional[str] = None,
        lang: str = "ko",
    ) -> dict:
        cache_key = None
        if not search_q:
            cache_key = (page, size, featured_only, trending_only, include_adult, category, play_mode, lang)
            cached = _content_list_cache.get(cache_key)
            if cached is not None:
                cached_at, cached_result = cached
                ttl = (
                    _CONTENT_LIST_CACHE_TTL_FEATURED_TRENDING
                    if (featured_only or trending_only)
                    else _CONTENT_LIST_CACHE_TTL_DEFAULT
                )
                if time.time() - cached_at < ttl:
                    return cached_result

        query = (
            self.db.collection("contents_public")
            .where(filter=FieldFilter("is_registered", "==", True))
            .where(filter=FieldFilter("is_deleted", "==", False))
        )

        if not include_adult:
            query = query.where(filter=FieldFilter("is_adult", "==", False))

        if featured_only:
            query = (
                query.where(filter=FieldFilter("is_featured", "==", True))
                .where(filter=FieldFilter("is_published", "==", True))
            )

        if trending_only:
            query = (
                query.where(filter=FieldFilter("is_trending", "==", True))
                .where(filter=FieldFilter("is_published", "==", True))
            )

        query = query.order_by("created_at", direction="DESCENDING")
        docs = query.get()

        if search_q:
            q_lower = search_q.strip().lower()
            filtered = []
            for doc in docs:
                d = doc.to_dict()
                title = (d.get("title") or "").lower()
                synopsis = (d.get("synopsis") or "").lower()
                if q_lower in title or q_lower in synopsis:
                    filtered.append(doc)
            docs = filtered

        if category == "female":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("protagonist_gender") != "male"]
        elif category == "male":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("protagonist_gender") != "female"]

        if play_mode == "single":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("max_players", 1) <= 1]
        elif play_mode == "multi":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("max_players", 1) > 1]

        total = len(docs)
        start = (page - 1) * size
        paged = docs[start:start + size]

        author_uids = {doc.to_dict()["author_uid"] for doc in paged}
        author_grades: dict[str, str] = {}
        if author_uids:
            user_refs = [self.db.collection("users").document(uid) for uid in author_uids]
            for udoc in self.db.get_all(user_refs):
                if udoc.exists:
                    udata = udoc.to_dict() or {}
                    g = udata.get("creator_grade", {})
                    author_grades[udoc.id] = g.get("grade") if isinstance(g, dict) else (g or "player")

        items = []
        for doc in paged:
            d = doc.to_dict()
            a_uid = d["author_uid"]
            items.append({
                "content_id": d["content_id"],
                "author_uid": a_uid,
                "author_nickname": d.get("author_nickname", ""),
                "title": _localized_title(d, lang),
                "synopsis": _localized_synopsis(d, lang),
                "background_description": d.get("background_description", ""),
                "era": _localized_era(d, lang),
                "genre": _localized_genre(d, lang),
                "status": d.get("status", ContentStatus.PUBLISHED.value if d.get("is_published") else ContentStatus.SAVED.value),
                "thumbnail_url": d.get("thumbnail_url"),
                "eval_score": d.get("eval_score", 0),
                "avg_rating": d.get("avg_rating", 0.0),
                "rating_count": d.get("rating_count", 0),
                "is_adult": d.get("is_adult", False),
                "is_featured": d.get("is_featured", False),
                "is_trending": d.get("is_trending", False),
                "play_count": d.get("play_count", 0),
                "max_players": d.get("max_players", 1),
                "protagonist_gender": d.get("protagonist_gender", "unknown"),
                "author_is_pro_creator": author_grades.get(a_uid) == "pro_creator",
                "created_at": d.get("created_at"),
            })

        result = {"items": items, "total": total, "page": page, "size": size}
        if cache_key is not None:
            _content_list_cache[cache_key] = (time.time(), result)
        return result

    def get_content_detail(self, content_id: str, is_adult_verified: bool = False) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")

        pub_data = pub.to_dict()
        # is_deleted(삭제됨)은 항상 차단
        if pub_data.get("is_deleted"):
            raise AppError("CONTENT_HIDDEN")
        if pub_data.get("is_adult") and not is_adult_verified:
            raise AppPermissionError("ADULT_VERIFICATION_REQUIRED")

        priv = self._priv_ref(content_id).get()
        if not priv.exists:
            raise AppError("CONTENT_DATA_NOT_FOUND")

        canon = (priv.to_dict() or {}).get("canon") or {}
        author_data = self.db.collection("users").document(pub_data["author_uid"]).get().to_dict() or {}
        return {
            "content_id": content_id,
            "author_uid": pub_data["author_uid"],
            "author_nickname": author_data.get("nickname", ""),
            "title": pub_data["title"],
            "synopsis": pub_data["synopsis"],
            "thumbnail_url": pub_data.get("thumbnail_url"),
            "status": pub_data.get("status", ContentStatus.PUBLISHED.value if pub_data.get("is_published") else ContentStatus.SAVED.value),
            "is_adult": pub_data.get("is_adult", False),
            "is_appropriate": pub_data.get("is_appropriate"),
            "avg_rating": pub_data.get("avg_rating", 0.0),
            "rating_count": pub_data.get("rating_count", 0),
            # 원작 도서관 요약(인물·사건은 /canon/contents/{id}/characters로)
            "canon": {k: canon.get(k) for k in ("status", "chapters", "characters", "overview", "start_chapter")},
        }

    def ensure_share_token(self, content_id: str, pub_data: dict | None = None) -> str:
        """콘텐츠의 공유 토큰(비공개 콘텐츠 조회용)을 반환. 없으면 새로 발급해 저장."""
        if pub_data is None:
            pub_data = self._pub_ref(content_id).get().to_dict() or {}
        token = pub_data.get("share_token")
        if not token:
            token = secrets.token_urlsafe(16)
            self._pub_ref(content_id).update({"share_token": token, "updated_at": _now()})
        return token

    def share_content(self, content_id: str, uid: str) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict() or {}
        if pub_data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        return {"share_token": self.ensure_share_token(content_id, pub_data)}

    # ── 수정 ───────────────────────────────────────────
    # ── 편집 진입 스냅샷 ───────────────────────────────
    # ── 에피소드 삭제 ──────────────────────────────────
    # ── 복제 ───────────────────────────────────────────
    # ── 삭제 ───────────────────────────────────────────
    def delete_content(self, author_uid: str, content_id: str) -> None:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if pub.to_dict()["author_uid"] != author_uid:
            raise AppPermissionError("ACCESS_DENIED")
        now = _now()
        self._pub_ref(content_id).update({
            "is_deleted": True,
            "is_published": False,
            "status": pub.to_dict().get("status", ContentStatus.SAVED.value),
            "updated_at": now,
        })
        logger.info(f"Content deleted: {content_id} by {author_uid}")

    # ── 콘텐츠 등록 ────────────────────────────────────
    # ── 캐릭터 병합 ─────────────────────────────────────────────

    def register_content(self, content_id: str, uid: str) -> dict:
        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        score = data.get("eval_score") or 0
        if score < EVAL_MIN_PUBLISH:
            raise AppError("EVAL_SCORE_INSUFFICIENT", score=score, min_score=EVAL_MIN_PUBLISH)
        if data.get("is_appropriate") is False:
            raise AppError("CONTENT_SUITABILITY_CHECK_FAILED")

        now = _now()
        pub_ref.update({
            "status": ContentStatus.REGISTERED.value,
            "is_registered": True,
            "is_published": False,
            "registered_at": now,
            "updated_at": now,
        })
        logger.info(f"Content registered: {content_id} by {uid}")
        return {
            "message": "작품등록(비공개) 상태로 변경되었습니다.",
            "content_id": content_id,
            "status": ContentStatus.REGISTERED.value,
            "registered_at": now.isoformat(),
        }

    # ── 콘텐츠 퍼블리시 ─────────────────────────────────────
    def publish_content(self, content_id: str, uid: str) -> dict:
        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        grade_info = user_data.get("creator_grade") or {}
        grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)
        if grade not in ("creator", "pro_creator"):
            raise AppPermissionError("CREATOR_GRADE_REQUIRED")

        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if data.get("is_published"):
            return {"message": "이미 퍼블리시된 작품입니다.", "content_id": content_id}
        if data.get("copyright_hold"):
            # 저작권 침해 우려로 공개 보류 중 — 매니저 해제 전까지 퍼블리시 불가.
            raise AppError("COPYRIGHT_HOLD_ACTIVE")
        score = data.get("eval_score") or 0
        if score < 60:
            raise AppError("EVAL_SCORE_INSUFFICIENT", score=score, min_score=60)

        now = _now()
        pub_ref.update({
            "status": ContentStatus.PUBLISHED.value,
            "is_published": True,
            "published_at": now,
            "updated_at": now,
        })
        logger.info(f"Content published manually: {content_id} by {uid}")

        # 첫 콘텐츠 게시 보상 — viral 보상과 동일하게 best-effort 자동 지급.
        # (수령 여부·자격 검사는 grant 트랜잭션 내부에서 처리된다)
        if not (user_data.get("reward_flags") or {}).get("first_content_posted"):
            try:
                from app.shared.credit_engine import CreditEngine
                CreditEngine(self.db).grant_first_content_reward(uid)
            except Exception as e:
                logger.warning(f"First content reward failed: {e}")
        return {
            "message": "콘텐츠가 퍼블리시되었습니다.",
            "content_id": content_id,
            "status": ContentStatus.PUBLISHED.value,
            "published_at": now.isoformat(),
        }

    # ── 언퍼블리시 ────────────────────────────────────────
    def unpublish_content(self, content_id: str, uid: str) -> dict:
        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if not data.get("is_published"):
            return {
                "message": "이미 공개되지 않은 상태입니다.",
                "content_id": content_id,
                "status": data.get("status", ContentStatus.REGISTERED.value),
            }
        now = _now()
        pub_ref.update({
            "status": ContentStatus.REGISTERED.value,
            "is_published": False,
            "unpublished_at": now,
            "updated_at": now,
        })
        logger.info(f"Content unpublished: {content_id} by {uid}")
        return {
            "message": "작품등록(비공개) 상태로 변경되었습니다.",
            "content_id": content_id,
            "status": ContentStatus.REGISTERED.value,
        }

    # ── 흥행 기대치 평가 ──────────────────────────────────
    async def evaluate_content(self, author_uid: str, content_id: str) -> EvalResponse:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        priv_data = self._priv_ref(content_id).get().to_dict() or {}

        from app.models.monitor import get_user_tier
        author_data = self.db.collection("users").document(author_uid).get().to_dict() or {}
        sub_plan = (author_data.get("subscription") or {}).get("plan", "free")
        creator_grade_val = ((author_data.get("creator_grade") or {}).get("grade", "player")
                             if isinstance(author_data.get("creator_grade"), dict)
                             else str(author_data.get("creator_grade", "player")))
        tier = get_user_tier(sub_plan, creator_grade_val)
        cooldown_minutes = EVAL_COOLDOWN_MINUTES.get(tier, 60)

        eval_detail = priv_data.get("eval_detail") or {}
        next_allowed = eval_detail.get("next_eval_allowed_at")
        if cooldown_minutes > 0 and next_allowed and isinstance(next_allowed, datetime):
            if _now() < next_allowed:
                raise CooldownError(next_allowed, eval_detail)

        canon = priv_data.get("canon") or {}
        if canon.get("status") != "ready":
            raise AppError("CANON_NOT_READY", status=canon.get("status") or "missing")
        from app.domains.canon.store import get_canon_store
        store = get_canon_store()
        if store is None:
            raise AppError("CANON_STORE_UNAVAILABLE")
        canon_arcs = await store.get("canon_arcs", content_id)
        canon_characters = await store.get("canon_characters", content_id)

        # 참고: 한도 확인/카운터 증가(check_and_increment)는 라우트
        # (POST /content/{id}/evaluate)에서 이미 수행한다. 여기서 또 하면
        # 평가 1회당 쿼터가 2회 차감되므로 호출하지 않는다.
        from app.shared.monitor_service import MonitorService
        from app.models.monitor import RequestType
        monitor = MonitorService(self.db)

        ui_language = author_data.get("ui_language", "ko")

        from app.domains.content.services.content_eval_service import ContentEvalService, EvalFailedError
        eval_svc = ContentEvalService()
        try:
            scores, eval_cost_krw = await eval_svc.evaluate(
                overview=canon.get("overview", ""),
                arcs=canon_arcs,
                characters=canon_characters,
                ui_language=ui_language,
            )
        except EvalFailedError:
            # 실패를 0점으로 위장하지 않는다: 기존 eval_detail/eval_score는
            # 건드리지 않고 실패 상태만 기록 → admin 재시도 배치가 재평가한다.
            self._priv_ref(content_id).update({
                "eval_status": "failed",
                "eval_failed_at": _now(),
            })
            monitor.log_request(
                author_uid, RequestType.CONTENT_EVAL,
                success=False, content_id=content_id,
            )
            raise AppError("CONTENT_EVAL_FAILED")

        monitor.log_request(
            author_uid, RequestType.CONTENT_EVAL,
            success=True,
            content_id=content_id,
            actual_cost_krw=eval_cost_krw,
        )

        now = _now()
        next_eval = now + timedelta(minutes=cooldown_minutes)
        total = scores["total"]
        is_nsfw = scores.get("is_nsfw", False)
        is_appropriate = True if pub_data.get("is_adult") else not is_nsfw

        is_featured = total >= EVAL_MIN_FEATURED
        is_creator = tier in ("creator", "pro_creator", "pro_user")
        is_published = False
        is_registered = False

        self._priv_ref(content_id).update({
            "eval_detail": {
                **scores,
                "evaluated_at": now,
                "next_eval_allowed_at": next_eval,
            },
            "eval_status": "completed",
            "eval_failed_at": None,
            "updated_at": now,
        })

        pub_updates: dict = {
            "eval_score": total,
            "is_appropriate": is_appropriate,
            "updated_at": now,
        }
        # 저작권 침해 우려 시 공개 보류(등록은 가능). 매니저가 리포트 확인 후 해제한다.
        # 오탐 위험이 있어 등록은 막지 않고, publish만 차단한다.
        if scores.get("copyright_flagged"):
            pub_updates["copyright_hold"] = True
            pub_updates["copyright_note"] = scores.get("copyright_note", "")
            pub_updates["copyright_flagged_at"] = now
        if is_published:
            pub_updates["status"] = ContentStatus.PUBLISHED.value
            pub_updates["is_published"] = True
        if is_registered:
            pub_updates["is_registered"] = True

        if is_featured:
            pub_updates["is_featured"] = True
            pub_updates["featured_until"] = now + timedelta(hours=FEATURED_HOURS)

        self._pub_ref(content_id).update(pub_updates)

        if is_featured and not priv_data.get("viral_reward_granted"):
            try:
                from app.shared.credit_engine import CreditEngine
                credit = CreditEngine(self.db)
                credit.grant_viral_content_reward(author_uid, content_id)
            except Exception as e:
                logger.warning(f"Viral reward failed: {e}")

        eval_messages = _EVAL_MESSAGES.get(ui_language, _EVAL_MESSAGES["ko"])
        if is_featured:
            msg = eval_messages["featured"]
        elif is_published:
            msg = eval_messages["published"]
        elif total >= EVAL_MIN_PUBLISH and is_appropriate:
            msg = eval_messages["eligible"]
        elif not is_appropriate:
            msg = eval_messages["inappropriate"]
        else:
            msg = eval_messages["insufficient"].format(total=total, min_score=EVAL_MIN_PUBLISH)

        logger.info(f"Content evaluated: {content_id}, score={total}")
        return EvalResponse(
            total=total,
            originality=scores["originality"],
            immersion=scores["immersion"],
            character_appeal=scores["character_appeal"],
            interactivity=scores["interactivity"],
            is_nsfw=is_nsfw,
            is_appropriate=is_appropriate,
            is_published=is_published,
            is_featured=is_featured,
            next_evaluation_at=next_eval,
            message=msg,
            reason=scores.get("reason", ""),
            copyright_flagged=scores.get("copyright_flagged", False),
            copyright_note=scores.get("copyright_note", ""),
        )

    # ── 별점 평가 ───────────────────────────────────────────────
    def rate_content(self, uid: str, content_id: str, score: int) -> dict:
        pub_doc = self._pub_ref(content_id).get()
        if not pub_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if not pub_doc.to_dict().get("ratings_enabled", False):
            raise AppError("RATING_NOT_ENABLED")

        review_ref = (
            self.db.collection("ratings")
            .document(content_id)
            .collection("reviews")
            .document(uid)
        )

        if review_ref.get().exists:
            raise AppError("ALREADY_RATED_CONTENT")

        now = _now()
        review_ref.set({"uid": uid, "score": score, "created_at": now})

        pub_ref = self._pub_ref(content_id)

        @self.db.transaction
        def update_rating(transaction):
            snap = pub_ref.get(transaction=transaction)
            data = snap.to_dict() or {}
            old_count = data.get("rating_count", 0)
            old_avg = data.get("avg_rating", 0.0)
            new_count = old_count + 1
            new_avg = round(((old_avg * old_count) + score) / new_count, 2)
            transaction.update(pub_ref, {
                "avg_rating": new_avg,
                "rating_count": new_count,
                "updated_at": now,
            })

        update_rating(self.db.transaction())
        logger.info(f"Rating added: content={content_id}, uid={uid}, score={score}")
        return {"message": "평가가 등록되었습니다.", "score": score}

    # ── 크리에이터 등급 현황 ────────────────────────────
    def get_creator_grade_status(self, uid: str) -> dict:
        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        grade_info = user_data.get("creator_grade") or {}
        grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)
        daily = user_data.get("daily_status") or {}
        attendance = daily.get("total_attendance_days", 0)
        _GRADE_FIELDS = ["eval_score", "unique_user_count", "play_count", "rating_count", "avg_rating"]
        contents = [
            c.to_dict() for c in
            self.db.collection("contents_public").where(filter=FieldFilter("author_uid", "==", uid)).select(_GRADE_FIELDS).stream()
        ]
        best_eval = max((c.get("eval_score", 0) for c in contents), default=0)
        best_unique = max((c.get("unique_user_count", 0) for c in contents), default=0)
        if grade == "player":
            return {
                "grade": grade,
                "next_grade": "creator",
                "conditions": {
                    "attendance_days": {"current": attendance, "required": CREATOR_CONDITIONS["attendance_days"], "met": attendance >= CREATOR_CONDITIONS["attendance_days"]},
                    "eval_score_80": {"current": best_eval, "required": CREATOR_CONDITIONS["eval_score"], "met": best_eval >= CREATOR_CONDITIONS["eval_score"]},
                    "unique_users_10": {"current": best_unique, "required": CREATOR_CONDITIONS["unique_users"], "met": best_unique >= CREATOR_CONDITIONS["unique_users"]},
                },
            }
        if grade == "creator":
            best_play = max((c.get("play_count", 0) for c in contents), default=0)
            best_rating_count = max((c.get("rating_count", 0) for c in contents), default=0)
            best_avg = max((c.get("avg_rating", 0.0) for c in contents), default=0.0)
            return {
                "grade": grade,
                "next_grade": "pro_creator",
                "conditions": {
                    "play_count_100": {"current": best_play, "required": PRO_CREATOR_CONDITIONS["play_count"], "met": best_play >= PRO_CREATOR_CONDITIONS["play_count"]},
                    "unique_users_30": {"current": best_unique, "required": PRO_CREATOR_CONDITIONS["unique_users"], "met": best_unique >= PRO_CREATOR_CONDITIONS["unique_users"]},
                    "rating_count_15": {"current": best_rating_count, "required": PRO_CREATOR_CONDITIONS["rating_count"], "met": best_rating_count >= PRO_CREATOR_CONDITIONS["rating_count"]},
                    "avg_rating_3_5": {"current": best_avg, "required": PRO_CREATOR_CONDITIONS["avg_rating"], "met": best_avg >= PRO_CREATOR_CONDITIONS["avg_rating"]},
                },
            }
        return {"grade": grade, "next_grade": None, "conditions": {}}

    # ── 신고 ───────────────────────────────────────────
    def report_content(self, uid: str, content_id: str, reason: str, description: str) -> dict:
        report_id = str(uuid.uuid4())
        self.db.collection("reports").document(report_id).set({
            "report_id": report_id,
            "content_id": content_id,
            "reporter_uid": uid,
            "reason": reason,
            "description": description,
            "status": "pending",
            "created_at": _now(),
        })
        logger.info(f"Report filed: {report_id}, content={content_id}, reason={reason}")
        return {"message": "신고가 접수되었습니다. 검토 후 처리됩니다.", "report_id": report_id}

    # ── 일일 통계 롤오버 + 트렌딩 자동 갱신 ─────────────
    def rotate_daily_stats(self) -> dict:
        now = _now()
        rotated = 0
        extended = 0
        ended = 0

        docs = (
            self.db.collection("contents_public")
            .where(filter=FieldFilter("is_published", "==", True))
            .where(filter=FieldFilter("is_deleted", "==", False))
            .get()
        )

        for doc in docs:
            data = doc.to_dict()
            content_id = doc.id
            updates = {}

            plays_today = data.get("plays_today", 0)
            new_users_today = data.get("new_users_today", 0)
            if plays_today > 0 or new_users_today > 0:
                updates["plays_24h"] = plays_today
                updates["new_users_24h"] = new_users_today
                updates["plays_today"] = 0
                updates["new_users_today"] = 0
                rotated += 1

            if data.get("is_trending"):
                if (
                    new_users_today >= TRENDING_MIN_NEW_USERS
                    and plays_today >= TRENDING_MIN_PLAYS
                ):
                    first_featured = data.get("featured_until")
                    trending_until = data.get("trending_until")
                    if (
                        isinstance(first_featured, datetime)
                        and isinstance(trending_until, datetime)
                        and trending_until >= first_featured + timedelta(days=TRENDING_MAX_DAYS)
                    ):
                        updates["is_trending"] = False
                        ended += 1
                    else:
                        new_until = (trending_until or now) + timedelta(hours=TRENDING_EXTEND_HOURS)
                        updates["is_trending"] = True
                        updates["trending_until"] = new_until
                        extended += 1
                else:
                    updates["is_trending"] = False
                    ended += 1
            else:
                if (
                    new_users_today >= TRENDING_MIN_NEW_USERS
                    and plays_today >= TRENDING_MIN_PLAYS
                ):
                    updates["is_trending"] = True
                    updates["trending_until"] = now + timedelta(hours=TRENDING_EXTEND_HOURS)
                    extended += 1

            featured_until = data.get("featured_until")
            if (
                data.get("is_featured")
                and isinstance(featured_until, datetime)
                and featured_until <= now
            ):
                updates["is_featured"] = False

            if updates:
                updates["updated_at"] = now
                self._pub_ref(content_id).update(updates)

        logger.info(
            f"Daily stats rotated: counted={rotated}, "
            f"trending_extended={extended}, trending_ended={ended}"
        )
        return {
            "rotated": rotated,
            "trending_extended": extended,
            "trending_ended": ended,
        }

    def extend_trending(self, content_id: str) -> bool:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            return False
        data = pub.to_dict()
        now = _now()
        new_users_24h = data.get("new_users_24h", 0)
        plays_24h = data.get("plays_24h", 0)
        if new_users_24h >= TRENDING_MIN_NEW_USERS and plays_24h >= TRENDING_MIN_PLAYS:
            trending_until = data.get("trending_until")
            new_until = (trending_until if isinstance(trending_until, datetime) else now) \
                        + timedelta(hours=TRENDING_EXTEND_HOURS)
            self._pub_ref(content_id).update({
                "is_trending": True,
                "trending_until": new_until,
                "updated_at": now,
            })
            logger.info(f"Trending extended: {content_id} until {new_until}")
            return True
        self._pub_ref(content_id).update({
            "is_trending": False,
            "updated_at": now,
        })
        return False

    # ── 저장소 헬퍼 ──────────────────────────────────────────

# ── 크리에이터 등급 자동 승급 ──────────────────────────────────────────

def _update_content_rating_flags(uid: str, new_grade: str, db: Client, content_list: list, now: datetime) -> None:
    for c in content_list:
        cid = c.get("content_id")
        if not cid or not c.get("is_published", False):
            continue
        updates: dict = {"updated_at": now}
        if new_grade in ("creator", "pro_creator"):
            updates["ratings_enabled"] = True
        if new_grade == "pro_creator":
            updates["ratings_public"] = True
        db.collection("contents_public").document(cid).update(updates)


def check_and_upgrade_creator_grade(uid: str, db: Client) -> str | None:
    user_ref = db.collection("users").document(uid)
    user_data = user_ref.get().to_dict() or {}
    grade_info = user_data.get("creator_grade") or {}
    current_grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)

    if current_grade == "pro_creator":
        return None

    _UPGRADE_FIELDS = ["eval_score", "unique_user_count", "play_count", "rating_count", "avg_rating", "content_id", "is_published"]
    contents = [
        c.to_dict() for c in
        db.collection("contents_public").where(filter=FieldFilter("author_uid", "==", uid)).select(_UPGRADE_FIELDS).stream()
    ]

    if current_grade == "player":
        daily = user_data.get("daily_status") or {}
        if daily.get("total_attendance_days", 0) < CREATOR_CONDITIONS["attendance_days"]:
            return None
        if not any(c.get("eval_score", 0) >= CREATOR_CONDITIONS["eval_score"] for c in contents):
            return None
        if not any(c.get("unique_user_count", 0) >= CREATOR_CONDITIONS["unique_users"] for c in contents):
            return None
        new_grade = "creator"
    else:
        if not any(c.get("play_count", 0) >= PRO_CREATOR_CONDITIONS["play_count"] for c in contents):
            return None
        if not any(c.get("unique_user_count", 0) >= PRO_CREATOR_CONDITIONS["unique_users"] for c in contents):
            return None
        if not any(
            c.get("rating_count", 0) >= PRO_CREATOR_CONDITIONS["rating_count"] and
            c.get("avg_rating", 0.0) >= PRO_CREATOR_CONDITIONS["avg_rating"]
            for c in contents
        ):
            return None
        new_grade = "pro_creator"

    now = _now()
    user_ref.update({"creator_grade": {"grade": new_grade, "updated_at": now}, "updated_at": now})
    _update_content_rating_flags(uid, new_grade, db, contents, now)
    logger.info(f"Creator grade upgraded: {uid} → {new_grade}")
    return new_grade


async def evaluate_content_for_studio(db: Client, author_uid: str, content_id: str) -> dict:
    """스튜디오 평가용 구현 (포트 구현체). 판정·점수 기준은 전부 여기 것을 쓴다.

    쿨다운은 예외가 아니라 답으로 돌려준다 — 스튜디오는 `CooldownError`를 import할 수
    없고(도메인 경계), 작가에게 필요한 것은 "언제 다시 되는가"이지 예외 타입이 아니다."""
    try:
        return (await ContentService(db).evaluate_content(author_uid, content_id)).model_dump(mode="json")
    except CooldownError as e:
        d = e.eval_detail or {}
        return {"cooldown": True, "next_evaluation_at": e.next_allowed_at.isoformat(),
                "total": d.get("total"), "originality": d.get("originality"),
                "immersion": d.get("immersion"), "character_appeal": d.get("character_appeal"),
                "interactivity": d.get("interactivity"), "reason": d.get("reason", ""),
                "message": str(e)}


def register_content_for_studio(db: Client, author_uid: str, content_id: str) -> dict:
    """스튜디오 등록용 구현 (포트 구현체). 60점 기준·적합성 판정은 여기 것 그대로."""
    return ContentService(db).register_content(content_id, author_uid)


