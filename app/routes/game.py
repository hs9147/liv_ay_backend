import asyncio
import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.config import get_settings
from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.content import RatingRequest
from app.models.game import (
    GameStartRequest, GameNextRequest, GameChatRequest,
    HintRequest, EndGameRequest,
)
from app.models.image import ImageStyle, STYLE_MODEL_MAP, STYLE_PROMPT_MAP
from app.services.content_service import ContentService
from app.services.game_service import GameService
from app.services.image_gen_service import ImageGenService


router = APIRouter(prefix="/game", tags=["game"])

def get_game_service() -> GameService:
    return GameService(get_db())

def get_content_service() -> ContentService:
    return ContentService(get_db())

def get_image_service() -> ImageGenService:
    return ImageGenService(get_db())

class SceneMediaRequest(BaseModel):
    content_id: str
    scene_id: str
    style: ImageStyle = ImageStyle.ANIME


# ── 세션 목록 ───────────────────────────────────────────────

@router.get("/sessions")
async def get_sessions(current_user: AuthenticatedUser = Depends(get_current_user)):
    return {"sessions": get_game_service().get_sessions(current_user.uid)}


@router.delete("/sessions/{content_id}")
async def delete_session(content_id: str, current_user: AuthenticatedUser = Depends(get_current_user)):
    try:
        get_game_service().delete_session(current_user.uid, content_id)
        return {"message": "세션이 삭제되었습니다."}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── 게임 시작 ───────────────────────────────────────────────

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


# ── 다음 장면 ───────────────────────────────────────────────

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


# ── 1:1 캐릭터 채팅 ───────────────────────────────────────────

@router.post("/chat/{character_id}")
async def chat_with_character(
    character_id: str,
    body: GameChatRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return await get_game_service().chat_with_character(
            current_user.uid, body.content_id, character_id, body
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── 힌트 (5코인) ───────────────────────────────────────────────

@router.post("/hint")
async def get_hint(
    body: HintRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """선택지 힌트 요청 (5코인 자동 차감)"""
    try:
        return await get_game_service().request_hint(current_user.uid, body)
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 404
        raise HTTPException(status_code=status, detail=str(e))


# ── 게임 종료 ───────────────────────────────────────────────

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


# ── 별점 평가 ───────────────────────────────────────────────

@router.post("/rate")
async def rate_content(
    body: RatingRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return get_content_service().rate_content(current_user.uid, body.content_id, body.score)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


# ── 장면 미디어 생성 ───────────────────────────────────────

@router.post("/generate/image")
async def generate_scene_image(
    body: SceneMediaRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):

    svc = get_image_service()
    try:
        result = await svc._generate_image(
            uid=current_user.uid,
            content_id=body.content_id,
            target=body.target,
            style=body.style,
            character_id=body.character_id,
            prompt_override=body.prompt_override,
        )
        return result
    
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))

@router.post("/generate/video")
async def generate_scene_video(
    body: SceneMediaRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    svc = get_image_service()
    try:
        result = await svc._generate_video(
            uid=current_user.uid,
            content_id=body.content_id,
            target=body.target,
            style=body.style,
            character_id=body.character_id,
            prompt_override=body.prompt_override,
        )
        return result
    
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))