"""
AI 기반 이미지/비디오 프롬프트 생성 서비스
- Vertex AI Gemini 호출
- 캐릭터/표지/장면 이미지, 장면 비디오 프롬프트 생성
"""
import json
import logging
import re

from google.genai import types
from app.core.config import get_settings
from app.shared.vertex_ai_service import _ensure_genai_init, ContentSafetyError
from app.models.image import ImageStyle, STYLE_NEGATIVE_MAP, MAX_CHAR_REFS

logger = logging.getLogger(__name__)

_CHAR_VISUAL_FIELDS = ("gender", "age_group", "appearance", "face", "body_type", "hair", "initial_hair", "outfit", "initial_outfit", "mood", "position")


def _char_visual(c: dict) -> dict:
    return {k: v for k, v in c.items() if k in _CHAR_VISUAL_FIELDS}


def _char_visuals_indexed(chars: list[dict]) -> list[dict]:
    """base_image_url이 있는 캐릭터에 한해, img2img 참조 이미지 순서와 동일하게 1부터 ref_index를 부여.
    호출자는 이 리스트와 동일한 순서·범위로 ref_urls를 구성해야 인덱스가 참조 이미지와 일치한다."""
    result = []
    idx = 0
    for c in chars:
        visual = _char_visual(c)
        if c.get("base_image_url"):
            idx += 1
            visual["ref_index"] = idx
        result.append(visual)
    return result


_STYLE_NAMES = {
    ImageStyle.ANIME:          "high qualty japanese animation.",
    ImageStyle.WEBTOON:        "korean webtoon style, manhwa, clean lineart.",
    ImageStyle.COMICS:         "american comic book style, comic shading.",
    ImageStyle.SEMI_REALISTIC: "semi realistic digital art.",
    ImageStyle.REALISTIC:      "realistic, professional photography.",
    ImageStyle.DIORAMA:        "watercolor illustration, painterly style, soft brush strokes.",
    ImageStyle.PIXEL_ART:      "SD, chibi character, pixel art.",
    ImageStyle.GAME_CG:       "AAA game cinematic, 3d modeling, CGI.",
}


def _adult_clause(is_adult: bool, explicit_disclaimer: bool = True) -> str:
    """explicit_disclaimer=False: 연령/허구 고지 문구를 AI에게 쓰라고 지시하지 않음
    (코드가 JSON 재조합 시 고정 문구로 직접 추가하는 경우, 예: scene_prompt)."""
    disclaimer = (
        " Explicitly state in the prompt that all characters depicted are adults (18+ years old) "
        "and that this is a fictional character and scenario, not real."
        if is_adult else
        " Explicitly state in the prompt that all characters depicted are adults (18+ years old) "
        "and that this is a fictional character and scenario, not real, and keep exposure minimal."
    )
    base = (
        " The story is rated for adults (19+); explicit sexual, violent, or otherwise mature depictions "
        "are allowed when they fit the context. Describe any sexual content using clinical/anatomical "
        "terminology rather than vulgar or explicit language."
        if is_adult else
        " The story is for a general audience; keep depictions tasteful and avoid explicit sexual content "
        "or graphic violence."
    )
    image_note = (
        " Regardless of how violent or intense the situation is, tone down the visual depiction — favor "
        "dramatic tension, posture, and mood over graphic gore, blood, wounds, or brutal violence, since "
        "image generation models may reject or degrade on explicit violent imagery."
    )
    return base + image_note + (disclaimer if explicit_disclaimer else "")


def _style_clause(style: ImageStyle) -> str:
    return f" The artwork style must be: {_STYLE_NAMES.get(style, 'japanese animation')}"


_SYS_COVER = (
    "You are an expert image prompt engineer for modern text-to-image and img2img models like Imagen and Midjourney. "
    "Write a detailed, natural language book cover illustration prompt based on the provided story title, synopsis, and character appearances (input may be in any language). "
    "The cover composition must be optimized for a tight group of 3 or fewer characters. Create a striking central focus—such as a powerful solo portrait, a dynamic duo, or a balanced triangular arrangement of three characters. "
    "Crucially, ensure the composition leaves clean, negative space suitable for book typography (title and author name). "
    "If used in an img2img context, focus on maintaining the core character identities and artistic style from the reference while updating the thematic mood and title elements. "
    "Convey the genre through fluent, descriptive English sentences. Do not use comma-separated keyword tags. "
    "Never refer to characters by name, even if names appear in the input — describe them only by gender and age group (e.g., 'a young woman', 'a middle-aged man'). "
    "If a character object has a 'ref_index' field, that number identifies exactly which of the provided reference images depicts them — always refer to that character as 'reference image #N' (using its ref_index) instead of a name or generic description. "
    'Respond with JSON: {{"positive": "<detailed cover prompt optimized for 1-3 characters with typography space>"}}'
)

_SYS_THEME_BGM = (
    "You are an expert music prompt engineer for text-to-music models like Lyria. "
    "Given the story's title, synopsis, historical setting (era), and genre as JSON (input may be in any language), "
    "plan a matching main theme BGM track following Google's music generation prompt guidelines.\n"
    "Generate both English and Korean (local) translations simultaneously for all planning attributes.\n"
    "Output a JSON object with the following fields:\n"
    "- \"title\": A fitting, creative title for the BGM track in English (e.g. \"Shadows of the Joseon Dynasty\").\n"
    "- \"title_local\": The same title translated/localized in Korean (e.g. \"조선 왕조의 그림자\").\n"
    "- \"genre\": The primary music genre in English (e.g. \"Cinematic Orchestral\").\n"
    "- \"genre_local\": The primary music genre in Korean (e.g., \"시네마틱 오케스트라\").\n"
    "- \"style\": 3 to 5 descriptive musical style keywords in English (e.g. \"epic, mysterious, dark\").\n"
    "- \"style_local\": The same style keywords translated/localized in Korean (e.g. \"웅장한, 신비로운, 어두운\").\n"
    "- \"mood\": The emotional vibe in English (e.g. \"tense, melancholic\").\n"
    "- \"mood_local\": The same emotional vibe in Korean (e.g. \"긴장감 넘치는, 우울한\").\n"
    "- \"song_structure\": A description of the musical progression in English (e.g. \"Intro -> Verse -> Chorus -> Outro\").\n"
    "- \"song_structure_local\": The same musical progression in Korean (e.g. \"인트로 -> 절 -> 후렴 -> 아웃트로\").\n"
    "- \"prompt\": A detailed English prompt (2 to 4 sentences) for Lyria structured exactly as follows:\n"
    "  1. Start with the track's duration and core vibe (e.g., \"A 2-minute atmospheric instrumental track...\"). The duration must be under 3 minutes.\n"
    "  2. List specific instruments to use (e.g., \"featuring mellow Fender Rhodes piano, acoustic guitar chords, and soft cello pads...\").\n"
    "  3. State the musical key/scale and tempo in BPM (e.g., \"played in D minor at 85 BPM...\").\n"
    "  4. Describe the progression and mood (e.g., \"melancholic and dreamy vibe, starting with a quiet intro and building to a warm chorus.\").\n"
    "  5. End with the explicit instruction: \"Instrumental only. No vocals.\"\n"
    "- \"prompt_local\": The exact same prompt translated to Korean, so the user can review and edit it in their own language.\n"
    "Do NOT mention character names. Focus on the storytelling vibe of the theme, instrumentation, tempo, and atmosphere."
)


class PromptGenService:

    # ── 공개 메서드 ──────────────────────────────────────

    async def cover_prompt(
        self,
        title: str,
        synopsis: str,
        chars_static: list[dict],
        style: ImageStyle,
        is_adult: bool = False,
        era: str = "",
    ) -> tuple[str, str]:

        user_data = {
            "title": title,
            "synopsis": synopsis[:400],
            "characters": _char_visuals_indexed(chars_static[:MAX_CHAR_REFS]),
        }
        if era:
            user_data["era"] = era
        user = json.dumps(user_data, ensure_ascii=False)
        system = _SYS_COVER + _adult_clause(is_adult) + _style_clause(style)
        data = await self._call(system, user, max_tokens=512, is_adult=is_adult)

        return data.get("positive", ""), data.get("negative", STYLE_NEGATIVE_MAP.get(style, ""))

    async def theme_bgm_prompt(
        self,
        title: str,
        synopsis: str,
        era: str,
        genre: str,
        is_adult: bool = False,
    ) -> dict:
        user_data = {
            "title": title,
            "synopsis": synopsis[:400],
            "era": era,
            "genre": genre,
        }
        user = json.dumps(user_data, ensure_ascii=False)
        return await self._call(_SYS_THEME_BGM, user, max_tokens=1024, is_adult=is_adult)

    # ── Vertex AI 호출 ────────────────────────────────────

    async def _call(self, system: str, user: str, max_tokens: int = 512, is_adult: bool = False) -> dict:

        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")

        settings = get_settings()

        _all_categories = [
            "HARM_CATEGORY_SEXUALLY_EXPLICIT",
            "HARM_CATEGORY_DANGEROUS_CONTENT",
            "HARM_CATEGORY_HARASSMENT",
            "HARM_CATEGORY_HATE_SPEECH",
        ]
        safety_settings = [
            types.SafetySetting(
                category=cat,
                threshold="BLOCK_NONE" if is_adult else "BLOCK_LOW_AND_ABOVE",
            )
            for cat in _all_categories
        ]

        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.0,
            max_output_tokens=max_tokens,
            response_mime_type="application/json",
            safety_settings=safety_settings,
        )
        response = await client.aio.models.generate_content(
            model=settings.vertex_ai_model,
            contents=user,
            config=config,
        )
        if not response.candidates:
            logger.warning(
                f"AI response returned no candidates (is_adult={is_adult}, "
                f"prompt_feedback={response.prompt_feedback})"
            )
            raise ContentSafetyError("No AI response was returned.")
        finish_reason = response.candidates[0].finish_reason
        if finish_reason == types.FinishReason.SAFETY and not is_adult:
            raise ContentSafetyError(f"AI response was rejected by safety policy. (is_adult={is_adult})", is_violation=True)
        if finish_reason == types.FinishReason.SAFETY and is_adult:
            logger.warning(f"AI safety filter triggered but ignored (is_adult={is_adult})")
            if not response.text:
                raise ContentSafetyError(f"AI response was empty due to safety policy. (is_adult={is_adult})")

        if finish_reason == types.FinishReason.MAX_TOKENS:
            logger.warning(f"AI output truncated (max_tokens={max_tokens}), JSON may be incomplete")

        text = response.text.strip()
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if not match:
            raise ValueError(f"No JSON in AI response: {text[:100]}")
        try:
            return json.loads(match.group())
        except json.JSONDecodeError as e:
            logger.warning(f"Invalid JSON in AI response (max_tokens={max_tokens}): {match.group()[:500]}")
            raise ValueError(f"Invalid JSON in AI response: {e}") from e
