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

_CHAR_VISUAL_FIELDS = ("gender", "appearance", "face", "body_type", "hair", "initial_hair", "outfit", "initial_outfit")


def _char_visual(c: dict) -> dict:
    return {k: v for k, v in c.items() if k in _CHAR_VISUAL_FIELDS}

_STYLE_NAMES = {
    ImageStyle.ANIME:          "anime",
    ImageStyle.WEBTOON:        "webtoon (Korean cartoon)",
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
    'Respond with JSON: {{"positive": "<tags>", "negative": "<tags>"}}'
)

_SYS_COVER = (
    "You are an expert image prompt engineer for modern text-to-image and img2img models like Imagen and Midjourney. "
    "Write a detailed, natural language book cover illustration prompt based on the provided story title, synopsis, and character appearances (input may be in any language). "
    "The cover composition must be optimized for a tight group of 3 or fewer characters. Create a striking central focus—such as a powerful solo portrait, a dynamic duo, or a balanced triangular arrangement of three characters. "
    "Crucially, ensure the composition leaves clean, negative space suitable for book typography (title and author name). "
    "If used in an img2img context, focus on maintaining the core character identities and artistic style from the reference while updating the thematic mood and title elements. "
    "Convey the genre through fluent, descriptive English sentences. Do not use comma-separated keyword tags. "
    'Respond with JSON: {{"positive": "<detailed cover prompt optimized for 1-3 characters with typography space>", "negative": "<cluttered composition, more than 3 people, text, labels, low quality>"}}'
)

_SYS_SCENE = (
    "You are an expert image prompt engineer for modern text-to-image and img2img models. "
    "Write a detailed, natural language illustration prompt for a specific scene, heavily optimized for visual continuity and img2img workflows (input may be in any language). "
    "Given the location, situation, and the characters present, you must clearly separate the 'constants' (elements to preserve) from the 'variables' (elements to change) based on the reference context:\n"
    "[img2img & Continuity Rules]:\n"
    "- Maintain strict continuity for character identities (hair, face, key clothing traits) and the overall camera perspective from the source context.\n"
    "- Clearly describe the precise changes in action, lighting, or background without contradicting the source image's underlying layout.\n"
    "- Meticulously orchestrate the physical arrangement of multiple characters using spatial anchors (e.g., 'On the left...', 'In the foreground...') to prevent visual trait bleeding or layout confusion during the image-to-image transition.\n"
    "Avoid comma-separated keyword lists. Write a rich, cohesive narrative description in English. "
    'Respond with JSON: {{"positive": "<detailed descriptive prompt specifying continuity and layout-compliant changes>", "negative": "<merged traits, chaotic arrangement, breaking character continuity, structural contradiction>"}}'
)

_SYS_VIDEO = (
    "You are an expert AI image and video generation prompt engineer, specialized in image-to-video (I2V) and img2img animation workflows. "
    "Given a scene description and multiple characters in motion (input may be in any language), write a structured prompt that bridges a static keyframe to dynamic video:\n"
    "1. image_positive: A detailed, natural language prompt for the keyframe. It must perfectly describe the initial visual state, acting as a flawless textual anchor for img2img pipelines. Use strict spatial anchors for multiple characters so each subject remains distinct and structurally aligned with the reference frame. No comma-separated tags.\n"
    "2. negative: Specific elements to avoid, strictly focusing on preventing chaotic multi-character distortions, breaking character consistency, or introducing unintended structural morphing during generation.\n"
    "3. video_prompt: A cinematic motion description in English (max 120 words) tailored for image-guided video models. Clearly specify how the static characters and environment from the keyframe initiate motion (e.g., 'Starting from the initial frame's composition, Character A slowly turns their head...'). Describe camera movement and simultaneous multi-subject actions while maintaining a coherent multi-agent flow.\n"
    "All output must be in English. "
    'Respond with JSON: {{"image_positive": "<detailed keyframe prompt aligned with the reference structure>", "negative": "<avoided elements, chaotic motion, broken continuity>", "video_prompt": "<cinematic motion description building upon the keyframe>"}}'
)

class PromptGenService:
    def __init__(self):
        self._fallback = PromptBuilder()

    # ── 공개 메서드 ──────────────────────────────────────

    async def character_prompt(
        self, static: dict, style: ImageStyle
    ) -> tuple[str, str]:
        system = _SYS_CHARACTER.format(style=_STYLE_NAMES.get(style, "anime"))
        user = json.dumps(_char_visual(static), ensure_ascii=False)
        try:
            data = await self._call(system, user, max_tokens=512)
            gender = static.get("gender", "")
            gender_tag = "1girl" if gender == "female" else "1boy" if gender == "male" else "1person"
            pos = f"{STYLE_PROMPT_MAP.get(style, '')}, {gender_tag}, solo, white background, full body, standing, {data['positive']}".strip(", ")
            return pos, data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))
        except Exception as e:
            logger.warning(f"AI character prompt failed, using fallback: {e}")
            return self._fallback.build_character_prompt(static, style)

    async def scene_prompt(
        self,
        scene: dict,
        chars_info: list[dict],
        style: ImageStyle,
    ) -> tuple[str, str]:
        user = json.dumps({
            "situation": scene.get("situation", "")[:500],
            "location": scene.get("location", ""),
            "characters": [_char_visual(c) for c in chars_info[:MAX_CHAR_REFS]],
            "style": _STYLE_NAMES.get(style, "anime"),
        }, ensure_ascii=False)
        try:
            data = await self._call(_SYS_SCENE, user, max_tokens=512)
            return data.get("positive", ""), data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))
        except Exception as e:
            logger.warning(f"AI scene prompt failed, using fallback: {e}")
            return _simple_scene_prompt(scene, style)
            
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
            "characters": [_char_visual(c) for c in chars_static[:MAX_CHAR_REFS]],
            "style": _STYLE_NAMES.get(style, "anime"),
        }, ensure_ascii=False)
        try:
            data = await self._call(_SYS_COVER, user, max_tokens=512)
            return data.get("positive", ""), data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))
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
            "situation": scene.get("situation", "")[:500],
            "location": scene.get("location", ""),
            "characters": [_char_visual(c) for c in chars_info[:MAX_CHAR_REFS]],
            "style": _STYLE_NAMES.get(style, "anime"),
        }, ensure_ascii=False)
        try:
            data = await self._call(_SYS_SCENE, user, max_tokens=512)
            return data.get("positive", ""), data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))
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
            "situation": scene.get("situation", "")[:500],
            "location": scene.get("location", ""),
            "characters": [_char_visual(c) for c in chars_info[:MAX_CHAR_REFS]],
            "style": _STYLE_NAMES.get(style, "anime"),
        }, ensure_ascii=False)
        try:
            data = await self._call(_SYS_VIDEO, user, max_tokens=512)
            return (
                data.get("image_positive", ""),
                data.get("image_negative", STYLE_NEGATIVE_MAP.get(style, "")),
                data.get("video_prompt", scene.get("situation", "")[:200]),
            )
        except Exception as e:
            logger.warning(f"AI video prompt failed, using fallback: {e}")
            img_pos, neg = _simple_scene_prompt(scene, style)
            return img_pos, neg, scene.get("situation", "")[:200]

    # ── Vertex AI 호출 ────────────────────────────────────

    async def _call(self, system: str, user: str, max_tokens: int = 512) -> dict:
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
