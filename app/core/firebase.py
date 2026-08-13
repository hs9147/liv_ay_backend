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
    """Firebase 초기화 — 환경과 무관하게 ADC(Application Default Credentials).

    운영(Cloud Run)은 배포 시 지정한 서비스 계정이 곧 ADC이고, 로컬은
    `gcloud auth application-default login`이 만든 자격 증명이 ADC다. 서비스 계정
    키 파일은 쓰지 않는다 — 키를 발급·배포·회수할 일 자체를 만들지 않기 위해서다.
    """
    global _firebase_app

    if _firebase_app is not None:
        return

    cred = credentials.ApplicationDefault()
    logger.info("Firebase initialized with ADC", extra={"app_env": settings.app_env})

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
