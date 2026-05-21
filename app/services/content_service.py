"""
콘텐츠 서비스
- contents_public / contents_private 동시 관리
- 흥행 기대치 평가 (Vertex AI)
- 홈화면 노출 로직 (오늘의 기대작 / 최신 인기작)
- 별점 평가
- 키워드 검색 (제목/시놉시스 인메모리 필터)
- 임시저장 슬롯 (content_save_slots 컬렉션)
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid
import logging

from google.cloud.firestore import Client, Increment

from app.models.content import (
    ContentCreateRequest, ContentUpdateRequest,
    EvalScore, EvalResponse,
)

logger = logging.getLogger(__name__)


def _download_context_from_storage(url: str) -> str:
    """GCS URL에서 context 텍스트를 다운로드합니다."""
    if not url:
        return ""
    try:
        from google.cloud import storage
        # gs://bucket/path 형식 파싱
        if url.startswith("gs://"):
            parts = url[5:].split("/", 1)
            if len(parts) != 2:
                return ""
            bucket_name, blob_path = parts[0], parts[1]
        else:
            return ""
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_path)
        return blob.download_as_text(encoding="utf-8")
    except Exception as e:
        logger.warning(f"GCS context download failed ({url}): {e}")
        return ""


def _get_tier_limits(user_data: dict) -> dict:
    plan = user_data.get("subscription_plan", "free")
    grade = user_data.get("creator_grade", {})
    grade_name = grade.get("grade", "player") if isinstance(grade, dict) else str(grade)
    is_pro = plan == "pro"
    is_pro_creator = grade_name == "pro_creator"
    return {
        "writing_slots": 10 if is_pro_creator else 3,
        "save_slots": 10 if (is_pro or is_pro_creator) else 3,
        "context_max_length": 100_000 if is_pro_creator else 9_000,
        "max_characters": 10 if is_pro_creator else 3,
        "max_events": 100 if is_pro_creator else 9,
    }


# ── 상수 ─────────────────────────────────────────────
EVAL_MIN_PUBLISH = 60
EVAL_MIN_FEATURED = 90
CREATOR_CONDITIONS = {"attendance_days": 7, "eval_score": 90, "unique_users": 10}
PRO_CREATOR_CONDITIONS = {"play_count": 100, "unique_users": 30, "rating_count": 15, "avg_rating": 3.5}
EVAL_COOLDOWN_HOURS = 0 # 1시간 재평가 쿨다운 (테스트용 0시간)
FEATURED_HOURS = 24
TRENDING_EXTEND_HOURS = 24
TRENDING_MAX_DAYS = 7
TRENDING_MIN_NEW_USERS = 5
TRENDING_MIN_PLAYS = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_content_id() -> str:
    return f"cnt_{uuid.uuid4().hex[:12]}"


def _new_char_id() -> str:
    return f"char_{uuid.uuid4().hex[:8]}"


class ContentService:
    def __init__(self, db: Client):
        self.db = db

    def _pub_ref(self, content_id: str):
        return self.db.collection("contents_public").document(content_id)

    def _priv_ref(self, content_id: str):
        return self.db.collection("contents_private").document(content_id)

    def _build_characters_private(
        self,
        characters: list,
        existing_characters: Optional[list[dict]] = None,
    ) -> tuple[list[dict], list[str]]:
        existing_by_name = {}
        for char in existing_characters or []:
            static = char.get("static") or char.get("external") or {}
            name = static.get("name")
            if name:
                existing_by_name[name] = char

        characters_with_ids = []
        char_ids = []

        for char_req in characters:
            static_data = char_req.static.model_dump(mode="json")
            behavioral_data = char_req.behavioral.model_dump(mode="json")
            dynamic_data = char_req.dynamic.model_dump(mode="json")
            name = static_data.get("name")
            existing = existing_by_name.pop(name, None) if name else None

            char_id = (existing or {}).get("character_id") or _new_char_id()
            existing_static = (existing or {}).get("static") or (existing or {}).get("external") or {}
            if not static_data.get("base_image_url") and existing_static.get("base_image_url"):
                static_data["base_image_url"] = existing_static["base_image_url"]

            char_ids.append(char_id)
            characters_with_ids.append({
                "character_id": char_id,
                "static": static_data,
                "behavioral": behavioral_data,
                "dynamic": dynamic_data,
                "relationships": char_req.relationships,
                "is_protagonist": char_req.is_protagonist,
            })

        return characters_with_ids, char_ids

    # ── 생성 ─────────────────────────────────────────────
    def create_content(self, author_uid: str, req: ContentCreateRequest, user_data: Optional[dict] = None) -> str:
        limits = _get_tier_limits(user_data or {})

        existing_docs = (
            self.db.collection("contents_public")
            .where("author_uid", "==", author_uid)
            .where("is_hidden", "==", False)
            .get()
        )
        if len(existing_docs) >= limits["writing_slots"]:
            raise ValueError(f"Writing slot limit reached ({limits['writing_slots']}). Delete an existing work first.")

        if len(req.context) > limits["context_max_length"]:
            raise ValueError(f"Context too long (max {limits['context_max_length']} chars).")
        if len(req.characters) > limits["max_characters"]:
            raise ValueError(f"Too many characters (max {limits['max_characters']}).")
        if len(req.events) > limits["max_events"]:
            raise ValueError(f"Too many events (max {limits['max_events']}).")

        content_id = _new_content_id()
        now = _now()

        context_storage_url = self._upload_context_to_storage(
            f"contents/{author_uid}/{content_id}/context.txt", req.context
        ) if req.context else ""

        characters_with_ids, char_ids = self._build_characters_private(req.characters)

        pub_data = {
            "content_id": content_id,
            "author_uid": author_uid,
            "title": req.title,
            "synopsis": req.synopsis,
            "thumbnail_url": None,
            "eval_score": 0,
            "avg_rating": 0.0,
            "rating_count": 0,
            "play_count": 0,
            "unique_user_count": 0,
            "is_published": False,
            "is_adult": req.is_adult,
            "max_players": req.max_players,
            "is_hidden": False,
            "is_featured": False,
            "featured_until": None,
            "is_trending": False,
            "trending_until": None,
            "created_at": now,
            "updated_at": now,
        }
        self._pub_ref(content_id).set(pub_data)

        priv_data = {
            "content_id": content_id,
            "author_uid": author_uid,
            "context_storage_url": context_storage_url,
            "characters": characters_with_ids,
            "character_ids": char_ids,
            "background": req.background.model_dump(mode="json"),
            "character_relationships": [r.model_dump() for r in req.character_relationships],
            "events": [e.model_dump() for e in req.events],
            "eval_detail": None,
            "revenue_rate": 5,
            "viral_reward_granted": False,
            "total_coin_consumed": 0,
            "total_revenue_coin": 0,
            "max_players": req.max_players,
            "game_mode": req.game_mode.value if hasattr(req.game_mode, 'value') else req.game_mode,
            "turn_time_limit": req.turn_time_limit,
            "timeout_change": req.timeout_change.value if hasattr(req.timeout_change, 'value') else req.timeout_change,
            "created_at": now,
            "updated_at": now,
        }
        self._priv_ref(content_id).set(priv_data)

        logger.info(f"Content created: {content_id} by {author_uid}")
        return content_id

    # ── 조회 ─────────────────────────────────────────────
    def get_content_list(
        self,
        page: int = 1,
        size: int = 20,
        featured_only: bool = False,
        trending_only: bool = False,
        include_adult: bool = False,
        search_q: Optional[str] = None,
    ) -> dict:
        """공개 목록 조회. search_q가 있으면 제목/시놉시스 인메모리 키워드 필터 적용."""
        query = (
            self.db.collection("contents_public")
            .where("is_published", "==", True)
            .where("is_hidden", "==", False)
        )

        if not include_adult:
            query = query.where("is_adult", "==", False)

        if featured_only:
            query = query.where("is_featured", "==", True)

        if trending_only:
            query = query.where("is_trending", "==", True)

        query = query.order_by("created_at", direction="DESCENDING")

        docs = query.get()

        # 키워드 필터 (인메모리 — 소규모 컬렉션 대상)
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

        total = len(docs)

        start = (page - 1) * size
        paged = docs[start:start + size]

        items = []
        for doc in paged:
            d = doc.to_dict()
            items.append({
                "content_id": d["content_id"],
                "author_uid": d["author_uid"],
                "title": d["title"],
                "synopsis": d["synopsis"],
                "thumbnail_url": d.get("thumbnail_url"),
                "eval_score": d.get("eval_score", 0),
                "avg_rating": d.get("avg_rating", 0.0),
                "rating_count": d.get("rating_count", 0),
                "is_adult": d.get("is_adult", False),
                "is_featured": d.get("is_featured", False),
                "is_trending": d.get("is_trending", False),
                "play_count": d.get("play_count", 0),
                "created_at": d.get("created_at"),
            })

        return {"items": items, "total": total, "page": page, "size": size}

    def get_content_detail(self, content_id: str, is_adult_verified: bool = False) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")

        pub_data = pub.to_dict()

        if pub_data.get("is_hidden"):
            raise ValueError("Content is hidden")

        if pub_data.get("is_adult") and not is_adult_verified:
            raise PermissionError("Adult verification required")

        priv = self._priv_ref(content_id).get()
        if not priv.exists:
            raise ValueError("Content private data not found")

        priv_data = priv.to_dict()

        characters_out = []
        for char in priv_data.get("characters", []):
            characters_out.append({
                "character_id": char["character_id"],
                "static": char.get("static") or char.get("external", {}),
                "behavioral": char.get("behavioral") or {},
                "dynamic": char.get("dynamic") or char.get("internal", {}),
                "relationships": char.get("relationships", {}),
                "is_protagonist": char.get("is_protagonist", False),
            })

        context = _download_context_from_storage(priv_data.get("context_storage_url", ""))

        return {
            "content_id": content_id,
            "author_uid": pub_data["author_uid"],
            "title": pub_data["title"],
            "synopsis": pub_data["synopsis"],
            "context": context,
            "characters": characters_out,
            "background": priv_data.get("background"),
            "character_relationships": priv_data.get("character_relationships", []),
            "events": priv_data.get("events", []),
            "is_adult": pub_data.get("is_adult", False),
            "avg_rating": pub_data.get("avg_rating", 0.0),
            "rating_count": pub_data.get("rating_count", 0),
            "max_players": priv_data.get("max_players", 1),
            "game_mode": priv_data.get("game_mode", "sync"),
            "turn_time_limit": priv_data.get("turn_time_limit", 0),
            "timeout_change": priv_data.get("timeout_change", "none"),
        }

    def get_my_content(self, author_uid: str, content_id: str) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise PermissionError("Not your content")
        priv_data = self._priv_ref(content_id).get().to_dict() or {}
        context = _download_context_from_storage(priv_data.get("context_storage_url", ""))
        return {**pub_data, **priv_data, "context": context}

    # ── 수정 ─────────────────────────────────────────────
    def update_content(self, author_uid: str, content_id: str, req: ContentUpdateRequest) -> None:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise PermissionError("Not your content")

        now = _now()
        pub_updates = {"updated_at": now}
        priv_updates = {"updated_at": now}

        if req.title is not None:
            pub_updates["title"] = req.title
        if req.synopsis is not None:
            pub_updates["synopsis"] = req.synopsis
        if req.is_adult is not None:
            pub_updates["is_adult"] = req.is_adult
        if req.context is not None:
            url = self._upload_context_to_storage(
                f"contents/{pub_data['author_uid']}/{content_id}/context.txt", req.context
            )
            priv_updates["context_storage_url"] = url
        if req.characters is not None:
            priv_data = self._priv_ref(content_id).get().to_dict() or {}
            characters_with_ids, char_ids = self._build_characters_private(
                req.characters,
                existing_characters=priv_data.get("characters", []),
            )
            priv_updates["characters"] = characters_with_ids
            priv_updates["character_ids"] = char_ids
        if req.background is not None:
            priv_updates["background"] = req.background.model_dump(mode="json")
        if req.character_relationships is not None:
            priv_updates["character_relationships"] = [r.model_dump() for r in req.character_relationships]
        if req.events is not None:
            priv_updates["events"] = [e.model_dump() for e in req.events]
        if req.max_players is not None:
            priv_updates["max_players"] = req.max_players
            pub_updates["max_players"] = req.max_players
        if req.game_mode is not None:
            priv_updates["game_mode"] = req.game_mode.value if hasattr(req.game_mode, 'value') else req.game_mode
        if req.turn_time_limit is not None:
            priv_updates["turn_time_limit"] = req.turn_time_limit
        if req.timeout_change is not None:
            priv_updates["timeout_change"] = req.timeout_change.value if hasattr(req.timeout_change, 'value') else req.timeout_change

        # If content is published and there are actual changes, revert to unpublished
        if pub_data.get("is_published") and (len(pub_updates) > 1 or len(priv_updates) > 1):
            pub_updates["is_published"] = False
            pub_updates["unpublished_at"] = now

        if len(pub_updates) > 1:
            self._pub_ref(content_id).update(pub_updates)
        if len(priv_updates) > 1:
            self._priv_ref(content_id).update(priv_updates)

    # ── 삭제 ─────────────────────────────────────────────
    def delete_content(self, author_uid: str, content_id: str) -> None:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")
        if pub.to_dict()["author_uid"] != author_uid:
            raise PermissionError("Not your content")
        now = _now()
        self._pub_ref(content_id).update({
            "is_hidden": True,
            "is_published": False,
            "updated_at": now,
        })
        logger.info(f"Content deleted: {content_id} by {author_uid}")

    # ── 수동 퍼블리시 ────────────────────────────────────────
    def publish_content(self, content_id: str, uid: str) -> dict:
        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        grade_info = user_data.get("creator_grade") or {}
        grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)
        if grade not in ("creator", "pro_creator"):
            raise PermissionError("크리에이터 이상 등급만 공개 게시할 수 있습니다.")

        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise ValueError("Content not found")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise PermissionError("Not the content author")
        if data.get("is_published"):
            return {"message": "이미 퍼블리시된 작품입니다.", "content_id": content_id}
        score = data.get("eval_score") or 0
        if score < 60:
            raise ValueError(f"평가 점수 부족 (현재 {score}점, 최소 60점 필요)")

        now = _now()
        pub_ref.update({
            "is_published": True,
            "published_at": now,
            "updated_at": now,
        })
        logger.info(f"Content published manually: {content_id} by {uid}")
        return {
            "message": "콘텐츠가 퍼블리시되었습니다.",
            "content_id": content_id,
            "published_at": now.isoformat(),
        }

    # ── 언퍼블리시 ────────────────────────────────────────────
    def unpublish_content(self, content_id: str, uid: str) -> dict:
        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise ValueError("Content not found")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise PermissionError("Not the content author")
        if not data.get("is_published"):
            return {"message": "이미 임시저장 상태입니다.", "content_id": content_id}
        now = _now()
        pub_ref.update({
            "is_published": False,
            "unpublished_at": now,
            "updated_at": now,
        })
        logger.info(f"Content unpublished: {content_id} by {uid}")
        return {"message": "임시저장 상태로 변경되었습니다.", "content_id": content_id}

    # ── 흥행 기대치 평가 ────────────────────────────────────
    async def evaluate_content(self, author_uid: str, content_id: str) -> EvalResponse:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise PermissionError("Not your content")

        priv_data = self._priv_ref(content_id).get().to_dict() or {}

        eval_detail = priv_data.get("eval_detail") or {}
        next_allowed = eval_detail.get("next_eval_allowed_at")
        if next_allowed and isinstance(next_allowed, datetime):
            if _now() < next_allowed:
                raise ValueError(f"Re-evaluation not allowed until {next_allowed.isoformat()}")

        from app.services.monitor_service import MonitorService
        from app.models.monitor import RequestType
        monitor = MonitorService(self.db)
        try:
            monitor.check_and_increment(author_uid, RequestType.CONTENT_EVAL)
        except ValueError as e:
            raise ValueError(str(e))

        from app.services.content_eval_service import ContentEvalService
        eval_svc = ContentEvalService()
        context = _download_context_from_storage(priv_data.get("context_storage_url", ""))
        scores = await eval_svc.evaluate(
            context=context,
            characters=priv_data.get("characters", []),
        )

        now = _now()
        next_eval = now + timedelta(hours=EVAL_COOLDOWN_HOURS)
        total = scores["total"]

        is_featured = total >= EVAL_MIN_FEATURED
        author_data = self.db.collection("users").document(author_uid).get().to_dict() or {}
        author_grade_info = author_data.get("creator_grade") or {}
        author_grade = author_grade_info.get("grade", "player") if isinstance(author_grade_info, dict) else str(author_grade_info)
        is_creator = author_grade in ("creator", "pro_creator")
        is_published = False
        is_link_shareable = False

        self._priv_ref(content_id).update({
            "eval_detail": {
                **scores,
                "evaluated_at": now,
                "next_eval_allowed_at": next_eval,
            },
            "updated_at": now,
        })

        pub_updates: dict = {
            "eval_score": total,
            "updated_at": now,
        }
        if is_published:
            pub_updates["is_published"] = True
        if is_link_shareable:
            pub_updates["is_link_shareable"] = True

        if is_featured:
            pub_updates["is_featured"] = True
            pub_updates["featured_until"] = now + timedelta(hours=FEATURED_HOURS)

        self._pub_ref(content_id).update(pub_updates)

        if is_featured and not priv_data.get("viral_reward_granted"):
            try:
                from app.services.credit_engine import CreditEngine
                credit = CreditEngine(self.db)
                credit.grant_viral_content_reward(author_uid, content_id)
            except Exception as e:
                logger.warning(f"Viral reward failed: {e}")

        if is_featured:
            msg = "오늘의 기대작으로 등록되었습니다!"
        elif is_published:
            msg = "공개 등록되었습니다."
        elif is_link_shareable:
            msg = "링크 공유가 활성화되었습니다. 크리에이터가 되면 공개 게시할 수 있습니다."
        else:
            msg = f"점수 미달({total}점). 60점 이상 필요합니다."

        logger.info(f"Content evaluated: {content_id}, score={total}")
        return EvalResponse(
            total=total,
            originality=scores["originality"],
            immersion=scores["immersion"],
            character_appeal=scores["character_appeal"],
            interactivity=scores["interactivity"],
            is_published=is_published,
            is_featured=is_featured,
            next_eval_allowed_at=next_eval,
            message=msg,
        )

    # ── 별점 평가 ─────────────────────────────────────────────
    def rate_content(self, uid: str, content_id: str, score: int) -> dict:
        pub_doc = self._pub_ref(content_id).get()
        if not pub_doc.exists:
            raise ValueError("Content not found")
        if not pub_doc.to_dict().get("ratings_enabled", False):
            raise ValueError("별점 기능이 활성화되지 않은 콘텐츠입니다.")

        review_ref = (
            self.db.collection("ratings")
            .document(content_id)
            .collection("reviews")
            .document(uid)
        )

        if review_ref.get().exists:
            raise ValueError("Already rated this content")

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

    # ── 링크 공유 ─────────────────────────────────────────
    def share_content(self, content_id: str, uid: str) -> dict:
        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise ValueError("Content not found")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise PermissionError("Not the content author")
        now = _now()
        pub_ref.update({"is_link_shareable": True, "updated_at": now})
        logger.info(f"Content link-shared: {content_id} by {uid}")
        return {"message": "링크 공유가 활성화되었습니다.", "content_id": content_id}

    # ── 크리에이터 등급 현황 ────────────────────────────────
    def get_creator_grade_status(self, uid: str) -> dict:
        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        grade_info = user_data.get("creator_grade") or {}
        grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)
        daily = user_data.get("daily_status") or {}
        attendance = daily.get("total_attendance_days", 0)
        contents = [c.to_dict() for c in self.db.collection("contents_public").where("author_uid", "==", uid).stream()]
        best_eval = max((c.get("eval_score", 0) for c in contents), default=0)
        best_unique = max((c.get("unique_user_count", 0) for c in contents), default=0)
        if grade == "player":
            return {
                "grade": grade,
                "next_grade": "creator",
                "conditions": {
                    "attendance_days": {"current": attendance, "required": CREATOR_CONDITIONS["attendance_days"], "met": attendance >= CREATOR_CONDITIONS["attendance_days"]},
                    "eval_score_90": {"current": best_eval, "required": CREATOR_CONDITIONS["eval_score"], "met": best_eval >= CREATOR_CONDITIONS["eval_score"]},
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

    # ── 신고 ─────────────────────────────────────────────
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

    # ── 일일 통계 롤오버 + 트렌딩 자동 갱신 ───────
    def rotate_daily_stats(self) -> dict:
        now = _now()
        rotated = 0
        extended = 0
        ended = 0

        docs = (
            self.db.collection("contents_public")
            .where("is_published", "==", True)
            .where("is_hidden", "==", False)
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

    def _upload_context_to_storage(self, path: str, context: str) -> str:
        """GCS에 context 텍스트를 업로드하고 GCS URL을 반환합니다."""
        try:
            from google.cloud import storage
            from app.core.config import get_settings
            bucket_name = get_settings().gcs_bucket_name
            client = storage.Client()
            bucket = client.bucket(bucket_name)
            blob = bucket.blob(path)
            blob.upload_from_string(context, content_type="text/plain; charset=utf-8")
            return f"gs://{bucket_name}/{path}"
        except Exception as e:
            logger.warning(f"GCS context upload failed for {path}: {e}")
            return ""

    # ── 임시저장 슬롯 ─────────────────────────────────────────

    def save_draft_slot(
        self,
        author_uid: str,
        data: dict,
        slot_id: Optional[str] = None,
        slot_type: str = "draft",
    ) -> str:
        """임시저장 슬롯에 초안 저장. slot_id가 없으면 새 슬롯을 생성합니다."""
        now = _now()
        slot_ref = None

        if slot_id:
            slot_ref = self.db.collection("content_save_slots").document(slot_id)
            existing_slot = slot_ref.get()
            if not existing_slot.exists or existing_slot.to_dict().get("author_uid") != author_uid:
                slot_id = None
                slot_ref = None

        if slot_id is None:
            user_data = self.db.collection("users").document(author_uid).get().to_dict() or {}
            limits = _get_tier_limits(user_data)
            existing_slots = (
                self.db.collection("content_save_slots")
                .where("author_uid", "==", author_uid)
                .get()
            )
            if len(existing_slots) >= limits["save_slots"]:
                raise ValueError(
                    f"임시저장 슬롯 한도 초과 ({limits['save_slots']}개). "
                    "기존 슬롯을 삭제한 후 다시 시도하세요."
                )
            slot_id = f"slot_{uuid.uuid4().hex[:12]}"
            slot_ref = self.db.collection("content_save_slots").document(slot_id)

        context = data.get("context", "")
        context_storage_url = self._upload_context_to_storage(
            f"draft_slots/{author_uid}/{slot_id}/context.txt", context
        ) if context else None

        save_data = {
            "slot_id": slot_id,
            "author_uid": author_uid,
            "slot_type": data.get("slot_type", slot_type),
            "title": data.get("title", ""),
            "synopsis": data.get("synopsis", ""),
            "context_storage_url": context_storage_url,
            "characters": data.get("characters", []),
            "character_relationships": data.get("character_relationships", []),
            "events": data.get("events", []),
            "background": data.get("background"),
            "is_adult": data.get("is_adult", False),
            "updated_at": now,
        }

        existing = slot_ref.get()
        if existing.exists:
            save_data["created_at"] = existing.to_dict().get("created_at", now)
            slot_ref.update(save_data)
        else:
            save_data["created_at"] = now
            slot_ref.set(save_data)

        logger.info(f"Draft slot saved: {slot_id} by {author_uid}")
        return slot_id

    def get_draft_slots(self, author_uid: str) -> list:
        """사용자의 임시저장 슬롯 목록 조회 (최근 수정순)"""
        docs = (
            self.db.collection("content_save_slots")
            .where("author_uid", "==", author_uid)
            .order_by("updated_at", direction="DESCENDING")
            .get()
        )
        return [doc.to_dict() for doc in docs]

    def get_draft_slot(self, author_uid: str, slot_id: str) -> dict:
        """임시저장 슬롯 단건 조회"""
        slot_ref = self.db.collection("content_save_slots").document(slot_id)
        slot = slot_ref.get()
        if not slot.exists:
            raise ValueError("슬롯을 찾을 수 없습니다.")
        data = slot.to_dict()
        if data.get("author_uid") != author_uid:
            raise PermissionError("본인의 슬롯만 조회할 수 있습니다.")
        context = _download_context_from_storage(data.get("context_storage_url", ""))
        return {**data, "context": context}

    def delete_draft_slot(self, author_uid: str, slot_id: str) -> None:
        """임시저장 슬롯 삭제"""
        slot_ref = self.db.collection("content_save_slots").document(slot_id)
        slot = slot_ref.get()
        if not slot.exists:
            raise ValueError("슬롯을 찾을 수 없습니다.")
        if slot.to_dict().get("author_uid") != author_uid:
            raise PermissionError("본인의 슬롯만 삭제할 수 있습니다.")
        slot_ref.delete()
        logger.info(f"Draft slot deleted: {slot_id} by {author_uid}")


# ── 크리에이터 등급 자동 승급 ────────────────────────────────────────

def _update_content_rating_flags(uid: str, new_grade: str, db: Client, content_list: list, now: datetime) -> None:
    """등급 승급 시 해당 유저의 공개 콘텐츠 rating 플래그 업데이트"""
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
    """조건 충족 시 크리에이터 등급 자동 승급. 승급된 새 등급 반환, 변화 없으면 None."""
    user_ref = db.collection("users").document(uid)
    user_data = user_ref.get().to_dict() or {}
    grade_info = user_data.get("creator_grade") or {}
    current_grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)

    if current_grade == "pro_creator":
        return None

    contents = [c.to_dict() for c in db.collection("contents_public").where("author_uid", "==", uid).stream()]

    if current_grade == "player":
        daily = user_data.get("daily_status") or {}
        if daily.get("total_attendance_days", 0) < CREATOR_CONDITIONS["attendance_days"]:
            return None
        if not any(c.get("eval_score", 0) >= CREATOR_CONDITIONS["eval_score"] for c in contents):
            return None
        if not any(c.get("unique_user_count", 0) >= CREATOR_CONDITIONS["unique_users"] for c in contents):
            return None
        new_grade = "creator"
    else:  # creator → pro_creator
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
