from pydantic import BaseModel
from typing import Optional
from enum import Enum
from app.core.config import get_settings


class ImageStyle(str, Enum):
    ANIME = "anime"
    WEBTOON = "webtoon"
    SEMI_REALISTIC = "semi_realistic"
    REAL_ANIME = "real_anime"    # 리얼애니: 애니+실사 혼합 2.5D
    REALISTIC = "realistic"
    COMICS = "comics"
    DIORAMA = "diorama"
    PIXEL_ART = "pixel_art"
    GAME_CG = "game_cg"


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
    CLOSEUP = "closeup"
    BACKGROUND = "background"


MAX_CHAR_REFS = 4   # img2img 및 AI 프롬프트에 전달하는 최대 캐릭터 수


# ── 화풍별 Animagine XL 프롬프트 수식어 ───────────────────
STYLE_PROMPT_MAP = {
    ImageStyle.ANIME:          "masterpiece, best quality, anime style, vibrant colors",
    ImageStyle.WEBTOON:        "masterpiece, best quality, webtoon style, clean lines, flat colors, illustration",
    ImageStyle.SEMI_REALISTIC: "masterpiece, best quality, semi-realistic, detailed, soft shading",
    ImageStyle.REAL_ANIME:     "masterpiece, best quality, realistic, 2.5D, anime, detailed face, soft shading",
    ImageStyle.REALISTIC:      "masterpiece, best quality, photorealistic, detailed, cinematic lighting",
}

STYLE_NEGATIVE_MAP = {
    ImageStyle.ANIME:          "lowres, bad anatomy, bad hands, missing fingers, worst quality, text, watermark, signature",
    ImageStyle.WEBTOON:        "lowres, painterly, realistic, worst quality, text, watermark, signature",
    ImageStyle.SEMI_REALISTIC: "lowres, fully cartoon, worst quality, blurry, text, watermark, signature",
    ImageStyle.REAL_ANIME:     "lowres, worst quality, blurry, manga, comic, monochrome, text, watermark, signature",
    ImageStyle.REALISTIC:      "lowres, cartoon, anime, worst quality, blurry, text, watermark, signature",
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
        # 평소 공급자(Vertex·fal)는 화풍을 프롬프트 문구로만 받아 모델이 따로 없다 — 세미리얼 모델 id를 보인다
        StyleInfo(id=ImageStyle.REAL_ANIME,     label="리얼애니", model=s.image_model_semi_realistic),
        StyleInfo(id=ImageStyle.REALISTIC,      label="리얼",     model=s.image_model_realistic),
        StyleInfo(id=ImageStyle.DIORAMA,        label="회화",     model=s.image_model_diorama),
        StyleInfo(id=ImageStyle.PIXEL_ART,      label="픽셀아트", model=s.image_model_pixel_art),
        StyleInfo(id=ImageStyle.GAME_CG,        label="게임CG", model=s.image_model_game_cg),
    ]
