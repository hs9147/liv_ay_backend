from pydantic import BaseModel, Field
from typing import Optional
from enum import Enum
from app.core.config import get_settings


class ImageStyle(str, Enum):
    ANIME = "anime"
    WEBTOON = "webtoon"
    SEMI_REALISTIC = "semi_realistic"
    REALISTIC = "realistic"
    COMICS = "comics"
    DIORAMA = "diorama"
    PIXEL_ART = "pixel_art"


class ImageProvider(str, Enum):
    SDWEBUI = "sdwebui"    # 개발
    REPLICATE = "replicate"    # 초기 운영안 1
    FAL = "fal"                # 초기 운영안 2
    HUGGINGFACE = "huggingface"  # 본격 운영
    VERTEX = "vertex"  # 시험 운영


class ImageTarget(str, Enum):
    CHARACTER = "character"
    COVER = "cover"
    SCENE = "scene"


MAX_CHAR_REFS = 3   # img2img 및 AI 프롬프트에 전달하는 최대 캐릭터 수


# ── 화풍별 Animagine XL 프롬프트 수식어 ───────────────────
# STYLE_PROMPT_MAP = {
#     ImageStyle.ANIME:          "masterpiece, best quality, anime style, vibrant colors",
#     ImageStyle.WEBTOON:        "masterpiece, best quality, webtoon style, clean lines, flat colors, illustration",
#     ImageStyle.SEMI_REALISTIC: "masterpiece, best quality, semi-realistic, detailed, soft shading",
#     ImageStyle.REALISTIC:      "masterpiece, best quality, photorealistic, detailed, cinematic lighting",
# }

# STYLE_NEGATIVE_MAP = {
#     ImageStyle.ANIME:          "lowres, bad anatomy, bad hands, missing fingers, worst quality",
#     ImageStyle.WEBTOON:        "lowres, painterly, realistic, worst quality",
#     ImageStyle.SEMI_REALISTIC: "lowres, fully cartoon, worst quality, blurry",
#     ImageStyle.REALISTIC:      "lowres, cartoon, anime, worst quality, blurry",
# }

STYLE_PROMPT_MAP = {
    ImageStyle.ANIME:          "japanese animation style",
    ImageStyle.WEBTOON:        "illustration",
    ImageStyle.SEMI_REALISTIC: "semi-realistic",
    ImageStyle.REALISTIC:      "photo-realistic",
    ImageStyle.COMICS:         "american comics illustration style",
    ImageStyle.DIORAMA:        "Diorama style with figures",
    ImageStyle.PIXEL_ART:      "2d pixel art style",
}

STYLE_NEGATIVE_MAP = {
    ImageStyle.ANIME:          "",
    ImageStyle.WEBTOON:        "",
    ImageStyle.SEMI_REALISTIC: "",
    ImageStyle.REALISTIC:      "",
    ImageStyle.COMICS:         "",
    ImageStyle.DIORAMA:        "",
    ImageStyle.PIXEL_ART:      "",
}


# ── 화풍별 AI 모델 매핑 (Replicate) ──────────────────────
STYLE_MODEL_MAP = {
    ImageStyle.ANIME:          "cagliostrolab/animagine-xl-3.1",
    ImageStyle.WEBTOON:        "stabilityai/stable-diffusion-xl-base-1.0",
    ImageStyle.SEMI_REALISTIC: "runwayml/stable-diffusion-v1-5",
    ImageStyle.REALISTIC:      "SG161222/Realistic_Vision_V5.1_noVAE",
    ImageStyle.COMICS:         "stabilityai/stable-diffusion-xl-base-1.0",
    ImageStyle.DIORAMA:        "stabilityai/stable-diffusion-xl-base-1.0",
    ImageStyle.PIXEL_ART:      "stabilityai/stable-diffusion-xl-base-1.0",

}


# ── Request / Response ────────────────────────────────────

class ImageGenerateRequest(BaseModel):
    content_id: str
    character_id: str
    style: ImageStyle = ImageStyle.ANIME


class ImageGenerateResponse(BaseModel):
    image_url: str
    gem_spent: int
    gem_balance: int
    style: ImageStyle


class CoverGenRequest(BaseModel):
    content_id: str
    character_ids: list[str] = []
    style: ImageStyle = ImageStyle.ANIME


class StyleInfo(BaseModel):
    id: ImageStyle
    label: str
    model: str
    preview_url: Optional[str] = None


def get_style_list() -> list[StyleInfo]:
    s = get_settings()
    return [
        StyleInfo(id=ImageStyle.ANIME,          label="애니",     model=s.image_model_anime),
        StyleInfo(id=ImageStyle.WEBTOON,        label="웹툰",     model=s.image_model_webtoon),
        StyleInfo(id=ImageStyle.COMICS,         label="코믹스",   model=s.image_model_comics),
        StyleInfo(id=ImageStyle.SEMI_REALISTIC, label="세미리얼", model=s.image_model_semi_realistic),
        StyleInfo(id=ImageStyle.REALISTIC,      label="리얼",     model=s.image_model_realistic),
        StyleInfo(id=ImageStyle.DIORAMA,        label="디오라마", model=s.image_model_diorama),
        StyleInfo(id=ImageStyle.PIXEL_ART,      label="픽셀 아트", model=s.image_model_pixel_art),
    ]
