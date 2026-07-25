from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.models.game import (
    GameStartRequest, GameNextRequest,
    JoinSessionRequest, MultiReadyRequest,
    HintRequest, EndGameRequest, SetPlayerNameRequest,
)
from app.models.image import ImageStyle
from app.domains.content.services.content_service import ContentService
from app.domains.game.services.game_service import GameService
from app.domains.media.services.image_gen_service import ImageGenService
from app.domains.media.services.video_gen_service import VideoGenService


router = APIRouter(prefix="/game", tags=["game"])

def get_game_service() -> GameService:
    return GameService(get_db())

def get_content_service() -> ContentService:
    return ContentService(get_db())

def get_image_service() -> ImageGenService:
    return ImageGenService(get_db())

def get_video_service() -> VideoGenService:
    return VideoGenService(get_db())

class SceneMediaRequest(BaseModel):
    session_id: str = ""
    instance_id: str = ""
    party_id: str = ""
    scene_id: str
    style: ImageStyle = ImageStyle.ANIME


# ── 세션 목록 ────────────────────────────────────────

@router.get("/sessions")
async def get_sessions(current_user: AuthenticatedUser = Depends(get_current_user)):
    return {"sessions": get_game_service().get_sessions(current_user.uid)}


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, current_user: AuthenticatedUser = Depends(get_current_user)):
    try:
        get_game_service().delete_session(current_user.uid, session_id)
        return {"message": "세션이 삭제되었습니다."}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))


# ── 게임 시작 ────────────────────────────────────────

@router.post("/start")
async def start_game(
    body: GameStartRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return await get_game_service().start_game(current_user.uid, body)
    except ValueError as e:
        status = 409 if getattr(e, "code", None) == "SESSION_SLOTS_FULL" else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


@router.post("/start-stream")
async def start_game_stream(
    body: GameStartRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """[실험적 - 현재 미사용] 게임 시작 (SSE 스트리밍 버전).

    /next-stream과 동일한 이슈. 현재는 /start (REST) 사용 중.
    """
    try:
        svc = get_game_service()
        return StreamingResponse(
            svc.start_game_stream(current_user.uid, body),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except ValueError as e:
        status = 409 if getattr(e, "code", None) == "SESSION_SLOTS_FULL" else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


@router.post("/sessions/{session_id}/name")
async def set_player_name(
    session_id: str,
    body: SetPlayerNameRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """싱글플레이 게임 시작 시 이름 선택(닉네임/캐릭터 이름/직접 입력, 직접 입력은 1보석) 반영."""
    # 직접 입력 이름 모더레이션 — 과금 전에 판정, 차단 시 400 (판정 실패는 통과)
    if body.name_choice == "custom" and body.custom_name:
        from app.domains.trust.services.moderation_service import check_text
        mod = await check_text(get_db(), current_user.uid, "name", body.custom_name)
        if not mod.allowed:
            raise HTTPException(status_code=400, detail={"code": "NAME_MODERATION_BLOCKED", "params": {}})
    try:
        return get_game_service().set_player_name(
            current_user.uid, session_id, body.name_choice, body.custom_name,
        )
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400
        raise HTTPException(status_code=status, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 멀티: 참여 / 시작 ─────────────────────────────────

@router.post("/join")
async def join_game(
    body: JoinSessionRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """멀티 세션 참여 (로비 단계)"""
    try:
        return get_game_service().join_game(current_user.uid, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


@router.post("/ready")
async def ready_game(
    body: MultiReadyRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """멀티 세션 게임 시작 (호스트 전용, 최소 2명 필요)"""
    try:
        return await get_game_service().ready_game(current_user.uid, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


from fastapi.responses import StreamingResponse


# ── 다음 장면 ────────────────────────────────────────

@router.post("/next")
async def next_scene(
    body: GameNextRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return await get_game_service().next_scene(current_user.uid, body)
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400
        raise HTTPException(status_code=status, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


@router.post("/next-stream")
async def next_scene_stream(
    body: GameNextRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """[실험적 - 현재 미사용] LLM 응답 분할 스트리밍 (SSE) 엔드포인트.

    5개 구성요소를 병렬 생성하여 점진적으로 전송.
    현재는 /next (REST) 사용 중. 향후 개선 예정.
    """
    try:
        svc = get_game_service()
        return StreamingResponse(
            svc.next_scene_split_stream(current_user.uid, body),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400
        raise HTTPException(status_code=status, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 힙트 (1코인) ────────────────────────────────────────

@router.post("/hint")
async def get_hint(
    body: HintRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """선택지 힙트 요청 (1코인 자동 차감)"""
    try:
        return await get_game_service().request_hint(current_user.uid, body)
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 404
        raise HTTPException(status_code=status, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 게임 종료 ────────────────────────────────────────

@router.post("/end")
async def end_game(
    body: EndGameRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """게임 종료 — 원작 일치율 계산 반환"""
    try:
        return await get_game_service().end_game(current_user.uid, body)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))


# ── 장면 미디어 생성 ─────────────────────────

@router.post("/generate/image")
async def generate_scene_image(
    body: SceneMediaRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """장면 이미지 생성 (2보석)"""
    svc = get_image_service()
    try:
        result = await svc._generate_image(
            uid=current_user.uid,
            session_id=body.session_id,
            scene_id=body.scene_id,
            style=body.style,
            instance_id=body.instance_id or None,
            party_id=body.party_id or None,
        )
        return result
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


@router.post("/generate/video")
async def generate_scene_video(
    body: SceneMediaRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """장면 동영상 생성 (10보석)"""
    svc = get_video_service()
    try:
        result = await svc.generate(
            uid=current_user.uid,
            session_id=body.session_id,
            scene_id=body.scene_id,
            style=body.style,
            instance_id=body.instance_id or None,
            party_id=body.party_id or None,
        )
        return result
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400
        raise HTTPException(status_code=status, detail=error_detail(e))
