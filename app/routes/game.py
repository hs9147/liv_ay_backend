from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.game import (
    GameStartRequest, GameNextRequest, GameChatRequest
)
from app.models.content import RatingRequest
from app.services.game_service import GameService
from app.services.content_service import ContentService

router = APIRouter(prefix="/game", tags=["game"])


def get_game_service() -> GameService:
    return GameService(get_db())

def get_content_service() -> ContentService:
    return ContentService(get_db())


# ── 세션 목록 ──────────────────────────────────────────────

@router.get("/sessions")
async def get_sessions(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """내 저장된 게임 세션 목록 (최대 3개)"""
    svc = get_game_service()
    sessions = svc.get_sessions(current_user.uid)
    return {"sessions": sessions}


@router.delete("/sessions/{content_id}")
async def delete_session(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """세션 삭제 (새 슬롯 확보)"""
    svc = get_game_service()
    try:
        svc.delete_session(current_user.uid, content_id)
        return {"message": "세션이 삭제되었습니다."}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── 게임 시작 ───────────────────────────────────────────────

@router.post("/start")
async def start_game(
    body: GameStartRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    게임 세션 시작 또는 이어하기
    - 슬롯 3개 꽉 찬 경우 409 반환
    - 클라이언트: DELETE /game/sessions/{content_id} 후 재요청
    """
    svc = get_game_service()
    try:
        return await svc.start_game(current_user.uid, body)
    except ValueError as e:
        status = 409 if "slots full" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))


# ── 다음 장면 ───────────────────────────────────────────────

@router.post("/next")
async def next_scene(
    body: GameNextRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    유저 입력 전달 → AI 장면 생성 → Firestore Write
    Flutter는 gameSessions Stream으로 자동 수신
    직접 입력(custom_text) 시 10코인 차감
    """
    svc = get_game_service()
    try:
        return await svc.next_scene(current_user.uid, body)
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ── 1:1 캐릭터 채팅 ─────────────────────────────────────────

@router.post("/chat/{character_id}")
async def chat_with_character(
    character_id: str,
    body: GameChatRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """해금된 캐릭터와 1:1 대화"""
    svc = get_game_service()
    try:
        return await svc.chat_with_character(
            current_user.uid, body.content_id, character_id, body
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── 별점 평가 ───────────────────────────────────────────────

@router.post("/rate")
async def rate_content(
    body: RatingRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """별점 평가 (1~5점, 유저-콘텐츠당 1회)"""
    svc = get_content_service()
    try:
        return svc.rate_content(current_user.uid, body.content_id, body.score)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
