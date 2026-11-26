from fastapi import Header, HTTPException, Depends
from firebase_admin import auth
from app.core.firebase import get_db
import logging

logger = logging.getLogger(__name__)


class AuthenticatedUser:
    """인증된 유저 정보"""
    def __init__(
        self,
        uid: str,
        email: str | None,
        is_admin: bool = False,
        phone_number: str | None = None,
        sign_in_provider: str | None = None,
    ):
        self.uid = uid
        self.email = email
        self.is_admin = is_admin
        self.phone_number = phone_number      # Firebase Phone Auth 연결 시 존재
        self.sign_in_provider = sign_in_provider  # google.com | apple.com | phone | password


async def get_current_user(
    authorization: str = Header(..., description="Bearer {Firebase ID Token}"),
    x_livay_self_model: str | None = Header(default=None, description="어드민 전용: 1이면 이 요청의 게임 AI를 자체 모델(Ollama)로"),
    x_livay_self_image_model: str | None = Header(default=None, description="어드민 전용: 자체 이미지 화풍별 체크포인트(anime=이름;realistic=이름)"),
) -> AuthenticatedUser:
    """
    Firebase ID 토큰 검증 → 유저 정보 반환
    모든 보호된 엔드포인트에서 Depends(get_current_user) 사용
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header format")

    id_token = authorization.split("Bearer ")[1]

    try:
        decoded = auth.verify_id_token(id_token)
    except auth.ExpiredIdTokenError:
        raise HTTPException(status_code=401, detail="Token expired")
    except auth.InvalidIdTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")
    except Exception as e:
        logger.error(f"Token verification error: {e}")
        raise HTTPException(status_code=401, detail="Authentication failed")

    uid = decoded["uid"]
    email = decoded.get("email")
    phone_number = decoded.get("phone_number")  # Phone Auth 연결 완료 + 토큰 갱신 시 존재
    sign_in_provider = (decoded.get("firebase") or {}).get("sign_in_provider")

    # Custom claims 우선 확인 (Firestore read 없음)
    is_admin = bool(decoded.get("admin", False))

    if not is_admin:
        # Custom claims 미설정 시 Firestore fallback
        db = get_db()
        user_doc = db.collection("users").document(uid).get()
        if user_doc.exists:
            data = user_doc.to_dict()
            # 신고 누적 영구정지 계정은 로그인/모든 API 차단
            if (data.get("report_ban") or {}).get("permanent"):
                raise HTTPException(status_code=403, detail={"code": "ACCOUNT_SUSPENDED", "params": {}})
            is_admin = data.get("is_admin", False)

    if is_admin and x_livay_self_model == "1":
        from app.shared.self_model import request_self_model
        # 함수로 바로 부르면 기본값이 Header 객체라 문자열일 때만 본다
        choice = x_livay_self_image_model if isinstance(x_livay_self_image_model, str) else None
        adult_ok = False
        if choice:
            # 성인 모델은 NSFW 필터를 해제한 어드민만(고른 게 있을 때만 사용자 문서를 읽는다)
            from app.shared.moderation_service import nsfw_unfiltered
            adult_ok = nsfw_unfiltered(get_db(), uid)
        request_self_model(choice, adult_ok)

    return AuthenticatedUser(
        uid=uid,
        email=email,
        is_admin=is_admin,
        phone_number=phone_number,
        sign_in_provider=sign_in_provider,
    )


async def get_admin_user(
    current_user: AuthenticatedUser = Depends(get_current_user)
) -> AuthenticatedUser:
    """어드민 전용 엔드포인트용"""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


async def get_current_user_optional(
    authorization: str | None = Header(default=None),
    x_livay_self_model: str | None = Header(default=None),
    x_livay_self_image_model: str | None = Header(default=None),
) -> AuthenticatedUser | None:
    """로그인 없이도 접근 가능한 엔드포인트용(웹 비로그인 홈 화면 등).
    Authorization 헤더가 없거나 무효하면 None을 반환하고(차단하지 않음),
    유효하면 get_current_user와 동일하게 검증된 유저 정보를 반환한다."""
    if not authorization:
        return None
    try:
        return await get_current_user(authorization=authorization, x_livay_self_model=x_livay_self_model,
                                      x_livay_self_image_model=x_livay_self_image_model)
    except HTTPException:
        return None
