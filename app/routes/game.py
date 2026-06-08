from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.game import (
    GameStartRequest, GameNextRequest,
    JoinSessionRequest, MultiReadyRequest,
    HintRequest, EndGameRequest,
)
from app.models.image import ImageStyle
from app.services.content_service import ContentService
from app.services.game_service import GameService
from app.services.image_gen_service import ImageGenService
from app.services.video_gen_service import VideoGenService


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
    session_id: str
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
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── 게임 시작 ────────────────────────────────────────

@router.post("/start")
async def start_game(
    body: GameStartRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return await get_game_service().start_game(current_user.uid, body)
    except ValueError as e:
        status = 409 if "slots full" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))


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
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.post("/ready")
async def ready_game(
    body: MultiReadyRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """멀티 세션 게임 시작 (호스트 전용, 최소 2명 필요)"""
    try:
        return await get_game_service().ready_game(current_user.uid, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ── 다음 장면 ────────────────────────────────────────

@router.post("/next")
async def next_scene(
    body: GameNextRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return await get_game_service().next_scene(current_user.uid, body)
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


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
        status = 402 if "Insufficient" in str(e) else 404
        raise HTTPException(status_code=status, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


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
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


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
        )
        return result
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))


class MergeCharStateRequest(BaseModel):
    session_id: str
    char_a_id: str
    char_b_id: str


@router.post("/merge-char")
async def merge_char_state(
    body: MergeCharStateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """게임플레이 중 캐릭터 A 상태를 B로 이전 후 A 제거.

    임시 캐릭터(A)가 기존 등장인물(B)로 확인될 때 사용.
    A의 감정·관계·위치 등 현재 상태가 B를 덮어쓴다.
    """
    try:
        return get_game_service().merge_char_state(
            uid=current_user.uid,
            session_id=body.session_id,
            char_a_id=body.char_a_id,
            char_b_id=body.char_b_id,
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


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
        )
        return result
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))
