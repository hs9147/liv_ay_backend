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
    GameStartRequest, GameNextRequest, GameChatRequest
)
from app.models.image import ImageStyle, STYLE_MODEL_MAP, STYLE_PROMPT_MAP
from app.services.content_service import ContentService
from app.services.game_service import GameService

router = APIRouter(prefix="/game", tags=["game"])

_SCENE_IMAGE_GEM_COST = 2
_SCENE_VIDEO_GEM_COST = 7


def get_game_service() -> GameService:
    return GameService(get_db())

def get_content_service() -> ContentService:
    return ContentService(get_db())


class SceneMediaRequest(BaseModel):
    content_id: str
    scene_id: str
    style: ImageStyle = ImageStyle.ANIME


# ── 헬퍼: 보석 차감 / 환불 ─────────────────────────────────

def _deduct_gems(db, uid: str, cost: int) -> int:
    """Returns new gem balance. Raises HTTPException(402) if insufficient."""
    user_ref = db.collection("users").document(uid)
    data = user_ref.get().to_dict() or {}
    current = data.get("gems", 0)
    if current < cost:
        raise HTTPException(status_code=402, detail="보석이 부족합니다.")
    new_bal = current - cost
    user_ref.update({"gems": new_bal})
    return new_bal


def _refund_gems(db, uid: str, amount: int) -> None:
    user_ref = db.collection("users").document(uid)
    data = user_ref.get().to_dict() or {}
    user_ref.update({"gems": data.get("gems", 0) + amount})


# ── 이미지/동영상 생성 헬퍼 ───────────────────────────────────

async def _generate_image_for_scene(api_token: str, prompt: str, style: ImageStyle) -> str:
    model = STYLE_MODEL_MAP.get(style, "cagliostrolab/animagine-xl-3.1")
    style_prefix = STYLE_PROMPT_MAP.get(style, "masterpiece, best quality")
    full_prompt = f"{style_prefix}, visual novel scene background, {prompt}"
    headers = {"Authorization": f"Token {api_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post(
            f"https://api.replicate.com/v1/models/{model}/predictions",
            headers=headers,
            json={"input": {"prompt": full_prompt, "num_inference_steps": 25, "width": 768, "height": 512}},
        )
        r.raise_for_status()
        pred = r.json()
        pred_id = pred["id"]
        for _ in range(40):
            await asyncio.sleep(3)
            resp = await client.get(f"https://api.replicate.com/v1/predictions/{pred_id}", headers=headers)
            pred = resp.json()
            if pred["status"] == "succeeded":
                out = pred["output"]
                return out if isinstance(out, str) else out[0]
            if pred["status"] == "failed":
                raise ValueError("Image generation failed")
        raise ValueError("Image generation timed out")


async def _generate_video_for_scene(api_token: str, prompt: str, bg_url: str) -> str:
    headers = {"Authorization": f"Token {api_token}", "Content-Type": "application/json"}
    if bg_url:
        payload = {
            "version": "stability-ai/stable-video-diffusion:3f0457e4619daac51203dedb472816fd4af51f3149fa7a9e0b5ffcf1b8172438",
            "input": {"input_image": bg_url, "motion_bucket_id": 127, "fps": 8, "decoding_t": 14},
        }
    else:
        payload = {
            "version": "anotherjesse/zeroscope-v2-xl:9f747673945c62801b13b84701c783929c0ee784e4748ec062204894dda1a351",
            "input": {"prompt": f"visual novel animation, {prompt}", "num_frames": 40, "fps": 8},
        }
    async with httpx.AsyncClient(timeout=300) as client:
        r = await client.post("https://api.replicate.com/v1/predictions", headers=headers, json=payload)
        r.raise_for_status()
        pred = r.json()
        pred_id = pred["id"]
        for _ in range(60):
            await asyncio.sleep(5)
            resp = await client.get(f"https://api.replicate.com/v1/predictions/{pred_id}", headers=headers)
            pred = resp.json()
            if pred["status"] == "succeeded":
                out = pred["output"]
                return out if isinstance(out, str) else out[0]
            if pred["status"] == "failed":
                raise ValueError("Video generation failed")
        raise ValueError("Video generation timed out")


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


# ── 장면 미디어 생성 ─────────────────────────────────────────

@router.post("/scene/generate-image")
async def generate_scene_image(
    body: SceneMediaRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """현재 장면 이미지 생성 (2보석 차감, 미디어 보관함 저장)"""
    db = get_db()
    settings = get_settings()

    snap = db.collection("gameSessions").document(f"{current_user.uid}_{body.content_id}").get()
    situation = ""
    if snap.exists:
        situation = (snap.to_dict() or {}).get("current_scene", {}).get("situation", "")

    new_bal = _deduct_gems(db, current_user.uid, _SCENE_IMAGE_GEM_COST)

    api_token = getattr(settings, "replicate_api_token", "") or getattr(settings, "REPLICATE_API_TOKEN", "")
    try:
        image_url = await _generate_image_for_scene(api_token, situation, body.style)
    except Exception:
        _refund_gems(db, current_user.uid, _SCENE_IMAGE_GEM_COST)
        raise HTTPException(status_code=500, detail="이미지 생성에 실패했습니다.")

    db.collection("media_library").add({
        "uid": current_user.uid,
        "type": "image",
        "url": image_url,
        "scene_id": body.scene_id,
        "content_id": body.content_id,
        "style": body.style.value,
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    })

    return {"image_url": image_url, "gem_spent": _SCENE_IMAGE_GEM_COST, "gem_balance": new_bal}


@router.post("/scene/generate-video")
async def generate_scene_video(
    body: SceneMediaRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """현재 장면 5초 영상 생성 (7보석 차감, 미디어 보관함 저장)"""
    db = get_db()
    settings = get_settings()

    snap = db.collection("gameSessions").document(f"{current_user.uid}_{body.content_id}").get()
    situation, bg_url = "", ""
    if snap.exists:
        scene = (snap.to_dict() or {}).get("current_scene", {})
        situation = scene.get("situation", "")
        bg_url = scene.get("background_image_url", "")

    new_bal = _deduct_gems(db, current_user.uid, _SCENE_VIDEO_GEM_COST)

    api_token = getattr(settings, "replicate_api_token", "") or getattr(settings, "REPLICATE_API_TOKEN", "")
    try:
        video_url = await _generate_video_for_scene(api_token, situation, bg_url)
    except Exception:
        _refund_gems(db, current_user.uid, _SCENE_VIDEO_GEM_COST)
        raise HTTPException(status_code=500, detail="영상 생성에 실패했습니다.")

    db.collection("media_library").add({
        "uid": current_user.uid,
        "type": "video",
        "url": video_url,
        "scene_id": body.scene_id,
        "content_id": body.content_id,
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    })

    return {"video_url": video_url, "gem_spent": _SCENE_VIDEO_GEM_COST, "gem_balance": new_bal}
