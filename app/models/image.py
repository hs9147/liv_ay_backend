from pydantic import BaseModel, Field
from typing import Optional
from enum import Enum


class ImageStyle(str, Enum):
    ANIME = "anime"
    WATERCOLOR = "watercolor"
    SKETCH = "sketch"
    REALISTIC = "realistic"


class ImageProvider(str, Enum):
    SDWEBUI = "sdwebui"    # 개발
    REPLICATE = "replicate"    # 초기 운영안 1
    FAL = "fal"                # 초기 운영안 2
    HUGGINGFACE = "huggingface"  # 본격 운영


class ImageTarget(str, Enum):
    CHARACTER = "character"
    COVER = "cover"
    SCENE = "scene"


# ── 화풍별 Animagine XL 프롬프트 수식어 ───────────────────
STYLE_PROMPT_MAP = {
    ImageStyle.ANIME:      "masterpiece, best quality, anime style, vibrant colors",
    ImageStyle.WATERCOLOR: "masterpiece, best quality, watercolor painting, soft colors, artistic",
    ImageStyle.SKETCH:     "masterpiece, best quality, pencil sketch, monochrome, detailed linework",
    ImageStyle.REALISTIC:  "masterpiece, best quality, photorealistic, detailed, cinematic lighting",
}

STYLE_NEGATIVE_MAP = {
    ImageStyle.ANIME:      "lowres, bad anatomy, bad hands, missing fingers, worst quality",
    ImageStyle.WATERCOLOR: "lowres, harsh lines, digital art, worst quality",
    ImageStyle.SKETCH:     "lowres, color, worst quality",
    ImageStyle.REALISTIC:  "lowres, cartoon, anime, worst quality, blurry",
}

# ── 화풍별 AI 모델 매핑 (Replicate) ──────────────────────
STYLE_MODEL_MAP = {
    ImageStyle.ANIME:      "cagliostrolab/animagine-xl-3.1",
    ImageStyle.WATERCOLOR: "stabilityai/stable-diffusion-xl-base-1.0",
    ImageStyle.SKETCH:     "runwayml/stable-diffusion-v1-5",
    ImageStyle.REALISTIC:  "SG161222/Realistic_Vision_V5.1_noVAE",
}


# ── Request / Response ────────────────────────────────────

class ImageGenerateRequest(BaseModel):
    content_id: str
    target: ImageTarget = ImageTarget.SCENE
    character_id: Optional[str] = None       # target=character 시 필수
    style: ImageStyle = ImageStyle.ANIME
    prompt_override: Optional[str] = Field(
        default=None,
        max_length=500,
        description="사용자 직접 프롬프트 (없으면 캐릭터 정보로 자동 생성)",
    )


class ImageGenerateResponse(BaseModel):
    image_url: str
    gem_spent: int
    gem_balance: int
    style: ImageStyle
    is_cached: bool = False   # CDN 캐시 히트 여부


class StyleInfo(BaseModel):
    id: ImageStyle
    label: str
    model: str
    preview_url: Optional[str] = None


STYLE_LIST = [
    StyleInfo(id=ImageStyle.ANIME,      label="애니메이션", model=STYLE_MODEL_MAP[ImageStyle.ANIME]),
    StyleInfo(id=ImageStyle.WATERCOLOR, label="수채화",    model=STYLE_MODEL_MAP[ImageStyle.WATERCOLOR]),
    StyleInfo(id=ImageStyle.SKETCH,     label="스케치",    model=STYLE_MODEL_MAP[ImageStyle.SKETCH]),
    StyleInfo(id=ImageStyle.REALISTIC,  label="실사",      model=STYLE_MODEL_MAP[ImageStyle.REALISTIC]),
]
