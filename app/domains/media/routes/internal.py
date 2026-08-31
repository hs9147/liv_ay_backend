"""내부 엔드포인트 — 사람이 아니라 다른 서비스가 부른다.

`get_current_user`(Firebase ID 토큰) 대신 `verify_internal_caller`(서비스 계정 OIDC)를
쓴다. 앱에는 이 주소가 필요 없다.

**여기서는 응답을 기다린다.** Cloud Run은 응답을 보내고 나면 CPU를 조인다 — 굽기를
백그라운드로 미루면 그 순간부터 거의 멈춘다. 부르는 쪽(app-api)이 응답을 안 쓰고
넘어가므로, 오래 잡고 있어도 사용자를 기다리게 하지 않는다.
"""
import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.core.firebase import get_db
from app.core.internal_auth import verify_internal_caller
from app.domains.media.services.image_gen_service import ImageGenService
from app.models.image import ImageStyle, ImageTarget

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal", tags=["internal"])


class PoolBackgroundRequest(BaseModel):
    content_id: str
    era: str = ""
    location: str
    world_state: dict = {}
    style: ImageStyle
    scene_data: dict = {}
    time_period: str = "day"


@router.post("/pool-background")
async def generate_pool_background(
    body: PoolBackgroundRequest,
    _caller: str = Depends(verify_internal_caller),
):
    """멀티 배경 풀을 채운다 (과금 없음 — 사용자 요청이 아닌 백엔드 자체 동작).

    이미 캐시에 있거나 다른 요청이 굽고 있으면 서비스가 None을 돌려준다. 그것도
    정상이라 200으로 답한다 — 부르는 쪽은 결과를 쓰지 않는다.
    """
    url = await ImageGenService(get_db()).generate_pool_background(
        content_id=body.content_id,
        era=body.era,
        location=body.location,
        world_state=body.world_state,
        style=body.style,
        scene_data=body.scene_data,
        time_period=body.time_period,
    )
    return {"image_url": url}


class GenerateImageRequest(BaseModel):
    prompt: str
    negative_prompt: str = ""
    target: ImageTarget
    style: ImageStyle
    is_adult: bool = False
    # 레퍼런스 그림 — 같은 인물이 컷마다 다른 얼굴로 나오지 않게 한다.
    # VN은 클로즈업·표지에서 이미 이 길을 쓴다(image_gen_service).
    ref_urls: list[str] = []


@router.post("/generate-image")
async def generate_image(
    body: GenerateImageRequest,
    _caller: str = Depends(verify_internal_caller),
):
    """프롬프트로 그림 하나를 만들고 **프로바이더가 준 URL을 그대로 돌려준다.**

    **과금하지 않는다.** 부른 쪽(스튜디오)이 이미 보석을 차감했고, 실패하면 그쪽이
    환불한다. 여기서 또 차감하면 이중 과금이다.

    저장도 하지 않는다. 스튜디오 에셋은 노드를 만든 뒤에야 저장 경로가 정해져서
    (`studio_assets/{uid}/{node_id}`), 여기서 올려 두면 그 경로를 맞출 수 없다.
    올리는 것은 `app/shared/media_storage.py` — media 없이도 되는 일이다.
    """
    url = await ImageGenService(get_db())._call_provider(
        body.prompt, body.negative_prompt, body.target, body.style,
        ref_urls=body.ref_urls or None,
        is_adult=body.is_adult,
    )
    return {"url": url}
