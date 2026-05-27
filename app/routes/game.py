from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.content import RatingRequest
from app.models.game import (
    GameStartRequest, GameNextRequest,
    HintRequest, EndGameRequest,
)
from app.models.image import ImageStyle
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


class CharacterChatRequest(BaseModel):
    content_id: str
    message: str = Field(..., min_length=1, max_length=200)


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


# ── 힌트 (1코인) ───────────────────────────────────────────────

@router.post("/hint")
async def get_hint(
    body: HintRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """선택지 힌트 요청 (1코인 자동 차감)"""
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


# ── 1:1 캐릭터 채팅 ────────────────────────────────────────

@router.post("/chat/{character_id}")
async def chat_with_character(
    character_id: str,
    body: CharacterChatRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """게임 중 해금된 캐릭터와 1:1 채팅 (게임 진행에 영향 없음)"""
    db = get_db()

    from app.models.monitor import RequestType
    from app.services.monitor_service import MonitorService
    monitor = MonitorService(db)
    try:
        monitor.check_and_increment(current_user.uid, RequestType.CHAT)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=str(e))

    game_svc = get_game_service()

    session_ref = game_svc._session_ref(current_user.uid, body.content_id)
    session_doc = session_ref.get()
    if not session_doc.exists:
        raise HTTPException(status_code=404, detail="게임 세션을 찾을 수 없습니다.")
    session_data = session_doc.to_dict() or {}

    priv_doc = db.collection("contents_private").document(body.content_id).get()
    if not priv_doc.exists:
        raise HTTPException(status_code=404, detail="콘텐츠를 찾을 수 없습니다.")
    priv_data = priv_doc.to_dict() or {}

    character = next(
        (c for c in priv_data.get("characters", []) if c.get("character_id") == character_id),
        None,
    )
    if not character:
        raise HTTPException(status_code=404, detail="캐릭터를 찾을 수 없습니다.")

    # char_states는 캐릭터 이름 기준으로 관리되므로 이름으로 해금 여부 확인
    static = character.get("static") or {}
    if not isinstance(static, dict):
        static = static.model_dump() if hasattr(static, "model_dump") else {}
    char_name = static.get("name", "")
    char_states = session_data.get("layer2_state", {}).get("char_states", {})
    if char_name and char_name not in char_states:
        raise HTTPException(status_code=403, detail="아직 해금되지 않은 캐릭터입니다.")

    pub_doc = db.collection("contents_public").document(body.content_id).get()
    is_adult = (pub_doc.to_dict() or {}).get("is_adult", False) if pub_doc.exists else False

    system_prompt = _build_character_chat_prompt(character, is_adult)

    from app.services.vertex_ai_service import VertexAIService
    ai_svc = VertexAIService()
    success = False
    try:
        result = await ai_svc.generate_chat_reply(system_prompt, body.message)
        success = True
    except Exception:
        raise HTTPException(status_code=502, detail="AI 응답 생성에 실패했습니다.")
    finally:
        monitor.log_request(
            current_user.uid, RequestType.CHAT,
            success=success, content_id=body.content_id,
        )

    return {
        "character_id": character_id,
        "reply": result.get("reply", ""),
        "character_mood": result.get("mood", "neutral"),
    }


def _build_character_chat_prompt(character: dict, is_adult: bool) -> str:
    static = character.get("static") or {}
    if not isinstance(static, dict):
        static = static.model_dump() if hasattr(static, "model_dump") else {}
    behavioral = character.get("behavioral") or {}
    if not isinstance(behavioral, dict):
        behavioral = behavioral.model_dump() if hasattr(behavioral, "model_dump") else {}

    name = static.get("name", "캐릭터")
    personality = static.get("personality", "")
    speech_style = static.get("speech_style", "")
    background = behavioral.get("background", "")
    goals = behavioral.get("goals", "")
    adult_note = "\n- 성인 콘텐츠 맥락에서의 자연스러운 대화가 가능합니다." if is_adult else ""

    return (
        f"당신은 비주얼 노벨 게임의 캐릭터 {name}입니다. 사용자와 1:1 대화를 나눕니다.\n\n"
        f"캐릭터 정보:\n"
        f"- 이름: {name}\n"
        f"- 성격: {personality}\n"
        f"- 말투: {speech_style}\n"
        f"- 배경: {background}\n"
        f"- 목표: {goals}{adult_note}\n\n"
        f"규칙:\n"
        f"- 반드시 {name}의 말투와 성격으로 대답하세요.\n"
        f"- 게임 진행에 영향을 주지 않는 일상 대화를 나눕니다.\n"
        '- 응답은 JSON 형식: {"reply": "캐릭터의 대답", "mood": "neutral|happy|sad|angry|surprised|shy|suspicious"}'
    )


# ── 장면 미디어 생성 ───────────────────────────────────────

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
            content_id=body.content_id,
            scene_id=body.scene_id,
            style=body.style,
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
    """장면 동영상 생성 (10보석)"""
    svc = get_image_service()
    try:
        result = await svc._generate_video(
            uid=current_user.uid,
            content_id=body.content_id,
            scene_id=body.scene_id,
            style=body.style,
        )
        return result
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))
