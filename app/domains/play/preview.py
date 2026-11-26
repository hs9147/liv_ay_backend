"""Studio VN 미리보기 — 초안 원문으로 임시 도서관을 짓고 같은 플레이 엔진으로 돌린다.

- 임시 도서관의 content_id는 `preview_` + (작가·작품) 해시. 원문이 바뀌었을 때만 다시 짓는다.
- 메타는 `studioVnDrafts/{content_id}`, 세션은 `studioVnSessions`(둘 다 uid·expires_at을
  달아 기존 정리 작업이 지운다). 발행 문서는 건드리지 않는다.
- 과금·한도·입력 검사는 일반 플레이와 같다.
"""
from datetime import datetime, timedelta, timezone
import hashlib

from app.core.errors import AppError, AppPermissionError

TTL = timedelta(hours=24)


def preview_content_id(uid: str, work_id: str) -> str:
    return "preview_" + hashlib.sha256(f"{uid}:{work_id}".encode()).hexdigest()[:20]


def _expires() -> datetime:
    return datetime.now(timezone.utc) + TTL


# 테스트 주입용(LLM·임베딩·배선). 운영에서는 비어 있다.
OVERRIDES: dict = {}


def _engine(db, uid: str, store):
    from app.domains.play.engine import PlayEngine
    from app.domains.play.repo import FirestoreSessionRepo
    from app.domains.play.routes import production_wiring

    def meta(content_id: str) -> dict:
        snap = db.collection("studioVnDrafts").document(content_id).get()
        if not snap.exists:
            raise AppError("STUDIO_PREVIEW_NOT_FOUND")
        d = snap.to_dict() or {}
        if d.get("uid") != uid:
            raise AppPermissionError("NOT_PREVIEW_OWNER")
        return {"canon": d.get("canon") or {}, "is_adult": bool(d.get("is_adult")), "start_chapter": 1}

    wiring = OVERRIDES.get("wiring") or {**production_wiring(db), "media": None}
    extra = {k: OVERRIDES[k] for k in ("llm", "embed") if k in OVERRIDES}
    repo_cls = OVERRIDES.get("repo_cls") or FirestoreSessionRepo
    repo = repo_cls(db, "studioVnSessions", extra={"uid": uid, "expires_at": _expires()})
    return PlayEngine(store, repo, meta, **wiring, **extra)


def _store():
    if "store" in OVERRIDES:
        return OVERRIDES["store"]
    from app.domains.canon.store import get_canon_store
    store = get_canon_store()
    if store is None:
        raise AppError("STUDIO_PREVIEW_UNAVAILABLE")
    return store


async def start_preview(db, uid: str, work_id: str, payload: dict) -> dict:
    """payload: {title, is_adult, text}. 원문이 그대로면 지어 둔 도서관을 다시 쓴다."""
    from app.domains.canon.build import CanonBuilder
    from app.domains.play.models import PlayStartRequest
    store = _store()
    content_id = preview_content_id(uid, work_id)
    text = payload["text"]
    digest = hashlib.sha256(text.encode()).hexdigest()
    ref = db.collection("studioVnDrafts").document(content_id)
    draft = (ref.get().to_dict() or {}) if ref.get().exists else {}
    canon = draft.get("canon") or {}
    if canon.get("status") != "ready" or canon.get("digest") != digest:
        extra = {k: OVERRIDES[k] for k in ("llm", "embed") if k in OVERRIDES}
        result = await CanonBuilder(store, **extra, is_adult=bool(payload.get("is_adult"))).build(content_id, text)
        canon = {"status": "ready", "digest": digest, "chapters": result["chapters"], "world": result.get("world") or {}}
    ref.set({"uid": uid, "work_id": work_id, "title": payload.get("title", ""),
             "is_adult": bool(payload.get("is_adult")), "canon": canon, "expires_at": _expires()})
    return await _engine(db, uid, store).start(uid, PlayStartRequest(content_id=content_id))


async def next_preview(db, uid: str, session_id: str, choice_id=None, custom_text=None) -> dict:
    from app.domains.play.models import PlayTurnRequest
    try:
        return await _engine(db, uid, _store()).turn(uid, PlayTurnRequest(session_id=session_id, choice=choice_id,
                                                                text=custom_text))
    except AppError as e:
        if e.code == "SESSION_NOT_FOUND":
            raise AppError("STUDIO_PREVIEW_NOT_FOUND") from e
        raise
    except AppPermissionError:
        raise


def delete_preview(db, uid: str, session_id: str) -> None:
    try:
        _engine(db, uid, _store()).delete_session(uid, session_id)
    except AppError as e:
        if e.code != "SESSION_NOT_FOUND":
            raise
