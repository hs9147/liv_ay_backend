from fastapi import Header, HTTPException, Depends
from firebase_admin import auth
from app.core.firebase import get_db
import logging

logger = logging.getLogger(__name__)


class AuthenticatedUser:
    """인증된 유저 정보"""
    def __init__(self, uid: str, email: str | None, is_admin: bool = False):
        self.uid = uid
        self.email = email
        self.is_admin = is_admin


async def get_current_user(
    authorization: str = Header(..., description="Bearer {Firebase ID Token}")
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

    # Custom claims 우선 확인 (Firestore read 없음)
    # Firebase Admin SDK로 custom claims에 admin=True 설정 시 즉시 반영
    is_admin = bool(decoded.get("admin", False))

    if not is_admin:
        # Custom claims 미설정 시 Firestore fallback
        db = get_db()
        user_doc = db.collection("users").document(uid).get()
        if user_doc.exists:
            is_admin = user_doc.to_dict().get("is_admin", False)

    return AuthenticatedUser(uid=uid, email=email, is_admin=is_admin)


async def get_admin_user(
    current_user: AuthenticatedUser = Depends(get_current_user)
) -> AuthenticatedUser:
    """어드민 전용 엔드포인트용"""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user
