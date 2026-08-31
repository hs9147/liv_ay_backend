"""쇼츠 발행용 음성 — **과금하지 않는다.**

과금은 **AI 호출 비용**에 붙는다. 서버가 장면 동영상을 만들 때 10보석을 받는 것은
Image-to-Video 모델 호출값이고, 그 안에서 부르는 TTS는 거기 포함이다
(`video_gen_service._attach_narration`이 `/audio/tts` 라우트가 아니라 `TTSService`를
직접 부르는 자리가 그 사실이다).

Studio 쇼츠는 **브라우저가 굽는다**(D-f 해소). 영상 모델 호출이 없으므로 발행에 붙는
AI 비용이 없고, 그러면 그 안의 음성도 따로 받을 것이 없다. 앱의 `/audio/tts`는 캐릭터
대사를 한 건씩 듣는 기능이라 코인을 받지만, 이 경로는 그 기능이 아니다.

**남용 방어**는 두 겹이다: ① studio-api 전 라우트에 걸린 Pro 게이트(A-1) ②
`RequestType.TTS` 모니터 기록 — 받지 않는다고 원가가 안 드는 것은 아니므로,
얼마나 쓰였는지는 남긴다.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.core.dependencies import AuthenticatedUser
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro
from app.models.monitor import RequestType, TTS_KRW_PER_CHAR
from app.shared.monitor_service import MonitorService

router = APIRouter(prefix="/studio/reels", tags=["studio-reels"])
logger = logging.getLogger(__name__)


class ReelTTSRequest(BaseModel):
    # 길이 상한은 앱 라우트와 같다 — 같은 합성기를 부르므로 같은 한계를 갖는다.
    text: str = Field(..., min_length=1, max_length=500)
    language: str = Field(default="ko")
    gender: str = Field(default="female")
    tone: str = Field(default="차분")


@router.post("/tts")
async def synthesize_reel_tts(
    body: ReelTTSRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """샷 대사 → WAV. 코인·보석을 받지 않는다(위 문서 참조)."""
    from app.domains.media.services.tts_service import TTSService

    try:
        wav = await TTSService().synthesize(
            text=body.text,
            tone=body.tone,
            language=body.language,
            gender=body.gender,
        )
    except Exception as e:
        logger.error(f"reel TTS synthesis failed: {e}")
        raise HTTPException(
            status_code=503, detail={"code": "TTS_SYNTHESIS_FAILED", "params": {}}
        )

    # 받지 않아도 원가는 든다 — 쓰인 만큼은 남긴다.
    monitor = MonitorService(get_db())
    cost_krw = len(body.text) * TTS_KRW_PER_CHAR
    monitor.log_request(current_user.uid, RequestType.TTS, success=True, actual_cost_krw=cost_krw)
    monitor.record_usage(current_user.uid, RequestType.TTS, actual_cost_krw=cost_krw)

    return Response(content=wav, media_type="audio/wav")
