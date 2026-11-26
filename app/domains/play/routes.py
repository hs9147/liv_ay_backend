"""/api/v1/play — 새 게임(원작 시점 + 자유플레이)."""
from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import AppError, AppPermissionError, error_detail
from app.domains.play.models import PlayJoinRequest, PlayStartRequest, PlayTurnRequest

router = APIRouter(prefix="/play", tags=["play"])

_NOT_FOUND = {"SESSION_NOT_FOUND", "PROTAGONIST_NOT_FOUND"}


def production_wiring(db) -> dict:
    """과금·입력 검사·한도·초상화 조회 — 일반 플레이와 Studio 미리보기가 같이 쓴다."""
    from app.models.monitor import RequestType
    from app.models.transaction import TransactionType
    from app.shared.credit_engine import CreditEngine
    from app.shared.monitor_service import MonitorService

    credit, monitor = CreditEngine(db), MonitorService(db)

    def charge(uid, amount, tx, content_id):
        return credit.apply_coin(uid=uid, amount=amount, tx_type=TransactionType(tx), content_id=content_id)

    async def moderate(uid, text, content_id):
        from app.shared.moderation_service import check_text, nsfw_unfiltered
        if nsfw_unfiltered(db, uid):   # NSFW 필터를 해제한 사람은 안전 호출을 하지 않는다
            return True
        r = await check_text(db, uid, "custom_text", text, is_adult=False, content_id=content_id)
        return r.allowed or bool(r.error)   # 판정 실패는 통과(기존 정책)

    def media(content_id: str, ids: list[str]) -> dict:
        """media-api가 만든 초상화·목소리(contents_private/{id}/canon_media)."""
        coll = db.collection("contents_private").document(content_id).collection("canon_media")
        out = {}
        for snap in db.get_all([coll.document(i) for i in ids]):
            if snap.exists and (snap.to_dict() or {}).get("status") == "ready":
                out[snap.id] = snap.to_dict()
        return out

    def unfiltered(uid: str) -> bool:
        from app.shared.moderation_service import nsfw_unfiltered
        return nsfw_unfiltered(db, uid)

    return {"charge": charge, "moderate": moderate, "media": media, "unfiltered": unfiltered,
            "check_limit": lambda uid: monitor.check_limit(uid, RequestType.GAME_NEXT)}


def get_engine():
    """운영 배선: Firestore 세션, 도서관 저장소, 코인·한도·입력 검사."""
    from app.core.firebase import get_db
    from app.domains.canon.store import get_canon_store
    from app.domains.play.engine import PlayEngine
    from app.domains.play.repo import FirestoreSessionRepo

    db = get_db()
    store = get_canon_store()
    if store is None:
        raise AppError("CANON_STORE_UNAVAILABLE")

    def meta(content_id: str) -> dict:
        priv = db.collection("contents_private").document(content_id).get()
        pub = db.collection("contents_public").document(content_id).get()
        if not priv.exists:
            raise AppError("CONTENT_NOT_FOUND")
        p, q = priv.to_dict() or {}, (pub.to_dict() or {}) if pub.exists else {}
        return {"canon": p.get("canon") or {}, "is_adult": bool(q.get("is_adult")),
                "start_chapter": (p.get("canon") or {}).get("start_chapter")}

    return PlayEngine(store, FirestoreSessionRepo(db), meta, **production_wiring(db))


def _http(e: Exception) -> HTTPException:
    if isinstance(e, AppPermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    code = getattr(e, "code", "")
    return HTTPException(status_code=404 if code in _NOT_FOUND else 400, detail=error_detail(e))


@router.post("/start")
async def start(req: PlayStartRequest, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return await get_engine().start(user.uid, req)
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.post("/turn")
async def turn(req: PlayTurnRequest, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return await get_engine().turn(user.uid, req)
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.post("/sessions/{session_id}/join")
async def join(session_id: str, req: PlayJoinRequest, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return await get_engine().join(user.uid, session_id, req)
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.get("/sessions")
async def list_sessions(user: AuthenticatedUser = Depends(get_current_user)):
    """진행 중인 판. 홈 카드용으로 콘텐츠 제목·표지를 붙인다."""
    from app.core.firebase import get_db
    sessions = get_engine().list_sessions(user.uid)
    ids = sorted({s["content_id"] for s in sessions})
    pubs = {}
    if ids:
        db = get_db()
        pubs = {d.id: (d.to_dict() or {}) for d in db.get_all(
            [db.collection("contents_public").document(i) for i in ids]) if d.exists}
    for s in sessions:
        pub = pubs.get(s["content_id"], {})
        s["title"], s["thumbnail_url"] = pub.get("title", ""), pub.get("thumbnail_url")
    return {"sessions": sessions}


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return get_engine().get_session(user.uid, session_id)
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        get_engine().delete_session(user.uid, session_id)
        return {"deleted": session_id}
    except (AppError, AppPermissionError) as e:
        raise _http(e)
