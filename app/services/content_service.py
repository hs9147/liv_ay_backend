"""
콘텐츠 서비스
- contents_public / contents_private 동시 관리
- 흥행 기대치 평가 (Vertex AI)
- 홈화면 노출 로직 (오늘의 기대작 / 최신 인기작)
- 별점 평가
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid
import logging

from google.cloud.firestore import Client

from app.models.content import (
    ContentCreateRequest, ContentUpdateRequest,
    EvalScore, EvalResponse,
)

logger = logging.getLogger(__name__)

# ── 상수 ─────────────────────────────────────────────
EVAL_MIN_PUBLISH = 60       # 등록 가능 최소 점수
EVAL_MIN_FEATURED = 90      # 오늘의 기대작 최소 점수
EVAL_COOLDOWN_HOURS = 1     # 재평가 대기 시간
FEATURED_HOURS = 24         # 오늘의 기대작 유지 시간
TRENDING_EXTEND_HOURS = 24  # 최신 인기작 연장 단위
TRENDING_MAX_DAYS = 7       # 최신 인기작 최대 유지일
TRENDING_MIN_NEW_USERS = 5  # 연장 조건: 신규 유저
TRENDING_MIN_PLAYS = 20     # 연장 조건: 고유 유저 플레이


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

    # ── 생성 ─────────────────────────────────────────────
    def create_content(self, author_uid: str, req: ContentCreateRequest) -> str:
        """
        콘텐츠 생성
        - contents_public: 목록용 가벼운 필드
        - contents_private: context, characters_internal 등 AI용 데이터
        """
        content_id = _new_content_id()
        now = _now()

        # 캐릭터 ID 부여
        characters_with_ids = []
        char_ids = []
        for char_req in req.characters:
            char_id = _new_char_id()
            char_ids.append(char_id)
            characters_with_ids.append({
                "character_id": char_id,
                "external": char_req.external.model_dump(),
                "internal": char_req.internal.model_dump(),
                "is_protagonist": char_req.is_protagonist,
            })

        # contents_public 저장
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
            "is_hidden": False,
            "is_featured": False,
            "featured_until": None,
            "is_trending": False,
            "trending_until": None,
            "created_at": now,
            "updated_at": now,
        }
        self._pub_ref(content_id).set(pub_data)

        # contents_private 저장
        priv_data = {
            "content_id": content_id,
            "author_uid": author_uid,
            "context": req.context,
            "characters": characters_with_ids,   # external + internal 전체
            "character_ids": char_ids,
            "background": req.background.model_dump(),
            "eval_detail": None,
            "revenue_rate": 5,                   # 기본 5%, 순위에 따라 자동 변경
            "viral_reward_granted": False,
            "total_coin_consumed": 0,
            "total_revenue_coin": 0,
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
    ) -> dict:
        """공개 목록 조회 (contents_public)"""
        query = (
            self.db.collection("contents_public")
            .where("is_published", "==", True)
            .where("is_hidden", "==", False)
        )

        if not include_adult:
            query = query.where("is_adult", "==", False)

        if featured_only:
            now = _now()
            query = query.where("is_featured", "==", True)

        if trending_only:
            query = query.where("is_trending", "==", True)

        query = query.order_by("created_at", direction="DESCENDING")

        docs = query.get()
        total = len(docs)

        # 페이지네이션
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
        """
        게임 시작용 상세 조회 (API 경유 — private 포함)
        성인 콘텐츠는 인증 유저만 접근
        """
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

        # external 정보만 분리해서 응답
        characters_out = []
        for char in priv_data.get("characters", []):
            characters_out.append({
                "character_id": char["character_id"],
                "external": char["external"],
                "internal": char["internal"],   # 게임 플레이에 필요
                "is_protagonist": char.get("is_protagonist", False),
            })

        return {
            "content_id": content_id,
            "author_uid": pub_data["author_uid"],
            "title": pub_data["title"],
            "synopsis": pub_data["synopsis"],
            "context": priv_data["context"],
            "characters": characters_out,
            "background": priv_data.get("background"),
            "is_adult": pub_data.get("is_adult", False),
            "avg_rating": pub_data.get("avg_rating", 0.0),
            "rating_count": pub_data.get("rating_count", 0),
        }

    def get_my_content(self, author_uid: str, content_id: str) -> dict:
        """작가 본인의 콘텐츠 조회 (미공개 포함)"""
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")

        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise PermissionError("Not your content")

        priv_data = self._priv_ref(content_id).get().to_dict() or {}

        return {**pub_data, **priv_data}

    # ── 수정 ─────────────────────────────────────────────
    def update_content(self, author_uid: str, content_id: str, req: ContentUpdateRequest) -> None:
        """퍼블리시 전에만 수정 가능"""
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")

        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise PermissionError("Not your content")

        if pub_data.get("is_published"):
            raise ValueError("Cannot edit published content")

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
            priv_updates["context"] = req.context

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

        # 소프트 삭제 (is_hidden + is_published=False)
        now = _now()
        self._pub_ref(content_id).update({
            "is_hidden": True,
            "is_published": False,
            "updated_at": now,
        })
        logger.info(f"Content deleted: {content_id} by {author_uid}")

    # ── 수동 퍼블리시 ────────────────────────────────────────
    def publish_content(self, content_id: str, uid: str) -> dict:
        """
        수동 퍼블리시
        - 작가 본인만 가능
        - eval_score >= 60 이어야 함
        - 이미 퍼블리시된 경우 멱등 처리 (200 반환)
        """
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

    # ── 흥행 기대치 평가 ────────────────────────────────────
    async def evaluate_content(self, author_uid: str, content_id: str) -> EvalResponse:
        """
        AI로 흥행 기대치 평가
        - 60점 이상: 등록 가능
        - 90점 이상: 오늘의 기대작 등록
        - 재평가: 1시간 후
        """
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")

        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise PermissionError("Not your content")

        priv_data = self._priv_ref(content_id).get().to_dict() or {}

        # 재평가 쿨다운 체크
        eval_detail = priv_data.get("eval_detail") or {}
        next_allowed = eval_detail.get("next_eval_allowed_at")
        if next_allowed and isinstance(next_allowed, datetime):
            if _now() < next_allowed:
                raise ValueError(f"Re-evaluation not allowed until {next_allowed.isoformat()}")

        # AI 평가 호출 전 모니터링
        from app.services.monitor_service import MonitorService
        from app.models.monitor import RequestType
        monitor = MonitorService(self.db)
        try:
            monitor.check_and_increment(author_uid, RequestType.CONTENT_EVAL)
        except ValueError as e:
            raise ValueError(str(e))

        from app.services.content_eval_service import ContentEvalService
        eval_svc = ContentEvalService()
        scores = await eval_svc.evaluate(
            context=priv_data.get("context", ""),
            characters=priv_data.get("characters", []),
        )

        now = _now()
        next_eval = now + timedelta(hours=EVAL_COOLDOWN_HOURS)
        total = scores["total"]

        # 등록 가능 여부
        is_published = total >= EVAL_MIN_PUBLISH
        is_featured = total >= EVAL_MIN_FEATURED

        # contents_private 업데이트
        self._priv_ref(content_id).update({
            "eval_detail": {
                **scores,
                "evaluated_at": now,
                "next_eval_allowed_at": next_eval,
            },
            "updated_at": now,
        })

        # contents_public 업데이트
        pub_updates = {
            "eval_score": total,
            "is_published": is_published,
            "updated_at": now,
        }

        if is_featured:
            pub_updates["is_featured"] = True
            pub_updates["featured_until"] = now + timedelta(hours=FEATURED_HOURS)

        self._pub_ref(content_id).update(pub_updates)

        # 흥행 기대치 90점+ 보상 처리
        if is_featured and not priv_data.get("viral_reward_granted"):
            try:
                from app.services.credit_engine import CreditEngine
                from app.models.transaction import TransactionType
                credit = CreditEngine(self.db)
                credit.grant_viral_content_reward(author_uid, content_id)
            except Exception as e:
                logger.warning(f"Viral reward failed: {e}")

        msg = "등록되었습니다." if is_published else f"점수 미달({total}점). 60점 이상 필요합니다."
        if is_featured:
            msg = "오늘의 기대작으로 등록되었습니다!"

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
        """
        별점 평가 (1~5점, 유저-콘텐츠당 1회)
        ratings/{contentId}/reviews/{uid} 서브콘렉션에 저장
        """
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

        # avg_rating, rating_count 갱신 (트랜잭션)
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

    # ── 신고 ─────────────────────────────────────────────
    def report_content(self, uid: str, content_id: str, reason: str, description: str) -> dict:
        """신고 접수 — reports 콘렉션에 기록, 관리자 검토 후 처리"""
        report_id = str(uuid.uuid4())
        self.db.collection("reports").document(report_id).set({
            "report_id": report_id,
            "content_id": content_id,
            "reporter_uid": uid,
            "reason": reason,
            "description": description,
            "status": "pending",   # pending / confirmed / dismissed
            "created_at": _now(),
        })
        logger.info(f"Report filed: {report_id}, content={content_id}, reason={reason}")
        return {"message": "신고가 접수되었습니다. 검토 후 처리됩니다.", "report_id": report_id}

    # ── 일일 통계 롤오버 + 트렌딩 자동 갱신 (Cloud Scheduler) ───────
    def rotate_daily_stats(self) -> dict:
        """
        매일 자정 Cloud Scheduler가 호출
        1. plays_today → plays_24h 로 옮기고 plays_today=0으로 리셋
        2. new_users_today → new_users_24h 로 옮기고 new_users_today=0
        3. is_trending=True 콘텐츠 일괄 점검:
           - trending_until 만료 확인
           - 활동 기준 충족 시 24시간 연장
           - 미달 시 is_trending=False 처리
        """
        now = _now()
        rotated = 0
        extended = 0
        ended = 0

        # 발행된 모든 콘텐츠 점검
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

            # plays_today → plays_24h
            plays_today = data.get("plays_today", 0)
            new_users_today = data.get("new_users_today", 0)
            if plays_today > 0 or new_users_today > 0:
                updates["plays_24h"] = plays_today
                updates["new_users_24h"] = new_users_today
                updates["plays_today"] = 0
                updates["new_users_today"] = 0
                rotated += 1

            # 트렌딩 자동 연장/종료
            if data.get("is_trending"):
                # 24시간 활동 기준 (롤오버 직전 today 값 사용)
                if (
                    new_users_today >= TRENDING_MIN_NEW_USERS
                    and plays_today >= TRENDING_MIN_PLAYS
                ):
                    # 최대 7일 초과 방지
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
                # is_trending=False 인데 24시간 활동이 좋으면 트렌딩 진입
                if (
                    new_users_today >= TRENDING_MIN_NEW_USERS
                    and plays_today >= TRENDING_MIN_PLAYS
                ):
                    updates["is_trending"] = True
                    updates["trending_until"] = now + timedelta(hours=TRENDING_EXTEND_HOURS)
                    extended += 1

            # featured_until 만료 처리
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

    # ── 단일 콘텐츠 트렌딩 즉시 갱신 (admin 수동 호출용) ──────────
    def extend_trending(self, content_id: str) -> bool:
        """단일 콘텐츠 즉시 트렌딩 연장 (조건 충족 시)"""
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

        # 조건 미달: 트렌딩 해제
        self._pub_ref(content_id).update({
            "is_trending": False,
            "updated_at": now,
        })
        return False
