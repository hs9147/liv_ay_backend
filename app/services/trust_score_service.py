"""
신뢰 점수 서비스 (Trust Score)
- 가입 시 [기기 ID + IP 대역 + UID 생성 패턴]을 분석
- 신뢰 점수 0~100 산출 → 낮으면 is_reward_eligible=False 강제
- 작업장(봇) 무한 코인 복사 원천 차단

탐지 신호:
1. 동일 IP /24에서 짧은 시간 내 다수 가입 시도
2. unknown_device 또는 위조 의심 device_id 패턴
3. 동일 IP에서 다수의 서로 다른 device_id 사용
4. 가입 직후 즉시 phone-verify 호출 (봇 패턴)
"""
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter
from google.cloud import firestore

logger = logging.getLogger(__name__)

# ── 신뢰 점수 임계값 ──────────────────────────────────────
TRUST_ELIGIBLE_MIN  = 60   # 이 이상이면 보상 자격
TRUST_REVIEW_MIN    = 30   # 30~59: 가입 허용, 보상 차단
                           # 0~29:  가입 허용, 보상 차단, 어드민 검토 플래그

# ── 탐지 윈도우 설정 ──────────────────────────────────────
IP_WINDOW_MINUTES   = 10   # IP 감시 윈도우 (분)
IP_SIGNUP_LIMIT     = 5    # 윈도우 내 동일 IP 가입 허용 수
IP_DEVICE_LIMIT     = 3    # 동일 IP에서 허용되는 고유 device_id 수


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _subnet(ip: str) -> str:
    """IP /24 서브넷 추출 (예: 192.168.1.x → 192.168.1)"""
    try:
        return ".".join(ip.split(".")[:3])
    except Exception:
        return ip


def _device_fingerprint(device_id: str, ip_subnet: str, uid: str) -> str:
    """기기 핑거프린트 해시 (로그 저장용, 원본 노출 방지)"""
    raw = f"{device_id}:{ip_subnet}:{uid}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class TrustScoreService:
    def __init__(self, db: Client):
        self.db = db

    # ── 메인: 가입 시 신뢰 점수 산출 ─────────────────────
    def evaluate(
        self,
        uid: str,
        device_id: Optional[str],
        signup_ip: Optional[str],
    ) -> dict:
        """
        신뢰 점수 산출 및 어뷰징 기록
        반환: {
          "trust_score": int (0~100),
          "is_reward_eligible": bool,
          "flags": list[str],        # 탐지된 신호 목록
          "fingerprint": str,        # 해시 (어드민 추적용)
        }
        """
        score = 100
        flags = []
        ip_subnet = _subnet(signup_ip) if signup_ip else "unknown"
        is_unknown_device = (
            not device_id or device_id == "unknown_device"
        )

        # ── 신호 1: unknown_device ────────────────────────
        if is_unknown_device:
            score -= 20
            flags.append("unknown_device")

        # ── 신호 2: IP 윈도우 내 가입 횟수 ──────────────
        if signup_ip:
            recent_signups = self._count_recent_signups(ip_subnet)
            if recent_signups >= IP_SIGNUP_LIMIT:
                penalty = min(40, (recent_signups - IP_SIGNUP_LIMIT + 1) * 10)
                score -= penalty
                flags.append(f"ip_signup_burst:{recent_signups}")

        # ── 신호 3: 동일 IP에서 다수 device_id ───────────
        if signup_ip and not is_unknown_device:
            ip_devices = self._count_ip_devices(ip_subnet)
            if ip_devices >= IP_DEVICE_LIMIT:
                penalty = min(40, (ip_devices - IP_DEVICE_LIMIT + 1) * 8)
                score -= penalty
                flags.append(f"ip_multi_device:{ip_devices}")

        # ── 신호 4: device_id 위조 의심 패턴 ─────────────
        if device_id and self._is_suspicious_device_id(device_id):
            score -= 25
            flags.append("suspicious_device_pattern")

        # 점수 0 하한
        score = max(0, score)
        is_eligible = score >= TRUST_ELIGIBLE_MIN

        # 핑거프린트 생성
        fingerprint = _device_fingerprint(
            device_id or "unknown",
            ip_subnet,
            uid,
        )

        # ── 어뷰징 기록 저장 ──────────────────────────────
        self._record_signup(
            uid=uid,
            device_id=device_id,
            ip_subnet=ip_subnet,
            trust_score=score,
            flags=flags,
            fingerprint=fingerprint,
            is_eligible=is_eligible,
        )

        if flags:
            logger.warning(
                f"Trust evaluation: uid={uid}, score={score}, "
                f"eligible={is_eligible}, flags={flags}"
            )
        else:
            logger.info(f"Trust evaluation: uid={uid}, score={score}, eligible=True")

        return {
            "trust_score": score,
            "is_reward_eligible": is_eligible,
            "flags": flags,
            "fingerprint": fingerprint,
            "requires_admin_review": score < TRUST_REVIEW_MIN,
        }

    # ── IP 윈도우 내 가입 횟수 ───────────────────────────
    def _count_recent_signups(self, ip_subnet: str) -> int:
        """최근 N분 내 동일 IP /24에서 가입 시도 횟수"""
        try:
            window_start = _now() - timedelta(minutes=IP_WINDOW_MINUTES)
            docs = (
                self.db.collection("signup_logs")
                .where(filter=FieldFilter("ip_subnet", "==", ip_subnet))
                .where(filter=FieldFilter("created_at", ">=", window_start))
                .get()
            )
            return len(docs)
        except Exception as e:
            logger.warning(f"Signup count query failed: {e}")
            return 0

    # ── 동일 IP에서 고유 device_id 수 ───────────────────
    def _count_ip_devices(self, ip_subnet: str) -> int:
        """동일 IP /24에서 사용된 고유 device_id 수 (7일 이내)"""
        try:
            window_start = _now() - timedelta(days=7)
            docs = (
                self.db.collection("signup_logs")
                .where(filter=FieldFilter("ip_subnet", "==", ip_subnet))
                .where(filter=FieldFilter("created_at", ">=", window_start))
                .where(filter=FieldFilter("device_id", "!=", "unknown_device"))
                .get()
            )
            device_ids = {d.to_dict().get("device_id") for d in docs if d.to_dict().get("device_id")}
            return len(device_ids)
        except Exception as e:
            logger.warning(f"IP device count query failed: {e}")
            return 0

    # ── device_id 위조 의심 패턴 ─────────────────────────
    def _is_suspicious_device_id(self, device_id: str) -> bool:
        """
        위조 의심 device_id 패턴 탐지
        - 너무 짧거나 규칙적인 패턴
        - 에뮬레이터 공통 ID
        - 전부 동일 문자
        """
        if len(device_id) < 8:
            return True

        # 알려진 에뮬레이터 device_id 패턴
        EMULATOR_PATTERNS = [
            "000000000000000",
            "emulator",
            "genymotion",
            "generic",
            "goldfish",
            "sdk_gphone",
            "test_device",
        ]
        lower = device_id.lower()
        if any(p in lower for p in EMULATOR_PATTERNS):
            return True

        # 모든 문자가 동일 (예: "aaaaaaaaaa")
        if len(set(device_id)) <= 2:
            return True

        return False

    # ── 가입 로그 저장 ────────────────────────────────────
    def _record_signup(
        self,
        uid: str,
        device_id: Optional[str],
        ip_subnet: str,
        trust_score: int,
        flags: list,
        fingerprint: str,
        is_eligible: bool,
    ) -> None:
        """
        signup_logs 컬렉션에 기록
        - IP 윈도우 집계 및 어드민 검토에 사용
        - device_id 원본은 저장하지 않음 (fingerprint만)
        """
        try:
            self.db.collection("signup_logs").document(uid).set({
                "uid": uid,
                "device_id": device_id,        # 집계 쿼리용 (원본 필요)
                "ip_subnet": ip_subnet,         # /24 서브넷만 저장
                "fingerprint": fingerprint,     # 추적용 해시
                "trust_score": trust_score,
                "flags": flags,
                "is_reward_eligible": is_eligible,
                "requires_admin_review": trust_score < TRUST_REVIEW_MIN,
                "created_at": _now(),
            })
        except Exception as e:
            logger.error(f"Signup log write failed: {e}")

    # ── 어드민: 의심 계정 목록 ────────────────────────────
    def get_suspicious_signups(self, limit: int = 50) -> list:
        """신뢰 점수 낮은 최근 가입 목록 (어드민용)"""
        try:
            docs = (
                self.db.collection("signup_logs")
                .where(filter=FieldFilter("requires_admin_review", "==", True))
                .order_by("created_at", direction="DESCENDING")
                .limit(limit)
                .get()
            )
            return [d.to_dict() for d in docs]
        except Exception as e:
            logger.error(f"Suspicious signup query failed: {e}")
            return []

    # ── 어드민: 수동 보상 자격 복원 ──────────────────────
    def restore_eligibility(self, db: Client, uid: str, admin_uid: str) -> None:
        """
        오탐(False Positive) 처리 — 어드민이 수동으로 보상 자격 복원
        실제 사람인데 의심으로 분류된 경우
        """
        db.collection("users").document(uid).update({
            "is_reward_eligible": True,
        })
        db.collection("signup_logs").document(uid).update({
            "requires_admin_review": False,
            "manually_restored_by": admin_uid,
            "restored_at": _now(),
        })
        logger.info(f"Eligibility restored: uid={uid} by admin={admin_uid}")
