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

from app.core.errors import AppError, AppPermissionError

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


def assert_not_banned_data(data: dict) -> None:
    """이미 읽어 둔 users 문서로 제재 여부만 판정한다.

    턴 처리 경로는 같은 문서를 제재 확인과 등급 조회로 두 번 읽고 있었다.
    호출부가 한 번 읽어 두 판정에 나눠 쓸 수 있도록 조회와 판정을 분리한다."""
    rb = data.get("report_ban") or {}
    if rb.get("permanent"):
        raise AppPermissionError("ACCOUNT_SUSPENDED_MULTIPLAYER")
    until = rb.get("banned_until")
    if until and until > _now():
        raise AppPermissionError("REPORT_RESTRICTED_MULTIPLAYER", until=until.isoformat())


def assert_not_banned(db: Client, uid: str) -> None:
    """신고 누적 제재 중이면 PermissionError. 멀티플레이 진입 액션에서 호출."""
    assert_not_banned_data(db.collection(_USERS).document(uid).get().to_dict() or {})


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
            raise AppError("CANNOT_REPORT_SELF")

        room = self.db.collection("multiInstances").document(instance_id).get()
        if not room.exists:
            raise AppError("ROOM_NOT_FOUND")
        room_players = (room.to_dict() or {}).get("room_players", {})
        if reporter_uid not in room_players:
            raise AppPermissionError("REPORT_ROOM_PARTICIPANTS_ONLY")
        if reported_uid not in room_players:
            raise AppError("REPORT_TARGET_NOT_IN_ROOM")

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
        _do_permanent_ban(uid)


def _do_permanent_ban(uid: str) -> None:
    """계정 영구정지: Firebase 계정 비활성화 + 토큰 폐기로 로그인 차단."""
    try:
        from firebase_admin import auth
        auth.update_user(uid, disabled=True)
        auth.revoke_refresh_tokens(uid)
    except Exception as e:
        logger.error(f"Failed to disable account {uid}: {e}")


# ── 안전 필터 위반 누적 (사용자 신고와 동일 제재) ────────────────────

_SAFETY_BAN_WARNINGS = {
    0: "⚠️ 부적절한 내용이 생성되어 장면이 조정되었습니다. 다른 선택지를 선택해 주세요.",
    1: "⚠️ 안전 정책 위반이 누적되어 1시간 동안 이용이 제한됩니다.",
    2: "⚠️ 안전 정책 위반이 반복되어 24시간 동안 이용이 제한됩니다.",
    3: "⚠️ 안전 정책 위반이 다수 누적되어 7일 동안 이용이 제한됩니다.",
    4: "⚠️ 안전 정책 위반으로 계정이 영구 정지되었습니다.",
}


def record_safety_ban(db: Client, uid: str) -> dict:
    """안전 필터 위반을 report_ban 누적에 추가 (사용자 신고와 동일 제재)."""
    ref = db.collection(_USERS).document(uid)

    @firestore.transactional
    def _txn(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        data = snap.to_dict() or {}
        rb = data.get("report_ban") or {}
        pending = set(rb.get("pending_reporters") or [])
        pending.add(f"__safety__{uuid.uuid4().hex[:8]}")

        if len(pending) < _REPORT_THRESHOLD:
            transaction.update(ref, {"report_ban.pending_reporters": list(pending)})
            return {"banned": False, "reports": len(pending),
                    "warning": _SAFETY_BAN_WARNINGS[0]}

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
                "banned_until": update["report_ban.banned_until"],
                "warning": _SAFETY_BAN_WARNINGS.get(new_level, _SAFETY_BAN_WARNINGS[0])}

    result = _txn(db.transaction())
    if result.get("permanent"):
        _do_permanent_ban(uid)
    return result
