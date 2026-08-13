import logging
import math

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.core.firebase import get_db
from app.core.dependencies import get_current_user, AuthenticatedUser
from google.cloud.firestore_v1.base_query import FieldFilter
from app.models.monitor import RequestType, TTS_KRW_PER_CHAR
from app.models.transaction import TransactionType
from app.shared.credit_engine import CreditEngine
from app.shared.credit_guard import charge
from app.shared.monitor_service import MonitorService

router = APIRouter(prefix="/audio", tags=["audio"])
logger = logging.getLogger(__name__)

TTS_COIN_PER_10_CHARS = 2


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)
    tone: str = Field(default="차분")
    pitch: float = Field(default=0.0, ge=-3.0, le=3.0)
    speed: float = Field(default=1.0, ge=0.85, le=1.15)
    language: str = Field(default="ko")
    gender: str = Field(default="female")
    age_group: str = Field(default="성인")


@router.post("/tts")
async def synthesize_tts(
    body: TTSRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    캐릭터 대사 TTS 합성.
    캐시 미스: ceil(글자수/10) × 2 코인 차감 + 합성.
    캐시 히트: 코인 미차감, 즉시 반환 (프론트 수신 실패 재시도 대비).
    (동일 키 요청 시 Lock을 획득하여 코인 중복 차감을 방지함)
    """
    from app.domains.media.services.tts_service import TTSService

    tts = TTSService()
    key = tts.get_cache_key(
        text=body.text, tone=body.tone, pitch=body.pitch,
        speed=body.speed, language=body.language,
        gender=body.gender, age_group=body.age_group,
    )

    async with await tts.get_lock(key):
        cached = tts.is_cached_by_key(key)

        async def _synthesize() -> bytes:
            try:
                return await tts.synthesize_by_key(
                    key=key,
                    text=body.text,
                    tone=body.tone,
                    pitch=body.pitch,
                    speed=body.speed,
                    language=body.language,
                    gender=body.gender,
                    age_group=body.age_group,
                )
            except Exception as e:
                logger.error(f"TTS synthesis failed: {e}")
                raise HTTPException(status_code=503, detail={"code": "TTS_SYNTHESIS_FAILED", "params": {}})

        coin_spent = 0
        if not cached:
            coin_cost = math.ceil(len(body.text) / 10) * TTS_COIN_PER_10_CHARS
            credit = CreditEngine(get_db())
            try:
                # 합성 실패(HTTPException 포함) 시 자동 환불
                async with charge(
                    credit, uid=current_user.uid, amount=coin_cost, currency="coin",
                    tx_type=TransactionType.TTS, refund_type=TransactionType.TTS_REFUND,
                ):
                    wav = await _synthesize()
                coin_spent = coin_cost
            except HTTPException:
                raise
            except ValueError:
                raise HTTPException(status_code=402, detail={"code": "INSUFFICIENT_COINS", "params": {}})
        else:
            wav = await _synthesize()

        if coin_spent:
            tts_cost = len(body.text) * TTS_KRW_PER_CHAR
            monitor = MonitorService(get_db())
            monitor.log_request(current_user.uid, RequestType.TTS, success=True, actual_cost_krw=tts_cost)
            monitor.record_usage(current_user.uid, RequestType.TTS, actual_cost_krw=tts_cost)

        return Response(
            content=wav,
            media_type="audio/wav",
        )



@router.get("/catalog")
async def get_audio_catalog(
    category: str = Query(default="all"),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    오디오 카탈로그 반환.
    - 플랫폼 기본 트랙 + 사용자가 구매한 아이템의 트랙 포함
    - 사용자가 직접 생성한 BGM 포함
    - category: bgm | sfx | all
    """
    db = get_db()

    # 플랫폼 기본 카탈로그
    catalog_ref = db.collection("audio_catalog")
    if category != "all":
        catalog_ref = catalog_ref.where(filter=FieldFilter("category", "==", category))
    items = [doc.to_dict() for doc in catalog_ref.stream()]

    # 사용자 보유 카탈로그 아이템 ID 조회
    owned_refs = db.collection("users").document(current_user.uid)\
                   .collection("owned_catalog_items").stream()
    owned_ids = {doc.id for doc in owned_refs}

    # 카탈로그 아이템 → 상점 아이템 역매핑 (구매 팝업용)
    shop_docs = db.collection("shop_items").where(filter=FieldFilter("is_available", "==", True)).stream()
    catalog_to_shop: dict[str, str] = {}
    for sdoc in shop_docs:
        sdata = sdoc.to_dict() or {}
        for cid in sdata.get("catalog_items", []):
            catalog_to_shop[cid] = sdata.get("item_id", sdoc.id)

    for item in items:
        item_id = item.get("item_id") or item.get("catalog_item_id", "")
        item["owned"] = item_id in owned_ids
        item["shop_item_id"] = catalog_to_shop.get(item_id)

    # 사용자 생성 BGM 조회 및 카탈로그에 포함
    user_bgms = []
    if category in ("bgm", "all"):
        user_bgms_ref = db.collection("media_library")\
                          .where(filter=FieldFilter("uid", "==", current_user.uid))\
                          .where(filter=FieldFilter("type", "==", "bgm")).stream()
        for doc in user_bgms_ref:
            data = doc.to_dict() or {}
            user_bgms.append({
                "item_id": doc.id,
                "catalog_item_id": doc.id,
                "name": data.get("name") or "AI 생성 BGM",
                "url": data.get("url"),
                "category": "bgm",
                "owned": True,
                "shop_item_id": None,
            })

    return {"items": items + user_bgms}


# ── BGM Generation Endpoints ──────────────────────────────

class ThemeBgmPromptRequest(BaseModel):
    content_id: str


class CharacterBgmPromptRequest(BaseModel):
    content_id: str
    character_id: str
    emotion: str  # '희' | '노' | '애' | '락'


class BgmGenerateRequest(BaseModel):
    content_id: str
    bgm_type: str  # "theme" or "character"
    prompt: str
    character_id: str | None = None
    emotion: str | None = None
    title: str | None = None


@router.post("/bgm/prompt/theme")
async def get_theme_bgm_prompt(
    body: ThemeBgmPromptRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    db = get_db()
    pub_doc = db.collection("contents_public").document(body.content_id).get()
    if not pub_doc.exists:
        raise HTTPException(status_code=404, detail="CONTENT_NOT_FOUND")
    pub_data = pub_doc.to_dict() or {}
    if pub_data.get("author_uid") != current_user.uid:
        raise HTTPException(status_code=403, detail="ACCESS_DENIED")

    priv_doc = db.collection("contents_private").document(body.content_id).get()
    if not priv_doc.exists:
        raise HTTPException(status_code=404, detail="CONTENT_NOT_FOUND")
    priv_data = priv_doc.to_dict() or {}

    background = priv_data.get("background") or {}
    era = background.get("era", "")

    title = (pub_data.get("title_i18n") or {}).get("ko") or pub_data.get("title", "")
    synopsis = (pub_data.get("synopsis_i18n") or {}).get("ko") or pub_data.get("synopsis", "")
    genre = (pub_data.get("genre_i18n") or {}).get("ko") or "fantasy"

    from app.domains.media.services.prompt_gen_service import PromptGenService
    prompt_gen = PromptGenService()
    try:
        result = await prompt_gen.theme_bgm_prompt(
            title=title,
            synopsis=synopsis,
            era=era,
            genre=genre,
            is_adult=bool(pub_data.get("is_adult", False)),
        )
        return result
    except Exception as e:
        logger.error(f"Failed to generate theme BGM prompt: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/bgm/prompt/character")
async def get_character_bgm_prompt(
    body: CharacterBgmPromptRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    db = get_db()
    pub_doc = db.collection("contents_public").document(body.content_id).get()
    if not pub_doc.exists:
        raise HTTPException(status_code=404, detail="CONTENT_NOT_FOUND")
    pub_data = pub_doc.to_dict() or {}
    if pub_data.get("author_uid") != current_user.uid:
        raise HTTPException(status_code=403, detail="ACCESS_DENIED")

    priv_doc = db.collection("contents_private").document(body.content_id).get()
    if not priv_doc.exists:
        raise HTTPException(status_code=404, detail="CONTENT_NOT_FOUND")
    priv_data = priv_doc.to_dict() or {}

    characters = priv_data.get("characters") or []
    char = next((c for c in characters if c.get("character_id") == body.character_id), None)
    if not char:
        raise HTTPException(status_code=404, detail="CHARACTER_NOT_FOUND")

    static = char.get("static") or {}
    behavioral = char.get("behavioral") or {}
    name = static.get("name", "")

    from app.domains.media.services.prompt_gen_service import PromptGenService
    prompt_gen = PromptGenService()
    try:
        result = await prompt_gen.character_bgm_prompt(
            name=name,
            static=static,
            behavioral=behavioral,
            emotion=body.emotion,
            is_adult=bool(pub_data.get("is_adult", False)),
        )
        return result
    except Exception as e:
        logger.error(f"Failed to generate character BGM prompt: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/bgm/generate")
async def generate_bgm(
    body: BgmGenerateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    from app.domains.media.services.bgm_gen_service import BgmGenService
    db = get_db()

    pub_doc = db.collection("contents_public").document(body.content_id).get()
    if not pub_doc.exists:
        raise HTTPException(status_code=404, detail="CONTENT_NOT_FOUND")
    pub_data = pub_doc.to_dict() or {}
    if pub_data.get("author_uid") != current_user.uid:
        raise HTTPException(status_code=403, detail="ACCESS_DENIED")

    bgm_svc = BgmGenService(db)
    try:
        result = await bgm_svc.generate_bgm(
            uid=current_user.uid,
            content_id=body.content_id,
            bgm_type=body.bgm_type,
            prompt=body.prompt,
            character_id=body.character_id,
            emotion=body.emotion,
            title=body.title,
        )
        from app.shared.credit_engine import CreditEngine
        CreditEngine(db).record_tutorial_step(current_user.uid, "first_bgm_gen")
        return result
    except Exception as e:
        from app.core.errors import AppError
        status_code = 400
        if isinstance(e, AppError) and e.code == "INSUFFICIENT_GEM_BALANCE":
            status_code = 402
        logger.error(f"Failed to generate BGM: {e}")
        raise HTTPException(
            status_code=status_code,
            detail={"code": getattr(e, "code", "BGM_GENERATION_FAILED"), "message": str(e)},
        )

