"""
AI 기반 이미지/비디오 프롬프트 생성 서비스
- Vertex AI Gemini 호출
- 캐릭터/표지/장면 이미지, 장면 비디오 프롬프트 생성
- AI 실패 시 template 폴백
"""
import asyncio
import json
import logging
import re
from functools import partial

from app.models.image import ImageStyle, STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP, MAX_CHAR_REFS
from app.services.prompt_builder import PromptBuilder

logger = logging.getLogger(__name__)

_STYLE_NAMES = {
    ImageStyle.ANIME:          "anime",
    ImageStyle.WEBTOON:        "webtoon (Korean manhwa)",
    ImageStyle.SEMI_REALISTIC: "semi-realistic illustration",
    ImageStyle.REALISTIC:      "photorealistic",
}

_SYS_CHARACTER = (
    "You are a Stable Diffusion prompt engineer for {style} illustrations. "
    "Given character static info as JSON (input may be in any language), write concise comma-separated English tag prompts. "
    "Focus strictly on visual appearance: hair color/style, eye color, skin tone, outfit, expression. "
    "Never include story context, names, or abstract personality traits. "
    "Do NOT include: solo, white background, full body — these are added automatically. "
    "All tags must be in English. "
    'Respond with JSON: {{"positive": "<appearance tags only>", "negative": "<tags>"}}'
)

_SYS_COVER = (
    "You are a Stable Diffusion prompt engineer. "
    "Write a book cover illustration prompt given story title, synopsis, and character appearances (input may be in any language). "
    "Convey genre and atmosphere. Include composition (e.g. 'dramatic close-up'), lighting, and mood. "
    "All tags must be in English. "
    'Respond with JSON: {{"positive": "<tags>", "negative": "<tags>"}}'
)

_SYS_SCENE = (
    "You are a Stable Diffusion prompt engineer. "
    "Write an illustration prompt for a scene (input may be in any language). "
    "Given location, situation description, and characters present, include: "
    "composition, lighting, atmosphere, background details, character count tags (e.g. '2girls'). "
    "All tags must be in English. "
    'Respond with JSON: {{"positive": "<tags>", "negative": "<tags>"}}'
)

_SYS_VIDEO = (
    "You are a Stable Diffusion + video generation prompt engineer. "
    "Given a scene description and characters (input may be in any language), write: "
    "1. image_positive: Stable Diffusion prompt for the key frame (comma-separated English tags, include composition, lighting, atmosphere). "
    "2. negative: shared negative prompt tags in English. "
    "3. video_prompt: Cinematic motion description in English — camera movement, character actions, atmosphere changes (plain sentences, max 120 words). "
    "All output must be in English. "
    'Respond with JSON: {{"image_positive": "<tags>", "negative": "<tags>", "video_prompt": "<sentences>"}}'
)


class PromptGenService:
    def __init__(self):
        self._fallback = PromptBuilder()

    # ── 공개 메서드 ──────────────────────────────────────

    async def character_prompt(
        self, static: dict, style: ImageStyle
    ) -> tuple[str, str]:
        system = _SYS_CHARACTER.format(style=_STYLE_NAMES.get(style, "anime"))
        user = json.dumps(
            {k: v for k, v in static.items()
             if k in ("gender", "appearance", "face", "body_type", "initial_hair", "initial_outfit", "hair", "outfit")},
            ensure_ascii=False,
        )
        try:
            data = await self._call(system, user, max_tokens=256)
            gender = static.get("gender", "")
            gender_tag = "1girl" if gender == "female" else "1boy" if gender == "male" else "1person"
            style_tag = STYLE_PROMPT_MAP.get(style, "")
            pos = f"{style_tag}, {gender_tag}, solo, white background, full body, standing, {data['positive']}"
            return pos.strip(", "), data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))
        except Exception as e:
            logger.warning(f"AI character prompt failed, using fallback: {e}")
            return self._fallback.build_character_prompt(static, static, style)

    async def cover_prompt(
        self,
        title: str,
        synopsis: str,
        chars_static: list[dict],
        style: ImageStyle,
    ) -> tuple[str, str]:
        user = json.dumps({
            "title": title,
            "synopsis": synopsis[:400],
            "characters": [
                {k: v for k, v in c.items()
                 if k in ("gender", "appearance", "hair", "initial_hair", "outfit", "initial_outfit")}
                for c in chars_static[:MAX_CHAR_REFS]
            ],
            "style": _STYLE_NAMES.get(style, "anime"),
        }, ensure_ascii=False)
        try:
            data = await self._call(_SYS_COVER, user, max_tokens=300)
            pos = f"{STYLE_PROMPT_MAP.get(style, '')}, {data['positive']}"
            return pos.strip(", "), data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))
        except Exception as e:
            logger.warning(f"AI cover prompt failed, using fallback: {e}")
            style_tag = STYLE_PROMPT_MAP.get(style, "")
            return f"{style_tag}, book cover art, dramatic composition, cinematic lighting", STYLE_NEGATIVE_MAP.get(style, "")

    async def scene_prompt(
        self,
        scene: dict,
        chars_info: list[dict],
        style: ImageStyle,
    ) -> tuple[str, str]:
        user = json.dumps({
            "situation": scene.get("situation", "")[:300],
            "location": scene.get("location", ""),
            "characters": [
                {k: v for k, v in c.items()
                 if k in ("gender", "appearance", "hair", "initial_hair", "outfit", "initial_outfit")}
                for c in chars_info[:MAX_CHAR_REFS]
            ],
            "style": _STYLE_NAMES.get(style, "anime"),
        }, ensure_ascii=False)
        try:
            data = await self._call(_SYS_SCENE, user, max_tokens=300)
            pos = f"{STYLE_PROMPT_MAP.get(style, '')}, {data['positive']}"
            return pos.strip(", "), data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))
        except Exception as e:
            logger.warning(f"AI scene prompt failed, using fallback: {e}")
            return _simple_scene_prompt(scene, style)

    async def scene_video_prompt(
        self,
        scene: dict,
        chars_info: list[dict],
        style: ImageStyle,
    ) -> tuple[str, str, str]:
        """장면 비디오용 이미지+모션 프롬프트 생성. Returns (image_positive, negative, video_prompt)"""
        user = json.dumps({
            "situation": scene.get("situation", "")[:300],
            "location": scene.get("location", ""),
            "characters": [
                {k: v for k, v in c.items()
                 if k in ("gender", "appearance", "hair", "initial_hair", "outfit", "initial_outfit")}
                for c in chars_info[:MAX_CHAR_REFS]
            ],
            "style": _STYLE_NAMES.get(style, "anime"),
        }, ensure_ascii=False)
        try:
            data = await self._call(_SYS_VIDEO, user, max_tokens=400)
            pos = f"{STYLE_PROMPT_MAP.get(style, '')}, {data['image_positive']}"
            return (
                pos.strip(", "),
                data.get("negative", STYLE_NEGATIVE_MAP.get(style, "")),
                data.get("video_prompt", scene.get("situation", "")[:200]),
            )
        except Exception as e:
            logger.warning(f"AI video prompt failed, using fallback: {e}")
            img_pos, neg = _simple_scene_prompt(scene, style)
            return img_pos, neg, scene.get("situation", "")[:200]

    # ── Vertex AI 호출 ────────────────────────────────────

    async def _call(self, system: str, user: str, max_tokens: int = 300) -> dict:
        from vertexai.generative_models import GenerativeModel
        from app.core.config import get_settings
        from app.services.vertex_ai_service import _ensure_vertexai_init

        _ensure_vertexai_init()
        settings = get_settings()
        model = GenerativeModel(
            model_name=settings.vertex_ai_model,
            system_instruction=system,
        )
        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(
            None,
            partial(
                model.generate_content,
                user,
                generation_config={
                    "temperature": 0.4,
                    "max_output_tokens": max_tokens,
                    "response_mime_type": "application/json",
                },
            ),
        )
        text = response.text.strip()
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if not match:
            raise ValueError(f"No JSON in AI response: {text[:100]}")
        try:
            return json.loads(match.group())
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in AI response: {e}") from e


def _simple_scene_prompt(scene: dict, style: ImageStyle) -> tuple[str, str]:
    style_tag = STYLE_PROMPT_MAP.get(style, "")
    location = scene.get("location", "")
    # location may be Korean — omit raw text; use generic fallback
    base = f"{style_tag}, illustration, indoor scene" if not location else f"{style_tag}, illustration scene"
    return base, STYLE_NEGATIVE_MAP.get(style, "")
