"""
모니터링 서비스
- 유저별 일일 사용량 제한 (등급별 상한 적용)
- 서버 전체 일일 예산 캡 (5만원 초과 시 AI 요청 차단)
- AI 요청 로그 (user_id / 요청 종류 / 비용)
- Firestore 트랜잭션으로 동시성 안전
"""
import uuid
import logging
from datetime import datetime, timezone
from typing import Optional

from google.cloud.firestore import Client
from google.cloud import firestore

from app.core.errors import AppError
from app.models.monitor import (
    RequestType, COST_KRW, get_tier_limits, get_user_tier,
    SERVER_DAILY_BUDGET_KRW,
)

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> str:
    return _now().strftime("%Y-%m-%d")


# Firestore 필드명 매핑
_COUNT_FIELD = {
    RequestType.GAME_NEXT:    "game_next_count",
    RequestType.IMAGE_GEN:    "image_gen_count",
    RequestType.SCENE_VIDEO_GEN: "scene_video_gen_count",
    RequestType.BGM_GEN:      "bgm_gen_count",
    RequestType.CONTENT_EVAL: "content_eval_count",
    RequestType.CONTENT_EXTRACT: "content_extract_count",
    RequestType.EPISODE_GENERATE: "episode_generate_count",
    RequestType.WHATIF:       "whatif_count",
    RequestType.CHAT:         "chat_count",
    RequestType.TTS:          "tts_count",
    RequestType.MODERATION:   "moderation_count",
}


# 서버 일일 예산 초과 여부. 요청 경로에서 Firestore를 읽지 않기 위해 프로세스 안에
# 들고 있는다. 갱신은 비용 누적(_add_server_cost)이 도는 백그라운드에서만 한다.
# (날짜, 초과여부) — 날짜가 바뀌면 초과 상태도 자동으로 풀린다.
#
# 인스턴스마다 독립이라 다른 인스턴스가 소진시킨 예산은 이 인스턴스가 자기 턴을
# 한 번 처리한 뒤에야 안다. 예산 캡은 원래도 하드 컷이 아니었다 —
# _check_server_budget이 Firestore 오류를 삼키고 요청을 통과시켰다.
_budget_blocked: tuple[str, bool] = ("", False)


def _tier_limits_from_user(user_data: dict) -> tuple[str, dict]:
    """이미 읽어 둔 users 문서로 (tier_name, limits_dict) 계산."""
    sub = user_data.get("subscription", {}) or {}
    grade_info = user_data.get("creator_grade", {}) or {}
    subscription_plan = sub.get("plan", "free")
    creator_grade = (
        grade_info.get("grade", "player")
        if isinstance(grade_info, dict)
        else str(grade_info)
    )
    tier = get_user_tier(subscription_plan, creator_grade)
    limits = get_tier_limits(subscription_plan, creator_grade)
    return tier, limits


def _get_user_tier_from_db(db: Client, uid: str) -> tuple[str, dict]:
    """Firestore에서 유저 등급 정보 조회, (tier_name, limits_dict) 반환"""
    return _tier_limits_from_user(db.collection("users").document(uid).get().to_dict() or {})


def _assert_budget_not_blocked(today: str) -> None:
    """프로세스 안 플래그만 확인한다. Firestore 왕복 없음."""
    date, blocked = _budget_blocked
    if blocked and date == today:
        raise AppError("SERVER_DAILY_BUDGET_EXCEEDED", budget_krw=SERVER_DAILY_BUDGET_KRW)


class MonitorService:
    def __init__(self, db: Client):
        self.db = db

    # ── 메인: AI 요청 전 검사 ─────────────────────────────
    def check_and_increment(
        self,
        uid: str,
        request_type: RequestType,
    ) -> None:
        """
        AI 요청 전 호출
        1. 서버 예산 캡 확인
        2. 유저 등급별 일일 한도 확인
        3. 카운터 증가
        4. 예산 누적

        초과 시 ValueError 발생 → 라우터에서 429 반환
        """
        today = _today()

        # 1. 서버 예산 캡 확인
        self._check_server_budget(today)

        # 2. 유저 등급별 한도 조회 + 확인 + 카운터 증가 (트랜잭션)
        _, limits = _get_user_tier_from_db(self.db, uid)
        self._check_and_increment_user(uid, today, request_type, limits)

        # 3. 서버 예산 누적 (best-effort, 실패해도 요청은 허용)
        cost = COST_KRW.get(request_type, 0)
        if cost > 0:
            self._add_server_cost(today, cost, request_type)

    def check_limit(
        self, uid: str, request_type: RequestType, user_data: Optional[dict] = None,
    ) -> int:
        """AI 요청 전 한도 확인만 (카운터 증가 없음). 초과 시 AppError.

        반환값은 **이번 요청을 쓰고 난 뒤** 남는 횟수다. 응답에 실어 보내면
        클라이언트가 다음 턴을 시도하기 전에 한도를 알 수 있다 — 지금은 행동을
        고르고 제출한 뒤에야 에러로 알게 된다.

        서버 예산은 여기서 Firestore를 읽지 않는다. 프로세스 안 플래그만 본다
        (갱신은 _add_server_cost가 도는 백그라운드에서). 비용 상한을 사용자
        요청을 막는 데 쓰지 않겠다는 결정이다.

        user_data를 넘기면 등급 조회용 users 문서 읽기를 건너뛴다 — 호출부가
        제재 확인 때 이미 읽은 문서를 재사용하기 위한 것이다."""
        today = _today()
        _assert_budget_not_blocked(today)
        _, limits = (
            _tier_limits_from_user(user_data) if user_data is not None
            else _get_user_tier_from_db(self.db, uid)
        )
        return self._check_user_limit_only(uid, today, request_type, limits)

    def remaining_quota(
        self, uid: str, request_type: RequestType, user_data: Optional[dict] = None,
    ) -> int:
        """남은 일일 횟수. 한도 검사와 달리 초과해도 예외를 던지지 않는다.

        아직 요청을 쓰지 않는 지점(이어하기 등)에서 잔여만 알려주기 위한 것이다."""
        _, limits = (
            _tier_limits_from_user(user_data) if user_data is not None
            else _get_user_tier_from_db(self.db, uid)
        )
        snap = (
            self.db.collection("daily_usage").document(_today())
            .collection("users").document(uid).get()
        )
        count = snap.to_dict().get(_COUNT_FIELD[request_type], 0) if snap.exists else 0
        return max(0, limits[request_type] - count)

    def record_shared_usage(
        self, uids: list[str], request_type: RequestType, actual_cost_krw: float = 0.0,
    ) -> None:
        """AI 호출 한 번을 여러 유저가 나눠 쓰는 턴(멀티 파티)용 기록.

        한도 카운터는 유저마다 1건씩 올리고(각자 자기 턴을 소비했다), 서버 예산은
        AI 호출 1건분만 누적한다. record_usage를 멤버 수만큼 부르면 예산이 인원수배로
        과대계상된다."""
        try:
            today = _today()
            for uid in {u for u in uids if u}:
                _, limits = _get_user_tier_from_db(self.db, uid)
                self._check_and_increment_user(uid, today, request_type, limits)
            cost = actual_cost_krw if actual_cost_krw > 0 else COST_KRW.get(request_type, 0)
            if cost > 0:
                self._add_server_cost(today, cost, request_type)
        except Exception as e:
            logger.warning(f"Shared usage record failed (non-critical): {e}")

    def record_usage(self, uid: str, request_type: RequestType, actual_cost_krw: float = 0.0) -> None:
        """AI 정상 완료 후 카운터 증가 + 예산 누적 (best-effort)."""
        try:
            today = _today()
            _, limits = _get_user_tier_from_db(self.db, uid)
            self._check_and_increment_user(uid, today, request_type, limits)
            cost = actual_cost_krw if actual_cost_krw > 0 else COST_KRW.get(request_type, 0)
            if cost > 0:
                self._add_server_cost(today, cost, request_type)
        except Exception as e:
            logger.warning(f"Usage record failed (non-critical): {e}")

    # ── AI 요청 후 로그 ───────────────────────────────────
    def log_request(
        self,
        uid: str,
        request_type: RequestType,
        success: bool,
        content_id: Optional[str] = None,
        actual_cost_krw: float = 0.0,
    ) -> None:
        """AI 요청 완료 후 로그 기록 (best-effort)"""
        try:
            log_id = str(uuid.uuid4())
            cost = actual_cost_krw if actual_cost_krw > 0 else COST_KRW.get(request_type, 0)
            self.db.collection("ai_logs").document(log_id).set({
                "log_id": log_id,
                "uid": uid,
                "request_type": request_type.value,
                "cost_krw": cost,
                # 실비용이 안 넘어온 로그는 COST_KRW 추정치 — 대시보드의 추정/실측 구분용
                "is_estimated": actual_cost_krw <= 0,
                "content_id": content_id,
                "success": success,
                "created_at": _now(),
            })
        except Exception as e:
            logger.warning(f"Log write failed (non-critical): {e}")

    # ── 서버 예산 캡 ──────────────────────────────────────
    def _check_server_budget(self, today: str) -> None:
        """서버 전체 일일 예산 초과 시 ValueError"""
        global _budget_blocked
        try:
            doc = self.db.collection("server_budget").document(today).get()
            if doc.exists:
                data = doc.to_dict()
                # 여기서 알아낸 초과 상태를 프로세스 플래그에도 반영한다 —
                # 턴 경로는 Firestore를 안 읽고 이 플래그만 보기 때문이다.
                _budget_blocked = (
                    today,
                    data.get("is_blocked") is True
                    or data.get("total_cost_krw", 0) >= SERVER_DAILY_BUDGET_KRW,
                )
                if data.get("is_blocked"):
                    raise AppError("SERVER_DAILY_BUDGET_EXCEEDED", budget_krw=SERVER_DAILY_BUDGET_KRW)
                total = data.get("total_cost_krw", 0)
                if total >= SERVER_DAILY_BUDGET_KRW:
                    # 차단 플래그 설정
                    self.db.collection("server_budget").document(today).update({
                        "is_blocked": True
                    })
                    raise AppError("SERVER_DAILY_BUDGET_EXCEEDED", budget_krw=SERVER_DAILY_BUDGET_KRW)
        except ValueError:
            raise
        except Exception as e:
            # Firestore 오류는 무시 (서비스 중단 방지)
            logger.warning(f"Budget check failed (allowing request): {e}")

    def _add_server_cost(
        self, today: str, cost: float, request_type: Optional[RequestType] = None
    ) -> None:
        """서버 예산 누적 (best-effort). request_type이 있으면 유형별 롤업도 누적 —
        대시보드가 ai_logs 전체를 스캔하지 않고 하루 1문서로 유형별 비용을 읽게 한다."""
        global _budget_blocked
        try:
            budget_ref = self.db.collection("server_budget").document(today)
            payload: dict = {
                "date": today,
                "total_cost_krw": firestore.Increment(cost),
            }
            # is_blocked를 여기서 False로 쓰지 않는다. 매 누적마다 썼더니 초과로
            # 세워둔 차단 플래그가 다음 턴에 그대로 지워졌다.
            if request_type is not None:
                payload["by_type"] = {
                    f"{request_type.value}_krw": firestore.Increment(cost),
                    f"{request_type.value}_count": firestore.Increment(1),
                }
            budget_ref.set(payload, merge=True)

            # 누적 결과를 되읽어 프로세스 플래그를 갱신한다. 이 함수는 응답을
            # 보낸 뒤 백그라운드에서 도므로 사용자 대기 시간에 들어가지 않는다.
            data = budget_ref.get().to_dict() or {}
            over = data.get("is_blocked") is True or data.get("total_cost_krw", 0) >= SERVER_DAILY_BUDGET_KRW
            _budget_blocked = (today, over)
            if over and data.get("is_blocked") is not True:
                budget_ref.update({"is_blocked": True})
                logger.error(
                    "Server daily budget exceeded — blocking AI requests",
                    extra={"budgetKrw": SERVER_DAILY_BUDGET_KRW,
                           "totalKrw": data.get("total_cost_krw", 0)},
                )
        except Exception as e:
            logger.warning(f"Budget update failed: {e}")

    def _check_user_limit_only(
        self, uid: str, today: str, request_type: RequestType,
        limits: dict,
    ) -> int:
        """한도 확인만 (카운터 증가 없음, 트랜잭션 불필요). 이번 건을 쓴 뒤 남는 횟수 반환."""
        usage_ref = (
            self.db.collection("daily_usage")
            .document(today)
            .collection("users")
            .document(uid)
        )
        snap = usage_ref.get()
        field = _COUNT_FIELD[request_type]
        count = snap.to_dict().get(field, 0) if snap.exists else 0
        limit = limits[request_type]
        if count >= limit:
            raise AppError("DAILY_USAGE_LIMIT_EXCEEDED", limit=limit)
        return limit - count - 1

    def _check_and_increment_user(
        self, uid: str, today: str, request_type: RequestType,
        limits: dict,
    ) -> None:
        usage_ref = (
            self.db.collection("daily_usage")
            .document(today)
            .collection("users")
            .document(uid)
        )
        transaction = self.db.transaction()
        limit = limits[request_type]

        # ── 유저 일일 한도 ────────────────────────────────────
        @firestore.transactional
        def _txn_check_user(transaction) -> None:
            snap = usage_ref.get(transaction=transaction)
            field = _COUNT_FIELD[request_type]

            if snap.exists:
                count = snap.to_dict().get(field, 0)
            else:
                count = 0

            if count >= limit:
                raise AppError("DAILY_USAGE_LIMIT_EXCEEDED", limit=limit)

            # 카운터 증가
            if snap.exists:
                transaction.update(usage_ref, {field: firestore.Increment(1)})
            else:
                transaction.set(usage_ref, {
                    "uid": uid,
                    "date": today,
                    "game_next_count": 0,
                    "image_gen_count": 0,
                    "scene_video_gen_count": 0,
                    "bgm_gen_count": 0,
                    "content_eval_count": 0,
                    "content_extract_count": 0,
                    "chat_count": 0,
                    "tts_count": 0,
                    field: 1,
                })

        _txn_check_user(transaction)

    # ── 관리자용 현황 조회 ────────────────────────────────
    def get_server_status(self, today: Optional[str] = None) -> dict:
        """오늘의 서버 예산 현황"""
        date = today or _today()
        doc = self.db.collection("server_budget").document(date).get()
        if not doc.exists:
            return {"date": date, "total_cost_krw": 0.0, "is_blocked": False,
                    "budget_krw": SERVER_DAILY_BUDGET_KRW, "usage_pct": 0.0}

        data = doc.to_dict()
        total = data.get("total_cost_krw", 0)
        return {
            "date": date,
            "total_cost_krw": total,
            "budget_krw": SERVER_DAILY_BUDGET_KRW,
            "usage_pct": round(total / SERVER_DAILY_BUDGET_KRW * 100, 1),
            "is_blocked": data.get("is_blocked", False),
        }

    def get_user_usage(self, uid: str, today: Optional[str] = None) -> dict:
        """유저의 오늘 사용량 현황 (등급별 한도 포함)"""
        date = today or _today()
        tier, limits = _get_user_tier_from_db(self.db, uid)
        doc = (
            self.db.collection("daily_usage")
            .document(date)
            .collection("users")
            .document(uid)
            .get()
        )
        data = doc.to_dict() if doc.exists else {}
        return {
            "date": date,
            "tier": tier,
            "game_next":    {"used": data.get("game_next_count", 0),    "limit": limits[RequestType.GAME_NEXT]},
            "image_gen":    {"used": data.get("image_gen_count", 0),    "limit": limits[RequestType.IMAGE_GEN]},
            "scene_video_gen": {"used": data.get("scene_video_gen_count", 0), "limit": limits[RequestType.SCENE_VIDEO_GEN]},
            "bgm_gen":      {"used": data.get("bgm_gen_count", 0),      "limit": limits[RequestType.BGM_GEN]},
            "content_eval": {"used": data.get("content_eval_count", 0), "limit": limits[RequestType.CONTENT_EVAL]},
            "content_extract": {"used": data.get("content_extract_count", 0), "limit": limits[RequestType.CONTENT_EXTRACT]},
            "chat":         {"used": data.get("chat_count", 0),         "limit": limits[RequestType.CHAT]},
            "tts":          {"used": data.get("tts_count", 0),          "limit": limits[RequestType.TTS]},
        }
