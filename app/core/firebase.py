import firebase_admin
from firebase_admin import credentials, firestore, auth, storage
from google.cloud.firestore import Client as FirestoreClient
from app.core.config import get_settings
import logging

logger = logging.getLogger(__name__)
settings = get_settings()

_firebase_app: firebase_admin.App | None = None
_db: FirestoreClient | None = None


def init_firebase() -> None:
    """
    Firebase 초기화
    - 개발: 서비스 계정 JSON 파일 사용
    - 운영(Cloud Run): ADC(Application Default Credentials) 자동 사용
    """
    global _firebase_app

    if _firebase_app is not None:
        return

    if not settings.is_production and settings.firebase_credential_path:
        # 개발 환경: 로컬 서비스 계정 키
        cred = credentials.Certificate(settings.firebase_credential_path)
        logger.info("Firebase initialized with service account key (dev)")
    else:
        # 운영 환경: ADC (Cloud Run 자동 인증)
        cred = credentials.ApplicationDefault()
        logger.info("Firebase initialized with ADC (production)")

    _firebase_app = firebase_admin.initialize_app(cred, {
        "storageBucket": f"{settings.gcs_bucket_name}.appspot.com",
        "projectId": settings.gcp_project_id,
    })


def get_db() -> FirestoreClient:
    """Firestore 클라이언트 반환 (싱글톤)"""
    global _db
    if _db is None:
        _db = firestore.client()
    return _db


def get_auth():
    """Firebase Auth 클라이언트 반환"""
    return auth


def get_bucket():
    """Cloud Storage 버킷 반환"""
    return storage.bucket()
