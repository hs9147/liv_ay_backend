"""
유저 서비스
- 회원가입, 탈퇴, 프로필 조회
- 탈퇴 보류 24시간 처리
- 기기/전화번호 첫 계정 판별 (보상 지급 자격)
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import logging
import uuid

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter
from firebase_admin import auth

from app.core.errors import AppError, AppPermissionError
from app.shared.adult_verification import get_provider, is_adult
from app.shared.credit_engine import CreditEngine, gem_lots_after

logger = logging.getLogger(__name__)


def _get_request_ip() -> str:
    return "unknown"

WITHDRAW_HOLD_HOURS = 24
ADULT_VERIFY_METHODS = {"pass", "card"}


class NicknameTakenError(AppError):
    """이미 사용 중인 닉네임"""


class AgeRestrictionError(ValueError):
    """만 14세 미만 가입 시도"""


MIN_SIGNUP_AGE = 14


def _calc_age(birth_date: str, now: datetime) -> int:
    born = datetime.strptime(birth_date, "%Y-%m-%d")
    age = now.year - born.year
    if (now.month, now.day) < (born.month, born.day):
        age -= 1
    return age


def _now() -> datetime:
    return datetime.now(timezone.utc)


class UserService:
    def __init__(self, db: Client):
        self.db = db

    def _user_ref(self, uid: str):
        return self.db.collection("users").document(uid)

    # ── 첫 계정 판별 ──────────────────────────────────────────
    UNKNOWN_DEVICE = "unknown_device"  # iOS ATT 거부/Android 권한 거부 시 프론트 더미값

    def _is_first_account_by_device(self, device_id: str) -> bool:
        """
        해당 기기로 생성된 첫 번째 계정인지 확인
        - unknown_device: 가입은 허용, 보상 자격만 미부여
        """
        if not device_id or device_id == self.UNKNOWN_DEVICE:
            return False
        docs = (
            self.db.collection("users")
            .where(filter=FieldFilter("device_id", "==", device_id))
            .where(filter=FieldFilter("is_withdrawn", "==", False))
            .limit(1)
            .get()
        )
        return len(docs) == 0

    def _is_first_account_by_phone(self, phone_number: str) -> bool:
        """해당 전화번호로 생성된 첫 번째 계정인지 확인"""
        if not phone_number:
            return False
        docs = (
            self.db.collection("users")
            .where(filter=FieldFilter("phone_number", "==", phone_number))
            .where(filter=FieldFilter("is_withdrawn", "==", False))
            .limit(1)
            .get()
        )
        return len(docs) == 0  # 기존 계정 없으면 첫 계정

    # ── 닉네임 중복 확인 ────────────────────────────────────
    def _nickname_taken(self, nickname: str, exclude_uid: Optional[str] = None) -> bool:
        """다른 사용자가 이미 사용 중인 닉네임인지 확인"""
        docs = (
            self.db.collection("users")
            .where(filter=FieldFilter("nickname", "==", nickname))
            .where(filter=FieldFilter("is_withdrawn", "==", False))
            .limit(2)
            .get()
        )
        return any(doc.id != exclude_uid for doc in docs)

    def is_reward_eligible(self, uid: str) -> bool:
        """
        출석 외 보상 지급 자격 확인
        - 전화번호 인증 시점에 판별
        - 해당 기기 OR 전화번호로 첫 번째 계정이면 자격 있음
        """
        data = self._user_ref(uid).get().to_dict() or {}
        phone = data.get("phone_number")
        device = data.get("device_id")

        by_phone = self._is_first_account_by_phone(phone) if phone else False
        by_device = self._is_first_account_by_device(device) if device else False

        return by_phone or by_device

    # ── 회원가입 ──────────────────────────────────────────
    def create_user_profile(
        self,
        uid: str,
        email: Optional[str],
        nickname: str,
        device_id: Optional[str] = None,
        signup_ip: Optional[str] = None,
        sign_in_provider: Optional[str] = None,
        device_locale: Optional[str] = None,
        birth_date: Optional[str] = None,
    ) -> dict:
        """
        Firebase Auth 가입 후 Firestore 프로필 생성
        - TrustScoreService로 어비징 신뢰 점수 산출
        - 점수 낮으면 is_reward_eligible=False 강제 (보상 차단)
        - 가입 자체는 항상 허용 (단, 만 14세 미만은 AgeRestrictionError)
        - 프로필이 이미 존재하면 멱등 처리 (Google/Apple 재로그인 대응)
        """
        user_ref = self._user_ref(uid)

        existing = user_ref.get()
        if existing.exists:
            return existing.to_dict()

        if self._nickname_taken(nickname):
            raise NicknameTakenError("NICKNAME_ALREADY_TAKEN")

        if birth_date and _calc_age(birth_date, _now()) < MIN_SIGNUP_AGE:
            raise AgeRestrictionError("Users under 14 cannot sign up.")

        # 신뢰 점수 산출 (가입 허용 여부와 무관, 보상 자격만 결정)
        from app.domains.trust.services.trust_score_service import TrustScoreService
        trust_svc = TrustScoreService(self.db)
        trust_result = trust_svc.evaluate(
            uid=uid,
            device_id=device_id,
            signup_ip=signup_ip,
        )
        initial_eligible = trust_result["is_reward_eligible"]

        # device_locale → BCP-47 prefix → app language code (ko/en/ja/zh)
        _LOCALE_MAP = {"ko": "ko", "ja": "ja", "zh": "zh"}
        _locale_prefix = (device_locale or "").split("-")[0].split("_")[0].lower()
        default_lang = _LOCALE_MAP.get(_locale_prefix, "en") if _locale_prefix else "ko"

        # 익명(테스트/심사용) 계정은 결제 흐름 확인용으로 코인/젬을 지급한다.
        is_test_account = sign_in_provider == "anonymous"

        now = _now()
        profile = {
            "uid": uid,
            "email": email,
            "nickname": nickname,
            "device_id": device_id,
            "sign_in_provider": sign_in_provider,
            "birth_date": birth_date,
            "phone_number": None,
            "is_reward_eligible": initial_eligible,  # 신뢰 점수 기반 초기값
            "trust_score": trust_result["trust_score"],
            "trust_flags": trust_result["flags"],
            "credits": {"coin": 100, "gem": 10, "ad_no_expiry": None}
            if is_test_account
            else {"coin": 0, "gem": 0, "ad_no_expiry": None},
            "subscription": {
                "plan": "free",
                "started_at": None,
                "expires_at": None,
                "next_gem_grant": None,
            },
            "creator_grade": {
                "grade": "player",  # 기본 등급
                "updated_at": None
            },
            "reward_flags": {
                "phone_verified": False,
                "first_content_posted": False,
            },
            "daily_status": {
                "last_daily_coin": None,
                "ad_watch_count": 0,
                "last_ad_watch_date": None,
            },
            "is_admin": False,
            "is_adult_verified": False,
            "is_phone_verified": False,
            "nsfw_enabled": False,
            "ui_language": default_lang,
            "game_language": default_lang,
            "notifications_enabled": False,
            "withdraw_requested_at": None,
            "is_withdrawn": False,
            "created_at": now,
            "updated_at": now,
        }

        user_ref.set(profile)
        logger.info(f"User profile created: {uid}")
        return profile

    def update_language(self, uid: str, ui_language: Optional[str], game_language: Optional[str]) -> None:
        valid = {"ko", "en", "ja", "zh"}
        update: dict = {}
        if ui_language is not None:
            if ui_language not in valid:
                raise AppError("INVALID_LANGUAGE_CODE", language=ui_language)
            update["ui_language"] = ui_language
        if game_language is not None:
            if game_language not in valid:
                raise AppError("INVALID_LANGUAGE_CODE", language=game_language)
            update["game_language"] = game_language
        if not update:
            return
        self._user_ref(uid).update(update)

    # ── 프로필 조회 ─────────────────────────────────────────
    def get_user_profile(self, uid: str) -> dict:
        doc = self._user_ref(uid).get()
        if not doc.exists:
            raise AppError("USER_NOT_FOUND")
        data = doc.to_dict()
        if data.get("is_withdrawn"):
            raise AppError("WITHDRAWN_USER")
        return data

    def get_user_public(self, uid: str) -> dict:
        """외부 노출용 (민감정보 제외)"""
        # 프로필을 읽기 전에 Pro 구독자에게 밀린 일일 보석을 지급한다.
        CreditEngine(self.db).grant_pro_daily_gem(uid)

        data = self.get_user_profile(uid)
        credits = data.get("credits", {}) or {}
        sub = data.get("subscription", {}) or {}
        grade = data.get("creator_grade", {}) or {}
        daily = data.get("daily_status", {}) or {}
        ad_no_expiry = credits.get("ad_no_expiry")
        # 만료된 보석은 화면에 남기지 않는다.
        # (저장된 잔액 자체는 다음 지급/차감이 지나갈 때 정리된다)
        _, gem_balance = gem_lots_after(
            credits.get("gem_lots"), credits.get("gem", 0), 0, datetime.now(timezone.utc),
        )

        # 90점 달성 여부 플래그 조회 및 Lazy Migration 적용
        reward_flags = data.get("reward_flags", {}) or {}
        has_achieved_90_score = reward_flags.get("has_achieved_90_score")
        if has_achieved_90_score is None:
            # 기존 유저들을 위해 1회 쿼리 수행 후 캐싱 기록 (Lazy Migration)
            contents_ref = self.db.collection("contents_private")
            query = contents_ref.where(filter=FieldFilter("author_uid", "==", uid))\
                                .where(filter=FieldFilter("viral_reward_granted", "==", True))\
                                .limit(1).get()
            has_achieved_90_score = len(query) > 0
            
            # DB의 유저 문서에 저장하여 다음 조회부터는 쿼리를 생략하도록 캐싱
            self._user_ref(uid).update({"reward_flags.has_achieved_90_score": has_achieved_90_score})

        return {
            "uid": data["uid"],
            "nickname": data.get("nickname"),
            "subscription_plan": sub.get("plan", "free"),
            "subscription_expires_at": sub.get("expires_at").isoformat()
                if isinstance(sub.get("expires_at"), datetime) else None,
            "creator_grade": grade.get("grade", "player"),
            "coin": credits.get("coin", 0),
            "gem": gem_balance,
            "next_gem_grant": sub.get("next_gem_grant").isoformat()
                if isinstance(sub.get("next_gem_grant"), datetime) else None,
            "ad_no_expiry": ad_no_expiry.isoformat()
                if isinstance(ad_no_expiry, datetime) else None,
            "ad_watch_count": daily.get("ad_watch_count", 0),
            "is_adult_verified": data.get("is_adult_verified", False),
            "is_phone_verified": data.get("is_phone_verified", False),
            "nsfw_enabled": data.get("nsfw_enabled", False),
            "ui_language": data.get("ui_language", "ko"),
            "game_language": data.get("game_language", "ko"),
            "is_reward_eligible": data.get("is_reward_eligible", False),
            "first_content_posted": reward_flags.get("first_content_posted", False),
            "withdraw_requested_at": data.get("withdraw_requested_at").isoformat()
                if isinstance(data.get("withdraw_requested_at"), datetime) else None,
            "nickname_changed_at": data.get("nickname_changed_at").isoformat()
                if isinstance(data.get("nickname_changed_at"), datetime) else None,
            "notifications_enabled": data.get("notifications_enabled", False),
            "preferred_category": data.get("preferred_category", "all"),
            "preferred_play_mode": data.get("preferred_play_mode", "all"),
            "last_attendance_at": daily.get("last_daily_coin").isoformat()
                if isinstance(daily.get("last_daily_coin"), datetime) else None,
            "has_achieved_90_score": has_achieved_90_score,
            "blocked_uids": data.get("blocked_uids", []),
            "blocked_content_ids": data.get("blocked_content_ids", []),
        }

    # ── 전화번호 정규화 ───────────────────────────────────
    @staticmethod
    def normalize_phone(phone: str) -> str:
        """
        전화번호 E.164 정규화
        - "+821012345678" → "+821012345678" (그대로)
        - "01012345678"   → "+821012345678" (한국 번호 자동 변환)
        - 공백/하이피 제거
        규칙: DB는 항상 E.164(+국가코드) 형식으로 저장
        → 010 vs +8210 중복 가입 방지
        """
        phone = phone.strip().replace("-", "").replace(" ", "")
        if phone.startswith("+"):
            return phone  # 이미 E.164
        if phone.startswith("010") or phone.startswith("011"):
            return "+82" + phone[1:]   # 0 제거 후 +82 추가
        if phone.startswith("82"):
            return "+" + phone
        return phone  # 알 수 없는 포맷은 그대로 저장

    # ── 전화번호 등록 + 보상 자격 확정 ─────────────────────
    def register_phone(self, uid: str, phone_number: str) -> bool:
        """
        Firebase Phone Auth 완료 후 전화번호 저장.
        phone_number는 Firebase 토큰에서 추출한 검증된 번호.
        - E.164 정규화 후 저장 (중복 가입 방지)
        - 반환값: 보상 지급 자격 여부 (True면 보상 지급 진행)
        """
        # E.164 정규화
        normalized = self.normalize_phone(phone_number)

        user_ref = self._user_ref(uid)
        data = user_ref.get().to_dict() or {}

        if data.get("phone_number"):
            raise AppError("PHONE_NUMBER_ALREADY_USED")

        # 전화번호 저장 전에 판별 (저장 후에는 본인도 카운트되므로)
        by_phone = self._is_first_account_by_phone(normalized)
        by_device = self._is_first_account_by_device(data.get("device_id"))
        first_account = by_phone or by_device

        # 신뢰 점수도 함께 검사 — 둘 다 통과해야 보상 자격
        current_eligible = data.get("is_reward_eligible", False)
        eligible = first_account and current_eligible

        user_ref.update({
            "phone_number": normalized,
            "is_phone_verified": True,
            "is_reward_eligible": eligible,
            "updated_at": _now(),
        })

        logger.info(
            f"Phone registered: {uid}, "
            f"first_account={first_account}, "
            f"trust_ok={current_eligible}, "
            f"final_eligible={eligible}"
        )
        return eligible

    # ── 니네임 변경 ─────────────────────────────────────────
    def update_nickname(self, uid: str, new_nickname: str) -> dict:
        """닉네임 변경 (30일 1회 제한, 2~20자)"""
        nickname = new_nickname.strip()
        if len(nickname) < 2 or len(nickname) > 20:
            raise AppError("NICKNAME_LENGTH_INVALID", min_length=2, max_length=20)

        user_ref = self._user_ref(uid)
        data = user_ref.get().to_dict() or {}

        if nickname == data.get("nickname"):
            raise AppError("NICKNAME_SAME_AS_CURRENT")

        if self._nickname_taken(nickname, exclude_uid=uid):
            raise NicknameTakenError("NICKNAME_ALREADY_TAKEN")

        last_changed = data.get("nickname_changed_at")
        if last_changed and isinstance(last_changed, datetime):
            if (_now() - last_changed) < timedelta(days=30):
                days_left = 30 - (_now() - last_changed).days
                raise AppError("NICKNAME_CHANGE_COOLDOWN", days_left=days_left)

        user_ref.update({
            "nickname": nickname,
            "nickname_changed_at": _now(),
            "updated_at": _now(),
        })
        logger.info(f"Nickname updated: {uid} → {nickname}")
        return {"message": "닉네임이 변경되었습니다.", "nickname": nickname}

    # ── 성인 인증 ───────────────────────────────────────────
    def _mark_adult_verified(self, uid: str, birth_date, identity_key: Optional[str]) -> None:
        """성인 인증 완료 표시. 인증 근거를 함께 남긴다.

        내부 전용이다. 외부에서 직접 부를 수 있으면 그 자체가 우회 경로가 된다."""
        payload = {
            "is_adult_verified": True,
            "adult_verified_at": _now(),
            # 나이는 해가 바뀌면 달라진다. 판정 결과가 아니라 판정 근거를 남겨야
            # 나중에 재검증하거나 기준이 바뀌었을 때 다시 계산할 수 있다.
            "adult_birth_date": birth_date.isoformat(),
            "updated_at": _now(),
        }
        if identity_key:
            payload["adult_identity_key"] = identity_key
        self._user_ref(uid).update(payload)
        logger.info("Adult verified", extra={"uid": uid})

    def start_adult_verification(self, uid: str, method: str) -> dict:
        """성인 인증 세션을 열고 사용자가 이동할 URL을 발급한다."""
        if method not in ADULT_VERIFY_METHODS:
            raise AppError("UNSUPPORTED_AUTH_METHOD")
        provider = get_provider()
        if provider is None:
            # 제공사 미연동은 "성인임이 확인되지 않은" 상태이지 통과가 아니다.
            raise AppError("ADULT_VERIFICATION_UNAVAILABLE")

        verification_id = str(uuid.uuid4())
        now = _now()
        self.db.collection("adultVerifications").document(verification_id).set({
            "verification_id": verification_id,
            "uid": uid,
            "method": method,
            "status": "pending",
            "created_at": now,
            "updated_at": now,
        })
        return {
            "verification_id": verification_id,
            "method": method,
            "verification_url": provider.start(uid, verification_id, method),
        }

    def confirm_adult_verification(self, uid: str, verification_id: str, method: str) -> dict:
        """인증 결과를 제공사에 되물어 확정하고 성인 여부를 판정한다.

        클라이언트가 보낸 값은 어느 것도 결과의 근거가 되지 않는다. 세션의
        소유자·method만 대조하고, 생년월일은 제공사 조회로 받아 서버가 나이를
        계산한다."""
        provider = get_provider()
        if provider is None:
            raise AppError("ADULT_VERIFICATION_UNAVAILABLE")

        ref = self.db.collection("adultVerifications").document(verification_id)
        doc = ref.get()
        if not doc.exists:
            raise AppError("VERIFICATION_REQUEST_NOT_FOUND")

        data = doc.to_dict() or {}
        if data.get("uid") != uid:
            raise AppPermissionError("VERIFICATION_REQUEST_NOT_YOURS")
        if data.get("method") != method:
            raise AppError("AUTH_METHOD_MISMATCH")
        if data.get("status") == "consumed":
            raise AppError("VERIFICATION_ALREADY_USED")

        result = provider.fetch_result(verification_id)
        if result is None:
            raise AppError("VERIFICATION_NOT_COMPLETE")
        if not is_adult(result.birth_date):
            ref.update({"status": "rejected_minor", "updated_at": _now()})
            raise AppPermissionError("ADULT_VERIFICATION_UNDERAGE")

        # 세션을 소모 처리해 같은 인증 결과를 재사용하지 못하게 한다.
        ref.update({"status": "consumed", "updated_at": _now()})
        self._mark_adult_verified(uid, result.birth_date, result.identity_key)
        return {"is_adult_verified": True}

    def handle_adult_verification_callback(self, verification_id: str, status: str) -> None:
        """제공사 콜백을 받아 세션에 '결과가 나왔다'는 사실만 기록한다.

        콜백 본문의 status를 인증 성공으로 취급하지 않는다. 성인 여부는
        confirm_adult_verification이 제공사에 되물어 확정한다 — 콜백만으로
        플래그가 서면 콜백 위조가 곧 성인 인증 통과가 된다."""
        if status not in ("verified", "failed"):
            raise AppError("INVALID_STATUS")

        ref = self.db.collection("adultVerifications").document(verification_id)
        doc = ref.get()
        if not doc.exists:
            raise AppError("VERIFICATION_REQUEST_NOT_FOUND")
        if (doc.to_dict() or {}).get("status") == "consumed":
            return  # 이미 확정된 세션은 콜백 재전송으로 되돌리지 않는다

        ref.update({"status": status, "updated_at": _now()})
        logger.info(
            "Adult verification callback",
            extra={"verificationId": verification_id, "callbackStatus": status},
        )

    # ── 탈퇴 요청 ───────────────────────────────────────────
    def request_withdraw(self, uid: str) -> dict:
        """탈퇴 요청 → 24시간 보류"""
        user_ref = self._user_ref(uid)
        data = user_ref.get().to_dict() or {}

        if data.get("is_withdrawn"):
            raise AppError("ALREADY_WITHDRAWN")
        if data.get("withdraw_requested_at"):
            raise AppError("WITHDRAW_ALREADY_REQUESTED")

        now = _now()
        scheduled_at = now + timedelta(hours=WITHDRAW_HOLD_HOURS)
        user_ref.update({"withdraw_requested_at": now, "updated_at": now})

        logger.info(f"Withdraw requested: {uid}, scheduled at {scheduled_at}")
        return {
            "message": f"탈퇴가 요청되었습니다. {WITHDRAW_HOLD_HOURS}시간 후 계정이 삭제됩니다.",
            "scheduled_deletion_at": scheduled_at.isoformat(),
        }

    def cancel_withdraw(self, uid: str) -> dict:
        """탈퇴 취소 (24시간 이내)"""
        user_ref = self._user_ref(uid)
        data = user_ref.get().to_dict() or {}

        requested_at = data.get("withdraw_requested_at")
        if not requested_at:
            raise AppError("NO_WITHDRAW_REQUEST")
        if isinstance(requested_at, datetime):
            if (_now() - requested_at) > timedelta(hours=WITHDRAW_HOLD_HOURS):
                raise AppError("WITHDRAW_HOLD_EXPIRED")

        user_ref.update({"withdraw_requested_at": None, "updated_at": _now()})
        logger.info(f"Withdraw cancelled: {uid}")
        return {"message": "탈퇴 요청이 취소되었습니다."}

    def execute_withdraw(self, uid: str) -> None:
        """실제 계정 삭제 (배치/Cloud Scheduler 호출용)"""
        user_ref = self._user_ref(uid)
        data = user_ref.get().to_dict() or {}

        requested_at = data.get("withdraw_requested_at")
        if not requested_at:
            raise AppError("NO_WITHDRAW_REQUEST")
        if isinstance(requested_at, datetime):
            if (_now() - requested_at) < timedelta(hours=WITHDRAW_HOLD_HOURS):
                raise AppError("WITHDRAW_HOLD_NOT_EXPIRED")

        # 개인정보 익명화
        #
        # `studio_purge_requested_at`은 **표식이다.** 이 사람의 Studio 데이터(노드,
        # 씬 산문, 번역문, 임베딩, 생성 이미지)를 지우라는 뜻이고, 실제 삭제는
        # studio-api가 이 표식을 읽어서 한다(`studio/services/purge_service`).
        # 여기서 직접 지울 수 없다: 이 모듈은 shared라 domains를 import할 수 없고
        # (.importlinter 계약 2), studio는 별개 배포 단위이며, 서비스 간 동기 HTTP도
        # 분산 체제 규칙이 막는다. 공유 데이터 계층에 쓰고 소비 측이 읽는 것이
        # 그 규칙이 남겨 둔 길이다.
        user_ref.update({
            "is_withdrawn": True,
            "email": None,
            "nickname": "탈퇴한 사용자",
            "phone_number": None,
            "device_id": None,
            "studio_purge_requested_at": _now(),
            "updated_at": _now(),
        })
        try:
            auth.update_user(uid, disabled=True)
        except Exception as e:
            logger.error(f"Firebase Auth disable failed for {uid}: {e}")

        logger.info(f"User withdrawn: {uid}")
