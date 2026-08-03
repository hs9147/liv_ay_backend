"""멀티플레이 라우터 — Room + Party + 투표 + 채팅 + SSE 스트림"""
import asyncio
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.models.monitor import RequestType
from app.models.party import (
    RoomCreateRequest, CharacterSelectRequest, ActionSubmitRequest,
    VoteRespondRequest, VoteResponse, PartyRenameRequest, RoomRenameRequest,
)
from app.domains.game.services.party_service import PartyService
from app.domains.game.services.game_service import (
    TEXT_COIN_COST, CUSTOM_TEXT_COIN_COST, FREE_PLAY_COIN_COST,
)
from app.domains.game.services.chat_service import ChatService
from app.shared.report_service import ReportService
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/multi", tags=["multi"])


def get_party_service() -> PartyService:
    return PartyService(get_db())


def get_chat_service() -> ChatService:
    return ChatService(get_db())


def get_report_service() -> ReportService:
    return ReportService(get_db())


# fire-and-forget 모더레이션 태스크의 강한 참조 유지 (GC로 인한 중도 소멸 방지)
_moderation_tasks: set = set()


def _spawn_moderation_review(coro) -> None:
    task = asyncio.create_task(coro)
    _moderation_tasks.add(task)
    task.add_done_callback(_moderation_tasks.discard)


async def _assert_name_allowed(db, uid: str, name: str) -> None:
    """닉네임/방·파티 이름 모더레이션 — 차단 시 400. 판정 실패는 통과(fail-open)."""
    from app.shared.moderation_service import check_text
    mod = await check_text(db, uid, "name", name)
    if not mod.allowed:
        raise HTTPException(status_code=400, detail={"code": "NAME_MODERATION_BLOCKED", "params": {}})


def _handle(fn):
    """공통 예외 처리 헬퍼"""
    try:
        return fn()
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        status = 409 if "already" in str(e).lower() else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


def _strip_other_parties(data: dict, uid: str, my_display_scene: Optional[dict] = None) -> dict:
    """자기 파티 외 씬 데이터 제거, 자기 파티 선택지를 본인 캐릭터만 필터링, layer2_state 제거.

    display_scene은 문서 크기·SSE 페이로드를 줄이기 위해 별도 서브컬렉션(multiInstances/{id}/display_scenes/{uid})에
    저장되므로, 본인 것만 my_display_scene으로 전달받아 해당 파티에 병합한다."""
    rp = data.get("room_players", {})
    info = rp.get(uid)
    my_pid = info.get("party_id") if isinstance(info, dict) else None

    parties = data.get("parties")
    if isinstance(parties, dict):
        for pid, pdata in parties.items():
            if not isinstance(pdata, dict):
                continue
            if pid != my_pid:
                scene = pdata.get("current_scene")
                if isinstance(scene, dict):
                    status = scene.get("status")
                    pdata["current_scene"] = {"status": status} if status else None
                pdata["display_scene"] = None
                continue
            # 자기 파티: 본인 display_scene 병합 + 본인 캐릭터의 선택지만 필터링
            pdata["display_scene"] = my_display_scene
            members = pdata.get("members") or {}
            member = members.get(uid)
            my_cid = member.get("character_id") if isinstance(member, dict) else None
            if my_cid:
                for key in ("display_scene", "current_scene"):
                    scene = pdata.get(key)
                    if isinstance(scene, dict) and isinstance(scene.get("choices"), list):
                        scene["choices"] = [
                            c for c in scene["choices"]
                            if not c.get("character_id") or c["character_id"] == my_cid
                        ]
    data.pop("layer2_state", None)
    return data


def _coin_costs(data: dict) -> dict:
    """다음 행동 1회의 코인 단가(현재 free_play 상태 반영).

    멀티는 코인 차감이 백그라운드라 행동 제출 응답에 잔액을 담을 수 없다. 클라이언트가
    로컬 잔액으로 지불 가능 여부를 판단할 수 있도록 확정 단가를 함께 내려보낸다.
    _strip_other_parties가 layer2_state를 제거하므로 그 전에 계산해야 한다."""
    layer2 = data.get("layer2_state")
    free_play = bool(layer2.get("free_play", False)) if isinstance(layer2, dict) else False
    return {
        "choice": FREE_PLAY_COIN_COST if free_play else TEXT_COIN_COST,
        "custom_text": CUSTOM_TEXT_COIN_COST,
    }


# ── Room ──────────────────────────────────────────────────────

@router.post("/room/create")
async def create_room(
    req: RoomCreateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.create_room(current_user.uid, req))


@router.get("/room/content/{content_id}")
async def list_public_rooms(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return {"rooms": svc.get_rooms_by_content(content_id)}


@router.get("/room/{instance_id}")
async def get_room(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    from app.domains.game.services.party_service import _coin_balance, _load_display_scene

    def _fetch():
        room_data = svc.get_room(instance_id)
        my_display_scene = _load_display_scene(svc.db, instance_id, current_user.uid)
        coin_costs = _coin_costs(room_data)
        stripped = _strip_other_parties(room_data, current_user.uid, my_display_scene)
        stripped["coin_costs"] = coin_costs
        # 게임 시작·이어하기(방 진입) 시점의 기준 잔액. 이후 턴 잔액은 display_scene으로
        # 내려가므로, SSE 스냅숏마다 다시 읽지 않는다(스냅숏당 읽기 1회는 낭비).
        stripped["coin_balance"] = _coin_balance(svc.db, current_user.uid)
        # 잔액과 같은 이유로 기준 잔여 횟수도 여기서 한 번 준다. 이후 갱신은
        # 행동 제출 응답(submit_action)이 실어 보낸다.
        stripped["daily_remaining"] = svc.monitor.remaining_quota(
            current_user.uid, RequestType.GAME_NEXT,
        )
        return stripped

    return _handle(_fetch)


@router.get("/room/{instance_id}/content")
async def get_room_content(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """방 참가자용 콘텐츠 상세 (로비 캐릭터 목록/설정 로딩용).

    - 방 참가자(room_players) 검증
    - 성인 콘텐츠는 성인인증이 없으면 403 (경고 후 접근불가 처리용)
    """
    db = get_db()
    doc = db.collection("multiInstances").document(instance_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Room not found")
    room_data = doc.to_dict() or {}
    if current_user.uid not in room_data.get("room_players", {}):
        raise HTTPException(status_code=403, detail="Not in this room")
    content_id = room_data.get("content_id", "")

    from app.domains.content.services.content_service import ContentService
    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    is_adult_verified = user_data.get("is_adult_verified", False)
    svc = ContentService(db)
    try:
        return svc.get_content_detail(content_id, is_adult_verified)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))


@router.post("/room/join/code/{room_code}")
async def join_room_by_code(
    room_code: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.join_room_by_code(current_user.uid, room_code.upper()))


@router.post("/room/{instance_id}/join")
async def join_room_by_id(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.join_room_by_id(current_user.uid, instance_id))


@router.post("/room/{instance_id}/leave")
async def leave_room(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.leave_room(current_user.uid, instance_id))


@router.post("/room/{instance_id}/start")
async def start_game(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    try:
        return await svc.start_game(current_user.uid, instance_id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/room/{instance_id}/start-stream")
async def start_game_stream(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    """멀티 게임 시작 (SSE 스트리밍 버전)"""
    try:
        return StreamingResponse(
            svc.start_game_stream(current_user.uid, instance_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.delete("/room/{instance_id}")
async def end_game(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.end_game(current_user.uid, instance_id))


@router.get("/room/{instance_id}/notifications")
async def get_notifications(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return {"notifications": svc.get_notifications(current_user.uid, instance_id)}


@router.post("/notifications/unread-counts")
async def get_unread_counts(
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    instance_ids = body.get("instance_ids", [])
    if not instance_ids:
        return {"counts": {}}
    return {"counts": svc.get_unread_counts(current_user.uid, instance_ids)}


# ── SSE 스트림 ────────────────────────────────────────────────

@router.options("/room/{instance_id}/stream")
async def stream_room_options(instance_id: str):
    """
    CORS preflight 요청 처리.
    브라우저가 SSE 연결 전에 OPTIONS 요청을 보낼 때 인증 없이 200 OK 반환.
    """
    from fastapi.responses import Response
    return Response(status_code=200)


@router.get("/room/{instance_id}/stream")
async def stream_room(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Room 상태 변경을 SSE로 push.
    Firestore 문서 변경 감지 → data: {json} 형식으로 전송.

    본인의 display_scene은 문서 크기·SSE 페이로드를 줄이기 위해 별도 서브컬렉션 문서로
    저장되므로, 룸 문서 watch만으로는 씬 갱신이 감지되지 않는다. 두 문서를 함께 watch해
    병합한 스냅샷을 내보낸다. display_scene은 성공한 최종 씬만 담고, 씬 생성 실패는
    알림(notifications, type=scene_error)으로 분리해 보내므로, 본인의 최신 알림 1건도
    함께 watch해 error_notification 필드로 실어 보낸다.
    """
    from app.domains.game.services.party_service import _display_scene_col
    from google.cloud.firestore_v1.base_query import FieldFilter

    db = get_db()
    room_ref = db.collection("multiInstances").document(instance_id)
    uid = current_user.uid
    ds_ref = _display_scene_col(db, instance_id).document(uid)
    noti_query = (
        room_ref.collection("notifications")
        .where(filter=FieldFilter("uid", "==", uid))
        .order_by("created_at", direction="DESCENDING")
        .limit(1)
    )

    # 방 존재 및 접근권 확인
    doc = room_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Room not found")
    room_data = doc.to_dict()
    if uid not in room_data.get("room_players", {}):
        raise HTTPException(status_code=403, detail="Not in this room")

    async def event_generator():
        queue: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        latest: dict = {"room": None, "display_scene": None, "error_notification": None}

        def emit():
            if latest["room"] is None:
                return
            serialized = _serialize(dict(latest["room"]))
            coin_costs = _coin_costs(serialized)
            merged = _strip_other_parties(serialized, uid, latest["display_scene"])
            merged["coin_costs"] = coin_costs
            merged["error_notification"] = latest["error_notification"]
            loop.call_soon_threadsafe(queue.put_nowait, merged)

        def on_room_snapshot(doc_snapshot, changes, read_time):
            for doc in doc_snapshot:
                latest["room"] = doc.to_dict()
            emit()

        def on_ds_snapshot(doc_snapshot, changes, read_time):
            for doc in doc_snapshot:
                latest["display_scene"] = (doc.to_dict() or {}).get("scene") if doc.exists else None
            emit()

        def on_noti_snapshot(doc_snapshot, changes, read_time):
            latest_doc = doc_snapshot[0] if doc_snapshot else None
            data = latest_doc.to_dict() if latest_doc and latest_doc.exists else None
            if data:
                if data.get("type") == "scene_error":
                    latest["error_notification"] = {
                        "id": latest_doc.id,
                        "body": data.get("body", ""),
                        # 차감 실패/환불 후 잔액. 실패 시에는 display_scene이 갱신되지 않으므로
                        # 클라이언트는 이 값으로 로컬 잔액을 서버 값에 맞춘다.
                        "coin_balance": data.get("coin_balance"),
                    }
                else:
                    latest["error_notification"] = None
                # 플레이 화면이 이 스트림을 열어둔 동안(=플레이 중) 도착한 알림은
                # 이미 실시간으로 확인한 것으로 보고 자동으로 읽음 처리한다.
                if not data.get("read", False):
                    latest_doc.reference.update({"read": True})
            else:
                latest["error_notification"] = None
            emit()

        room_watch = room_ref.on_snapshot(on_room_snapshot)
        ds_watch = ds_ref.on_snapshot(on_ds_snapshot)
        noti_watch = noti_query.on_snapshot(on_noti_snapshot)
        try:
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=30.0)
                    yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            room_watch.unsubscribe()
            ds_watch.unsubscribe()
            noti_watch.unsubscribe()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _serialize(obj):
    """Firestore 응답의 datetime 등을 JSON 직렬화 가능한 형태로 변환"""
    from datetime import datetime
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize(v) for v in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


# ── Party ─────────────────────────────────────────────────────

@router.post("/{instance_id}/party/create")
async def create_party(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.create_party(current_user.uid, instance_id))


@router.post("/{instance_id}/rename")
async def rename_room(
    instance_id: str,
    req: RoomRenameRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    await _assert_name_allowed(svc.db, current_user.uid, req.name)
    return _handle(lambda: svc.rename_room(current_user.uid, instance_id, req.name))


@router.post("/{instance_id}/party/{party_id}/rename")
async def rename_party(
    instance_id: str,
    party_id: str,
    req: PartyRenameRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    await _assert_name_allowed(svc.db, current_user.uid, req.name)
    return _handle(lambda: svc.rename_party(current_user.uid, instance_id, party_id, req.name))


@router.post("/{instance_id}/party/{party_id}/ready")
async def toggle_ready(
    instance_id: str,
    party_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.toggle_ready(current_user.uid, instance_id, party_id))


@router.post("/{instance_id}/party/{party_id}/join")
async def request_join_party(
    instance_id: str,
    party_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.request_join_party(current_user.uid, instance_id, party_id))


@router.post("/{instance_id}/party/{party_id}/leave")
async def leave_party(
    instance_id: str,
    party_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.leave_party(current_user.uid, instance_id, party_id))


@router.post("/{instance_id}/party/{party_id}/kick/{target_uid}")
async def kick_from_party(
    instance_id: str,
    party_id: str,
    target_uid: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.kick_from_party(current_user.uid, instance_id, party_id, target_uid))


@router.post("/{instance_id}/party/{party_id}/solo")
async def toggle_solo(
    instance_id: str,
    party_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.toggle_solo(current_user.uid, instance_id, party_id))


@router.get("/{instance_id}/solo-scene")
async def get_solo_scene(
    instance_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    db = get_db()
    doc = db.collection("multiInstances").document(instance_id)\
        .collection("solo_scenes").document(current_user.uid).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Solo scene not found")
    return doc.to_dict()


@router.post("/{instance_id}/party/{party_id}/character")
async def select_character(
    instance_id: str,
    party_id: str,
    req: CharacterSelectRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.select_character(
        current_user.uid, instance_id, party_id, req.character_id
    ))


# ── Vote ──────────────────────────────────────────────────────

@router.post("/{instance_id}/party/{party_id}/vote/expel/{target_uid}")
async def propose_expel(
    instance_id: str,
    party_id: str,
    target_uid: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.propose_expel(
        current_user.uid, target_uid, instance_id, party_id
    ))


@router.post("/{instance_id}/party/{party_id}/vote/{vote_id}")
async def respond_to_vote(
    instance_id: str,
    party_id: str,
    vote_id: str,
    req: VoteRespondRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    return _handle(lambda: svc.respond_to_vote(
        current_user.uid, instance_id, party_id, vote_id, req.response
    ))


# ── Game Action ───────────────────────────────────────────────

@router.post("/{instance_id}/party/{party_id}/next")
async def submit_action(
    instance_id: str,
    party_id: str,
    req: ActionSubmitRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    try:
        return await svc.submit_action(current_user.uid, instance_id, party_id, req)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/{instance_id}/party/{party_id}/next-stream")
async def submit_action_stream(
    instance_id: str,
    party_id: str,
    req: ActionSubmitRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    """행동 제출 (SSE 스트리밍 버전)"""
    try:
        return StreamingResponse(
            svc.submit_action_stream(current_user.uid, instance_id, party_id, req),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/{instance_id}/party/{party_id}/timeout")
async def process_timeout(
    instance_id: str,
    party_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: PartyService = Depends(get_party_service),
):
    try:
        return await svc.process_timeout(current_user.uid, instance_id, party_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


# ── Chat ──────────────────────────────────────────────────────

@router.post("/{instance_id}/party/{party_id}/chat")
async def send_party_chat(
    instance_id: str,
    party_id: str,
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
    chat: ChatService = Depends(get_chat_service),
):
    content = body.get("content", "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="Content is required")
    msg = _handle(lambda: chat.send_party_message(
        current_user.uid, instance_id, party_id, content
    ))
    # 비동기 사후 모더레이션 — 전송 지연 없이 유해 판정 시 마스킹 + 제재 신호 누적
    from app.shared.moderation_service import review_chat_message
    _spawn_moderation_review(review_chat_message(
        chat.db, current_user.uid, instance_id, msg["message_id"], content
    ))
    return msg


@router.get("/{instance_id}/party/{party_id}/chat")
async def get_party_chat(
    instance_id: str,
    party_id: str,
    limit: int = 50,
    before_id: Optional[str] = None,
    current_user: AuthenticatedUser = Depends(get_current_user),
    chat: ChatService = Depends(get_chat_service),
):
    return _handle(lambda: {
        "messages": chat.get_party_messages(
            current_user.uid, instance_id, party_id, limit=limit, before_id=before_id
        )
    })


@router.post("/{instance_id}/dm")
async def send_dm(
    instance_id: str,
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
    chat: ChatService = Depends(get_chat_service),
):
    target_uid = body.get("target_uid", "")
    content = body.get("content", "").strip()
    if not target_uid or not content:
        raise HTTPException(status_code=400, detail="target_uid and content are required")
    msg = _handle(lambda: chat.send_dm(
        current_user.uid, instance_id, target_uid, content
    ))
    # 비동기 사후 모더레이션 — 전송 지연 없이 유해 판정 시 마스킹 + 제재 신호 누적
    from app.shared.moderation_service import review_chat_message
    _spawn_moderation_review(review_chat_message(
        chat.db, current_user.uid, instance_id, msg["message_id"], content
    ))
    return msg


@router.get("/{instance_id}/dm/{target_uid}")
async def get_dm(
    instance_id: str,
    target_uid: str,
    limit: int = 50,
    current_user: AuthenticatedUser = Depends(get_current_user),
    chat: ChatService = Depends(get_chat_service),
):
    return _handle(lambda: {
        "messages": chat.get_dm_messages(
            current_user.uid, instance_id, target_uid, limit=limit
        )
    })


@router.post("/{instance_id}/messages/read")
async def mark_messages_read(
    instance_id: str,
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
    chat: ChatService = Depends(get_chat_service),
):
    """플레이 중 채팅/DM을 Firestore 리스너로 실시간으로 이미 봤을 때, 목록을 다시
    불러오지 않고 읽음 시각만 갱신한다 (channel: "party" | "dm")."""
    channel = body.get("channel", "")
    try:
        chat.mark_read(current_user.uid, instance_id, channel)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    return {"status": "ok"}


# ── Party Media ─────────────────────────────────────────────

@router.post("/{instance_id}/party/{party_id}/media")
async def share_party_media(
    instance_id: str,
    party_id: str,
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
    chat: ChatService = Depends(get_chat_service),
):
    url = body.get("url", "").strip()
    media_type = body.get("type", "image")
    thumbnail_url = body.get("thumbnail_url", "")
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    if media_type not in ("image", "video"):
        raise HTTPException(status_code=400, detail="type must be image or video")
    return _handle(lambda: chat.share_party_media(
        current_user.uid, instance_id, party_id,
        url=url, media_type=media_type, thumbnail_url=thumbnail_url,
    ))


@router.get("/{instance_id}/party/{party_id}/media")
async def get_party_media(
    instance_id: str,
    party_id: str,
    limit: int = 50,
    current_user: AuthenticatedUser = Depends(get_current_user),
    chat: ChatService = Depends(get_chat_service),
):
    return _handle(lambda: {
        "media": chat.get_party_media(
            current_user.uid, instance_id, party_id, limit=limit
        )
    })


# ── 사용자 신고 ─────────────────────────────────────────────

@router.post("/{instance_id}/report")
async def report_user(
    instance_id: str,
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
    svc: ReportService = Depends(get_report_service),
):
    reported_uid = (body.get("reported_uid") or "").strip()
    if not reported_uid:
        raise HTTPException(status_code=400, detail="reported_uid is required")
    message_type = body.get("message_type", "party")
    conversation = body.get("conversation") or []
    reason = body.get("reason", "")
    return _handle(lambda: svc.report_user(
        reporter_uid=current_user.uid,
        instance_id=instance_id,
        reported_uid=reported_uid,
        message_type=message_type,
        conversation=conversation,
        reason=reason,
    ))
