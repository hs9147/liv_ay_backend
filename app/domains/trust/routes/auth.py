import logging
import re

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from app.domains.content.services.content_service import check_and_upgrade_creator_grade
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.shared.user_service import UserService, NicknameTakenError, AgeRestrictionError
from app.shared.credit_engine import CreditEngine
from app.domains.trust.services.email_verify_service import (
    EmailVerifyService, RateLimitError, CodeInvalidError, CodeExpiredError, AttemptsExceededError,
)
from app.models.transaction import TransactionType, CurrencyType
from app.shared.adult_verification import get_provider as get_adult_verification_provider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


async def _assert_nickname_allowed(uid: str, nickname: str) -> None:
    """닉네임 모더레이션 — 차단 시 400. 판정 실패는 통과(fail-open)."""
    from app.shared.moderation_service import check_text
    try:
        db = get_db()
    except Exception:
        return  # DB 미초기화(테스트 등) — 판정 불가 시 통과
    mod = await check_text(db, uid, "name", nickname)
    if not mod.allowed:
        raise HTTPException(status_code=400, detail={"code": "NAME_MODERATION_BLOCKED", "params": {}})


class RegisterRequest(BaseModel):
    nickname: str
    device_id: Optional[str] = None
    device_locale: Optional[str] = None
    birth_date: Optional[str] = None


class NicknameUpdateRequest(BaseModel):
    nickname: str


class FCMTokenRequest(BaseModel):
    token: str


class NsfwFilterRequest(BaseModel):
    enabled: bool


class LanguageUpdateRequest(BaseModel):
    ui_language: Optional[str] = None
    game_language: Optional[str] = None


class AdultVerifyStartRequest(BaseModel):
    method: str  # "pass" | "card"


class AdultVerifyConfirmRequest(BaseModel):
    verification_id: str
    method: str  # "pass" | "card"


class AdultVerifyCallbackRequest(BaseModel):
    verification_id: str
    status: str  # "verified" | "failed"


class EmailVerifySendRequest(BaseModel):
    email: str
    language: Optional[str] = "ko"


class EmailVerifyConfirmRequest(BaseModel):
    email: str
    code: str


def get_user_service() -> UserService:
    return UserService(get_db())

def get_email_verify_service() -> EmailVerifyService:
    return EmailVerifyService(get_db())

def get_credit_engine() -> CreditEngine:
    return CreditEngine(get_db())


@router.post("/register")
async def register(
    request: Request,
    body: RegisterRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Firebase Auth 가입 후 Firestore 프로필 생성 (멱등).
    - Google/Apple 재로그인 시 기존 프로필 반환 (409 없음)
    - X-Forwarded-For (Cloud Run) 또는 client.host로 IP 추출
    - TrustScoreService로 어비징 신뢰 점수 산출
    - 가입은 항상 허용, 보상 자격만 점수에 따라 결정
    """
    forwarded = request.headers.get("X-Forwarded-For")
    signup_ip = forwarded.split(",")[0].strip() if forwarded else (
        request.client.host if request.client else None
    )

    await _assert_nickname_allowed(current_user.uid, body.nickname)

    svc = get_user_service()
    try:
        profile = svc.create_user_profile(
            uid=current_user.uid,
            email=current_user.email,
            nickname=body.nickname,
            device_id=body.device_id,
            signup_ip=signup_ip,
            sign_in_provider=current_user.sign_in_provider,
            device_locale=body.device_locale,
            birth_date=body.birth_date,
        )
    except NicknameTakenError as e:
        raise HTTPException(status_code=409, detail=error_detail(e))
    except AgeRestrictionError:
        raise HTTPException(status_code=409, detail={"code": "AGE_RESTRICTION", "params": {}})
    credits = profile.get("credits", {}) or {}
    return {
        "uid": profile["uid"],
        "nickname": profile.get("nickname", ""),
        "coin": credits.get("coin", 0),
        "gem": credits.get("gem", 0),
    }


@router.get("/me")
async def get_me(
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """내 프로필 조회"""
    svc = get_user_service()
    try:
        result = svc.get_user_public(current_user.uid)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))
    background_tasks.add_task(check_and_upgrade_creator_grade, current_user.uid, get_db())
    return result


@router.post("/phone-verify")
async def phone_verify(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Firebase Phone Auth 완료 처리.
    클라이언트가 Firebase SDK로 OTP 인증 후 전화번호를 계정에 연결(linkWithPhoneNumber)하고
    토큰을 갱신(getIdToken(true))한 뒤 이 엔드포인트를 호출합니다.
    전화번호는 Firebase 토큰 claim에서 추출하며, 별도 바디 불필요.

    - 기기/전화번호 첫 계정이면 보석 5개 지급
    - 중복 계정이면 인증만 처리, 보석 미지급
    """
    if not current_user.phone_number:
        raise HTTPException(status_code=400, detail={"code": "PHONE_NUMBER_MISSING", "params": {}})

    svc = get_user_service()
    credit = get_credit_engine()

    try:
        eligible = svc.register_phone(current_user.uid, current_user.phone_number)
    except ValueError:
        raise HTTPException(status_code=409, detail={"code": "PHONE_NUMBER_ALREADY_USED", "params": {}})

    if eligible:
        try:
            result = credit.grant_phone_verify_reward(current_user.uid)
            return {"reward_granted": True, "gem_balance": result["balance_after"]}
        except ValueError:
            pass

    db = get_db()
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    gem_balance = (user_data.get("credits") or {}).get("gem", 0)
    return {"reward_granted": False, "gem_balance": gem_balance}


@router.post("/daily-coin")
async def claim_daily_coin(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """매일 20코인 (모든 계정, 1회/일, 자정에 초기화)"""
    credit = get_credit_engine()
    try:
        result = credit.grant_daily_coin(current_user.uid)
        return {
            "message": f"{result['amount']}코인이 지급되었습니다.",
            "coin_balance": result["balance_after"],
        }
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))


@router.post("/play-mission")
async def claim_play_mission_coin(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """일일 플레이 미션 보상 10코인 (모든 계정, 하루 5턴 플레이 후 수령, 자정에 초기화)"""
    credit = get_credit_engine()
    try:
        result = credit.grant_play_mission_coin(current_user.uid)
        return {
            "message": f"{result['amount']}코인이 지급되었습니다.",
            "coin_balance": result["balance_after"],
        }
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))


def _reward_fields(mission: dict, amount_override: int | None = None) -> dict:
    """카탈로그 reward 정의를 응답 필드(reward_coin | reward_gem)로 변환."""
    reward = mission["reward"]
    amount = amount_override if amount_override is not None else reward["amount"]
    key = "reward_gem" if reward["currency"] == "gem" else "reward_coin"
    return {key: amount}


@router.get("/missions")
async def get_missions(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """미션 목록과 진행/수령 상태. 미션 구성은 missions.json 카탈로그가 정의한다.

    - daily: KST 자정 리셋. 출석은 /auth/daily-coin, 플레이는 /auth/play-mission으로 수령.
    - tutorial: 기능별 첫 사용 미션. 완료 후 /auth/missions/{id}/claim 으로 수령.
    - achievement: 이벤트 시점 자동 지급 — 상태만 노출."""
    from app.shared.credit_engine import _kst_midnight_passed, _today_str
    from app.shared.mission_catalog import load_catalog

    catalog = load_catalog()
    db = get_db()
    data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    daily = data.get("daily_status", {})
    flags = data.get("reward_flags", {})
    tutorial = data.get("tutorial_status") or {}
    today = _today_str()

    last_coin = daily.get("last_daily_coin")
    attendance_done = isinstance(last_coin, datetime) and not _kst_midnight_passed(last_coin)
    is_pro = (data.get("subscription") or {}).get("plan") == "pro"
    play_turns = daily.get("play_turns", 0) if daily.get("play_date") == today else 0
    ad_count = daily.get("ad_watch_count", 0) if daily.get("last_ad_watch_date") == today else 0

    # 미션별 상태 결정 로직 — 진행도(progress)와 수령 여부(claimed)
    daily_state = {
        "attendance": lambda m: {
            **_reward_fields(m, m["pro_amount"] if is_pro else None),
            "progress": 1 if attendance_done else 0,
            "claimed": attendance_done,
        },
        "play_turns": lambda m: {
            **_reward_fields(m),
            "progress": min(play_turns, m["target"]),
            "claimed": daily.get("last_play_mission_date") == today,
        },
        # 광고는 회당 지급이므로 reward_coin은 1회 시청 보상이다.
        "ad_watch": lambda m: {
            **_reward_fields(m),
            "progress": min(ad_count, m["target"]),
            "claimed": ad_count >= m["target"],
        },
    }
    achievement_claimed = {
        "first_content": flags.get("first_content_posted", False),
        "viral_90": bool(flags.get("has_achieved_90_score")),
        "phone_verify": flags.get("phone_verified", False),
    }

    return {
        "daily": [
            {"id": m["id"], "target": m["target"], **daily_state[m["id"]](m)}
            for m in catalog["daily"]
        ],
        "tutorial": [
            {
                "id": m["id"],
                **_reward_fields(m),
                "achieved": bool(tutorial.get(m["id"])),
                "claimed": bool(tutorial.get(f"{m['id']}_claimed")),
            }
            for m in catalog["tutorial"]
        ],
        "achievement": [
            {"id": m["id"], **_reward_fields(m), "claimed": achievement_claimed[m["id"]]}
            for m in catalog["achievement"]
        ],
        "is_reward_eligible": data.get("is_reward_eligible", False),
    }


@router.post("/missions/{mission_id}/claim")
async def claim_tutorial_mission(
    mission_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """튜토리얼 미션 보상 수령 (계정당 1회, 완료 기록 필요, 첫 계정만)"""
    from app.shared.mission_catalog import tutorial_mission

    mission = tutorial_mission(mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="MISSION_NOT_FOUND")

    credit = get_credit_engine()
    try:
        result = credit.grant_tutorial_reward(
            current_user.uid, mission_id,
            currency=mission["reward"]["currency"],
            amount=mission["reward"]["amount"],
        )
        balance_key = "gem_balance" if result["currency"] == "gem" else "coin_balance"
        return {
            "message": "보상이 지급되었습니다.",
            balance_key: result["balance_after"],
        }
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))


@router.post("/ad-watch")
async def claim_ad_coin(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """광고 시청 10코인 (모든 계정, 하루 3회, 자정에 초기화)"""
    credit = get_credit_engine()
    try:
        result = credit.grant_ad_coin(current_user.uid)
        return {
            "message": f"{result['amount']}코인이 지급되었습니다.",
            "coin_balance": result["balance_after"],
        }
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))


@router.post("/gem-to-coin")
async def exchange_gem_to_coin(
    gem_amount: int,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """보석 → 코인 교환 (1보석 = 50코인)"""
    if gem_amount < 1:
        raise HTTPException(status_code=400, detail="gem_amount must be >= 1")
    credit = get_credit_engine()
    try:
        result = credit.gem_to_coin(current_user.uid, gem_amount)
        return {"coin_balance": result["coin_balance"], "gem_balance": result["gem_balance"]}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.patch("/nickname")
async def update_nickname(
    body: NicknameUpdateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """닉네임 변경 (2~20자, 30일 1회)"""
    await _assert_nickname_allowed(current_user.uid, body.nickname)
    svc = get_user_service()
    try:
        return svc.update_nickname(current_user.uid, body.nickname)
    except NicknameTakenError as e:
        raise HTTPException(status_code=409, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))


@router.post("/adult-verify/start")
async def start_adult_verify(
    body: AdultVerifyStartRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    PASS/카드 성인 인증 시작
    - method(pass|card)에 따른 인증 세션을 생성하고 verification_url을 발급한다.
    - 실제 PASS/PG 제공사 연동 전까지는 placeholder URL을 반환하는 Mock 구현이다.
    """
    svc = get_user_service()
    try:
        return svc.start_adult_verification(current_user.uid, body.method)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/adult-verify")
async def adult_verify(
    body: AdultVerifyConfirmRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    성인 인증 완료 처리 — 외부 인증 SDK를 마친 뒤 앱이 호출한다.

    본문의 어떤 값도 인증 성공의 근거가 되지 않는다. verification_id는 세션
    소유자 대조에만 쓰고, 생년월일은 서버가 제공사에 되물어 받아 나이를
    직접 계산한다.
    """
    svc = get_user_service()
    try:
        result = svc.confirm_adult_verification(
            current_user.uid, body.verification_id, body.method,
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        status = 501 if getattr(e, "code", None) == "ADULT_VERIFICATION_UNAVAILABLE" else 400
        raise HTTPException(status_code=status, detail=error_detail(e))
    return {"message": "성인 인증이 완료되었습니다.", **result}


@router.post("/adult-verify/callback")
async def adult_verify_callback(request: Request):
    """
    본인확인 제공사 콜백/웹훅 수신 — 서명을 검증한 뒤 결과 도착 사실만 기록한다.

    이 엔드포인트는 유저 인증을 걸 수 없다(제공사가 호출한다). 대신 제공사
    서명으로 발신자를 확인한다. 서명 검증 없이 열어 두면 verification_id만
    아는 외부인이 status="verified"를 밀어넣어 성인 인증을 통과시킬 수 있다.

    콜백이 성인 여부를 결정하지는 않는다 — 확정은 /adult-verify가 제공사에
    되물어 처리한다.
    """
    provider = get_adult_verification_provider()
    if provider is None:
        raise HTTPException(
            status_code=501,
            detail={"code": "ADULT_VERIFICATION_UNAVAILABLE", "params": {}},
        )

    raw = await request.body()
    if not provider.verify_callback_signature(raw, dict(request.headers)):
        logger.warning("Adult verification callback signature rejected")
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_CALLBACK_SIGNATURE", "params": {}},
        )

    try:
        body = AdultVerifyCallbackRequest.model_validate_json(raw)
    except Exception:
        raise HTTPException(status_code=400, detail={"code": "INVALID_CALLBACK_BODY", "params": {}})

    svc = get_user_service()
    try:
        svc.handle_adult_verification_callback(body.verification_id, body.status)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    return {"message": "콜백이 처리되었습니다."}


@router.post("/nsfw-filter")
async def set_nsfw_filter(
    body: NsfwFilterRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """NSFW 콘텐츠 표시 여부 설정 (성인 인증 완료 유저만)"""
    db = get_db()
    data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    if not data.get("is_adult_verified", False):
        raise HTTPException(status_code=403, detail={"code": "ADULT_VERIFICATION_REQUIRED", "params": {}})
    db.collection("users").document(current_user.uid).update({
        "nsfw_enabled": body.enabled,
        "updated_at": datetime.now(timezone.utc),
    })
    return {"message": "설정이 변경되었습니다.", "nsfw_enabled": body.enabled}


@router.patch("/language")
async def update_language(
    body: LanguageUpdateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """UI 언어 및 게임 내 언어 설정 (ko / en / ja / zh)"""
    if body.ui_language is None and body.game_language is None:
        raise HTTPException(status_code=400, detail={"code": "LANGUAGE_SETTING_REQUIRED", "params": {}})
    svc = get_user_service()
    try:
        svc.update_language(current_user.uid, body.ui_language, body.game_language)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    result: dict = {"message": "언어 설정이 변경되었습니다."}
    if body.ui_language is not None:
        result["ui_language"] = body.ui_language
    if body.game_language is not None:
        result["game_language"] = body.game_language
    return result


@router.post("/fcm-token")
async def register_fcm_token(
    body: FCMTokenRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    FCM 푸시 알림 토큰 등록/갱신
    - 로그인 직후 또는 토큰 갱신 시 앱에서 호출
    - users/{uid}.fcm_token 에 저장
    """
    db = get_db()
    now = datetime.now(timezone.utc)
    db.collection("users").document(current_user.uid).update({
        "fcm_token": body.token,
        "fcm_token_updated_at": now,
        "updated_at": now,
    })
    return {"message": "FCM token registered"}


# ── 사용자 차단 ──────────────────────────────────────────

@router.post("/block-user/{target_uid}")
async def block_user(
    target_uid: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """다른 유저 차단 — 차단한 유저의 콘텐츠는 목록에서 숨겨지고,
    멀티플레이 채팅 메시지는 클라이언트에서 가려진다."""
    from google.cloud.firestore import ArrayUnion
    if target_uid == current_user.uid:
        raise HTTPException(status_code=400, detail={"code": "CANNOT_BLOCK_SELF", "params": {}})
    db = get_db()
    if not db.collection("users").document(target_uid).get().exists:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "params": {}})
    db.collection("users").document(current_user.uid).update({
        "blocked_uids": ArrayUnion([target_uid]),
    })
    return {"blocked": True, "target_uid": target_uid}


@router.delete("/block-user/{target_uid}")
async def unblock_user(
    target_uid: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """유저 차단 해제"""
    from google.cloud.firestore import ArrayRemove
    get_db().collection("users").document(current_user.uid).update({
        "blocked_uids": ArrayRemove([target_uid]),
    })
    return {"blocked": False, "target_uid": target_uid}


class NotificationSettingRequest(BaseModel):
    enabled: bool


@router.patch("/notifications")
async def update_notification_setting(
    body: NotificationSettingRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    db = get_db()
    now = datetime.now(timezone.utc)
    db.collection("users").document(current_user.uid).update({
        "notifications_enabled": body.enabled,
        "updated_at": now,
    })
    return {"notifications_enabled": body.enabled}


class PreferencesRequest(BaseModel):
    preferred_category: Optional[str] = None
    preferred_play_mode: Optional[str] = None


@router.patch("/preferences")
async def update_preferences(
    body: PreferencesRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    updates: dict = {"updated_at": datetime.now(timezone.utc)}
    if body.preferred_category is not None:
        if body.preferred_category not in ("female", "male", "all"):
            raise HTTPException(status_code=400, detail="Invalid category")
        updates["preferred_category"] = body.preferred_category
    if body.preferred_play_mode is not None:
        if body.preferred_play_mode not in ("single", "multi", "all"):
            raise HTTPException(status_code=400, detail="Invalid play_mode")
        updates["preferred_play_mode"] = body.preferred_play_mode
    if len(updates) == 1:
        raise HTTPException(status_code=400, detail="No preference to update")
    db = get_db()
    db.collection("users").document(current_user.uid).update(updates)
    result = {}
    if body.preferred_category is not None:
        result["preferred_category"] = body.preferred_category
    if body.preferred_play_mode is not None:
        result["preferred_play_mode"] = body.preferred_play_mode
    return result


@router.post("/withdraw")
async def request_withdraw(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """탈퇴 요청 (24시간 보류)"""
    svc = get_user_service()
    try:
        return svc.request_withdraw(current_user.uid)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.delete("/withdraw")
async def cancel_withdraw(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """탈퇴 취소 (24시간 이내)"""
    svc = get_user_service()
    try:
        return svc.cancel_withdraw(current_user.uid)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.get("/creator-status")
async def get_creator_status(
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """크리에이터 등급 현황 및 승급 조건 진행도"""
    db = get_db()
    background_tasks.add_task(check_and_upgrade_creator_grade, current_user.uid, db)
    from app.domains.content.services.content_service import ContentService
    svc = ContentService(db)
    return svc.get_creator_grade_status(current_user.uid)


@router.post("/claim-monthly-gem")
async def claim_monthly_gem(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """프로 구독 월정액 150보석 수령"""
    credit = get_credit_engine()
    try:
        result = credit.grant_monthly_gem(current_user.uid)
        return {
            "message": "150보석이 지급되었습니다.",
            "gem_balance": result["balance_after"],
        }
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))


@router.get("/usage")
async def get_usage(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """오늘 AI 사용량 조회 (등급별 한도 포함)"""
    from app.shared.monitor_service import MonitorService
    svc = MonitorService(get_db())
    return svc.get_user_usage(current_user.uid)


# ── 이메일 인증 (비로그인) ───────────────────────────────

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _extract_ip(request: Request) -> str | None:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


@router.post("/email-verify/send")
async def email_verify_send(
    body: EmailVerifySendRequest,
    request: Request,
    background_tasks: BackgroundTasks,
):
    email = body.email.lower().strip()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail={"code": "INVALID_EMAIL_FORMAT", "params": {}})

    language = body.language.lower().strip() if body.language else "ko"
    if language not in ["ko", "en", "ja", "zh"]:
        language = "ko"

    svc = get_email_verify_service()
    try:
        code = svc.send_code(email, client_ip=_extract_ip(request))
    except RateLimitError:
        raise HTTPException(status_code=429, detail={"code": "TOO_MANY_REQUESTS", "params": {}})

    background_tasks.add_task(svc.send_email, email, code, language)
    return {"message": "인증 코드가 발송되었습니다.", "expires_in": 300}


@router.post("/email-verify/confirm")
async def email_verify_confirm(body: EmailVerifyConfirmRequest):
    email = body.email.lower().strip()
    svc = get_email_verify_service()
    try:
        svc.verify_code(email, body.code.strip())
    except CodeExpiredError:
        raise HTTPException(status_code=410, detail={"code": "VERIFICATION_CODE_EXPIRED", "params": {}})
    except AttemptsExceededError:
        raise HTTPException(status_code=422, detail={"code": "VERIFICATION_ATTEMPTS_EXCEEDED", "params": {}})
    except CodeInvalidError:
        raise HTTPException(status_code=400, detail={"code": "VERIFICATION_CODE_INVALID", "params": {}})
    return {"verified": True}
