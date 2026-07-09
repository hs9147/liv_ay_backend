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
from app.services.credit_engine import CreditEngine
from app.services.monitor_service import MonitorService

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
    from app.services.tts_service import TTSService

    tts = TTSService()
    key = tts.get_cache_key(
        text=body.text, tone=body.tone, pitch=body.pitch,
        speed=body.speed, language=body.language,
        gender=body.gender, age_group=body.age_group,
    )

    async with await tts.get_lock(key):
        cached = tts.is_cached_by_key(key)

        coin_spent = 0
        if not cached:
            coin_cost = math.ceil(len(body.text) / 10) * TTS_COIN_PER_10_CHARS
            credit = CreditEngine(get_db())
            try:
                credit.apply_coin(uid=current_user.uid, amount=-coin_cost, tx_type=TransactionType.TTS)
                coin_spent = coin_cost
            except ValueError:
                raise HTTPException(status_code=402, detail={"code": "INSUFFICIENT_COINS", "params": {}})

        try:
            wav = await tts.synthesize_by_key(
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
            if coin_spent:
                credit.apply_coin(uid=current_user.uid, amount=coin_spent, tx_type=TransactionType.TTS_REFUND)
            logger.error(f"TTS synthesis failed: {e}")
            raise HTTPException(status_code=503, detail={"code": "TTS_SYNTHESIS_FAILED", "params": {}})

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

    return {"items": items}
