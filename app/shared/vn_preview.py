"""Studio → 게임 실행 포트. 구현은 entrypoint에서 연결한다."""
from app.core.errors import AppError
from google.cloud.firestore_v1.base_query import FieldFilter
from itertools import islice

_start = _next = _delete = None


def register_vn_preview(start, next_scene, delete):
    global _start, _next, _delete
    _start, _next, _delete = start, next_scene, delete


async def start_preview(db, uid: str, work_id: str, payload: dict) -> dict:
    if _start is None:
        raise AppError("STUDIO_PREVIEW_UNAVAILABLE")
    return await _start(db, uid, work_id, payload)


async def next_preview(db, uid: str, session_id: str, choice_id=None, custom_text=None) -> dict:
    if _next is None:
        raise AppError("STUDIO_PREVIEW_UNAVAILABLE")
    return await _next(db, uid, session_id, choice_id, custom_text)


def delete_preview(db, uid: str, session_id: str):
    if _delete is None:
        raise AppError("STUDIO_PREVIEW_UNAVAILABLE")
    return _delete(db, uid, session_id)


def delete_preview_tree(ref):
    for collection in ref.collections():
        for doc in collection.stream():
            delete_preview_tree(doc.reference)
    ref.delete()


def delete_owner_preview_data(db, uid: str):
    """탈퇴·아카이브 시 저작 테스트 사본과 턴 이력까지 지운다."""
    for name in ("studioVnSessions", "studioVnDrafts"):
        for doc in db.collection(name).where(filter=FieldFilter("uid", "==", uid)).stream():
            delete_preview_tree(doc.reference)


def delete_expired_preview_data(db, now):
    """기존 매시간 Studio 정리 작업에서 만료된 테스트를 작은 배치로 제거한다."""
    for name in ("studioVnSessions", "studioVnDrafts"):
        docs = db.collection(name).where(filter=FieldFilter("expires_at", "<", now)).stream()
        for doc in islice(docs, 100):
            delete_preview_tree(doc.reference)
