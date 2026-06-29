"""사용자 신고 서비스 — 신고 저장 + 누적 제재(이용불가) 엔진.

제재 단계(서로 다른 신고자 3명 누적마다 승급):
- 1단계: 1시간 이용불가
- 2단계: 직전 제재로부터 24시간 내 재누적 시 24시간 이용불가
- 3단계: 직전 제재로부터 7일 내 재누적 시 7일 이용불가
- 4단계: 직전 제재로부터 30일 내 재누적 시 계정 영구정지(로그인 차단)
관찰 창이 지나 재누적되면 1단계부터 다시 시작한다. 이용불가는 멀티플레이 기능에만 적용.
"""
import uuid
import logging
from datetime import datetime, timezone, timedelta

from google.cloud import firestore
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

_USERS = "users"
_REPORTS = "user_reports"
_REPORT_THRESHOLD = 3

# 단계별 이용불가 지속시간 (4단계는 영구라 없음)
_BAN_DURATIONS = {
    1: timedelta(hours=1),
    2: timedelta(hours=24),
    3: timedelta(days=7),
}
# 단계별 "다음 단계 승급" 재누적 관찰 창 (직전 제재 시각 기준)
_ESCALATION_WINDOWS = {
    1: timedelta(hours=24),
    2: timedelta(days=7),
    3: timedelta(days=30),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def assert_not_banned(db: Client, uid: str) -> None:
    """신고 누적 제재 중이면 PermissionError. 멀티플레이 진입 액션에서 호출."""
    data = (db.collection(_USERS).document(uid).get().to_dict() or {})
    rb = data.get("report_ban") or {}
    if rb.get("permanent"):
        raise PermissionError("계정이 영구 정지되어 멀티플레이를 이용할 수 없습니다.")
    until = rb.get("banned_until")
    if until and until > _now():
        raise PermissionError(
            f"신고 누적으로 멀티플레이 이용이 제한되었습니다. 해제: {until.isoformat()}"
        )


def _next_level(level: int, last_ban_at, now: datetime) -> int:
    """현재 단계와 직전 제재 시각으로 다음 단계를 계산."""
    if level <= 0 or last_ban_at is None:
        return 1
    window = _ESCALATION_WINDOWS.get(level)
    if window and now <= last_ban_at + window:
        return level + 1
    # 관찰 창이 지났으면 1단계부터 재시작
    return 1


class ReportService:
    def __init__(self, db: Client):
        self.db = db

    def report_user(
        self,
        reporter_uid: str,
        instance_id: str,
        reported_uid: str,
        message_type: str,
        conversation: list[dict],
        reason: str = "",
    ) -> dict:
        if reporter_uid == reported_uid:
            raise ValueError("자기 자신을 신고할 수 없습니다.")

        room = self.db.collection("multiInstances").document(instance_id).get()
        if not room.exists:
            raise ValueError("Room not found")
        room_players = (room.to_dict() or {}).get("room_players", {})
        if reporter_uid not in room_players:
            raise PermissionError("해당 방의 참가자만 신고할 수 있습니다.")
        if reported_uid not in room_players:
            raise ValueError("신고 대상이 방에 없습니다.")

        report_id = str(uuid.uuid4())
        self.db.collection(_REPORTS).document(report_id).set({
            "report_id": report_id,
            "reporter_uid": reporter_uid,
            "reported_uid": reported_uid,
            "instance_id": instance_id,
            "message_type": message_type,
            "reason": reason,
            "conversation": conversation,  # 신고 대화 내용 저장
            "created_at": _now(),
        })

        return self._accumulate_and_maybe_ban(reported_uid, reporter_uid)

    def _accumulate_and_maybe_ban(self, reported_uid: str, reporter_uid: str) -> dict:
        ref = self.db.collection(_USERS).document(reported_uid)

        @firestore.transactional
        def _txn(transaction) -> dict:
            snap = ref.get(transaction=transaction)
            data = snap.to_dict() or {}
            rb = data.get("report_ban") or {}
            pending = set(rb.get("pending_reporters") or [])
            pending.add(reporter_uid)

            if len(pending) < _REPORT_THRESHOLD:
                transaction.update(ref, {"report_ban.pending_reporters": list(pending)})
                return {"banned": False, "reports": len(pending)}

            now = _now()
            new_level = _next_level(rb.get("level", 0), rb.get("last_ban_at"), now)
            update = {
                "report_ban.pending_reporters": [],
                "report_ban.level": new_level,
                "report_ban.last_ban_at": now,
            }
            if new_level >= 4:
                update["report_ban.permanent"] = True
                update["report_ban.banned_until"] = None
            else:
                update["report_ban.banned_until"] = now + _BAN_DURATIONS[new_level]
            transaction.update(ref, update)
            return {"banned": True, "level": new_level,
                    "permanent": new_level >= 4,
                    "banned_until": update["report_ban.banned_until"]}

        result = _txn(self.db.transaction())
        if result.get("permanent"):
            self._apply_permanent_ban(reported_uid)
        return result

    def _apply_permanent_ban(self, uid: str) -> None:
        """계정 영구정지: Firebase 계정 비활성화 + 토큰 폐기로 로그인 차단."""
        try:
            from firebase_admin import auth
            auth.update_user(uid, disabled=True)
            auth.revoke_refresh_tokens(uid)
        except Exception as e:
            logger.error(f"Failed to disable account {uid}: {e}")


# ── 안전 필터 위반 누적 ──────────────────────────────────────────────

_SAFETY_VIOLATION_WINDOW = timedelta(hours=24)
_SAFETY_COOLDOWNS = [
    (3, timedelta(minutes=10)),
    (6, timedelta(hours=1)),
    (10, timedelta(hours=24)),
]
_SAFETY_WARNINGS = {
    0: "⚠️ 이전 선택으로 인해 부적절한 내용이 생성될 수 있어 장면이 조정되었습니다. 다른 선택지를 선택해 주세요.",
    3: "⚠️ 안전 정책 위반이 누적되어 10분간 이용이 제한됩니다.",
    6: "⚠️ 안전 정책 위반이 반복되어 1시간 동안 이용이 제한됩니다.",
    10: "⚠️ 안전 정책 위반이 다수 누적되어 24시간 동안 이용이 제한됩니다.",
}


def record_safety_violation(db: Client, uid: str) -> dict:
    """안전 필터 위반 기록 + 쿨다운 적용. 반환: {count, cooldown_until, warning}."""
    ref = db.collection(_USERS).document(uid)
    now = _now()
    cutoff = now - _SAFETY_VIOLATION_WINDOW

    @firestore.transactional
    def _txn(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        data = snap.to_dict() or {}
        sv = data.get("safety_violations") or {}
        timestamps = [t for t in (sv.get("timestamps") or []) if t > cutoff]
        timestamps.append(now)

        cooldown_until = None
        for threshold, duration in reversed(_SAFETY_COOLDOWNS):
            if len(timestamps) >= threshold:
                cooldown_until = now + duration
                break

        update: dict = {"safety_violations.timestamps": timestamps}
        if cooldown_until:
            update["safety_violations.cooldown_until"] = cooldown_until

        transaction.update(ref, update)

        warning_key = 0
        for threshold, _ in _SAFETY_COOLDOWNS:
            if len(timestamps) >= threshold:
                warning_key = threshold
        return {
            "count": len(timestamps),
            "cooldown_until": cooldown_until,
            "warning": _SAFETY_WARNINGS.get(warning_key, _SAFETY_WARNINGS[0]),
        }

    return _txn(db.transaction())


def assert_no_safety_cooldown(db: Client, uid: str) -> None:
    """안전 필터 쿨다운 중이면 PermissionError."""
    data = (db.collection(_USERS).document(uid).get().to_dict() or {})
    until = (data.get("safety_violations") or {}).get("cooldown_until")
    if until and until > _now():
        remaining = until - _now()
        if remaining.total_seconds() > 3600:
            desc = f"{remaining.seconds // 3600 + 1}시간"
        else:
            desc = f"{max(remaining.seconds // 60, 1)}분"
        raise PermissionError(
            f"안전 정책 위반 누적으로 이용이 제한되었습니다. 약 {desc} 후 해제됩니다."
        )
