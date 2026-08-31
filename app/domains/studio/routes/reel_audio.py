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

from typing import Optional

from app.core.dependencies import AuthenticatedUser
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro
from app.models.monitor import RequestType, TTS_KRW_PER_CHAR
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.shared.monitor_service import MonitorService

router = APIRouter(prefix="/studio/reels", tags=["studio-reels"])
logger = logging.getLogger(__name__)


class ReelTTSRequest(BaseModel):
    # 길이 상한은 앱 라우트와 같다 — 같은 합성기를 부르므로 같은 한계를 갖는다.
    text: str = Field(..., min_length=1, max_length=500)
    language: str = Field(default="ko")
    # 말한 인물의 노드. **목소리는 서버가 노드에서 읽어 조립한다** — 클라이언트가
    # 조립하면 VN이 이미 정해 둔 규칙의 세 번째 사본이 생긴다.
    speaker: Optional[str] = Field(default=None, max_length=64)


def _voice_of(static: dict) -> dict:
    """인물 `static` → 합성기에 넘길 목소리.

    **규칙은 VN의 것을 그대로 쓴다**(`GameService._compute_tts_configs`). 스튜디오
    인물 노드의 static은 VN의 `CharacterStatic`과 같은 스키마다 — 같은 추출기가 낳고,
    실측에서 인물 36명 전원이 `voice_profile`을 갖고 있었다. 여기서 규칙을 새로 정하면
    같은 판단이 두 곳에서 갈린다.
    """
    vp = static.get("voice_profile") or {}
    gender = static.get("gender")
    gender = gender if gender in ("male", "female") else "female"
    age_group = str(static.get("age_group") or "")
    if age_group not in ("불명", "아동", "청소년", "청년", "성인", "중년", "고령"):
        age_group = "성인"
    return {
        "tone": vp.get("tone") or "활발",
        "pitch": float(vp.get("pitch") or 0.0),
        "speed": float(vp.get("speed") or 1.0),
        "gender": gender,
        "age_group": age_group,
    }


@router.post("/tts")
async def synthesize_reel_tts(
    body: ReelTTSRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    """샷 대사 → WAV. 코인·보석을 받지 않는다(위 문서 참조).

    말한 인물을 주면 **그 인물의 목소리로** 읽는다. 안 주면 기본 목소리다 — 지문처럼
    말한 사람이 없는 샷이 그렇다.
    """
    from app.domains.media.services.tts_service import TTSService

    voice = _voice_of({})
    if body.speaker:
        node = StudioNodeGraphService(get_db()).get_node(current_user.uid, body.speaker)
        if node.get("type") == "character":
            voice = _voice_of(node.get("static") or {})

    try:
        wav = await TTSService().synthesize(
            text=body.text, language=body.language, **voice,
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
