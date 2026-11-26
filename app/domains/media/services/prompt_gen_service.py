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
    ImageStyle.ANIME:          "high quality japanese animation.",
    ImageStyle.WEBTOON:        "korean webtoon style, manhwa, clean lineart.",
    ImageStyle.COMICS:         "american comic book style, comic shading.",
    ImageStyle.SEMI_REALISTIC: "semi realistic digital art.",
    ImageStyle.REAL_ANIME:     "2.5D art blending anime and realism.",
    ImageStyle.REALISTIC:      "realistic, professional photography.",
    ImageStyle.DIORAMA:        "watercolor illustration, painterly style, soft brush strokes.",
    ImageStyle.PIXEL_ART:      "SD, chibi character, pixel art.",
    ImageStyle.GAME_CG:       "AAA game cinematic, 3d modeling, CGI.",
}


# SD 모델 프롬프트의 국적 표현: 혼혈·복합 국적은 얼굴을 엉뚱하게 끌고 가 쓰지 않고, 국적은 한 단어까지만.
# 그 한 단어를 남길지는 그리는 체크포인트마다 다르다(그리기 직전 strip_nationality가 장부를 보고 정한다).
_SDXL_NO_NATIONALITY = (
    " Never write mixed-heritage phrasing (half-..., mixed heritage, X-Y compound nationalities, descent). "
    "If the character data states a nationality, write it as ONE plain word (for mixed heritage, the first one "
    "listed, e.g. Japanese-French -> Japanese); otherwise write none. Always also describe the visible features: "
    "face shape, eye shape (e.g. monolid), skin tone, hair, eye color, build."
)
# 같은 이유로 자체 모델 장면의 화풍 머리말에서도 국적어를 뺀다
_STYLE_NAMES_SDXL = {
    **_STYLE_NAMES,
    ImageStyle.ANIME:   "high quality anime illustration.",
    ImageStyle.WEBTOON: "webtoon style, manhwa, clean lineart.",
    ImageStyle.COMICS:  "comic book style, comic shading.",
}


# 자체 모델(PC의 SDXL txt2img)은 참조 이미지를 받지 않는다. 그럴 때 프롬프트 지시를 이것으로 덮는다.
_SDXL_TXT2IMG_CLAUSE = (
    " IMPORTANT — the target is Stable Diffusion XL text-to-image with NO reference images: ignore any earlier "
    "instruction about reference images or img2img. Describe every character's appearance explicitly in the prompt "
    "(gender, age group, hair color and style, eye color, outfit, expression), and never mention reference images. "
    "Depict exactly one person — this model cannot draw several distinct characters in one image. "
    "Only the single input character appears: mention no other people anywhere, including the opening sentence, "
    "and describe what that one character is doing."
)
# Animagine 같은 애니 SDXL은 문장보다 태그를 잘 따른다
_SDXL_TAGS_CLAUSE = (
    " Write every prompt text — including the opening and each character entry — as comma-separated Danbooru-style "
    "tags only, no sentences, overriding the earlier instruction about sentences (e.g. \"1girl, solo, adult, black hair, bob cut, blunt bangs, grey eyes, cream sweater, "
    "smile, indoors, night\")."
)


# 태그를 잘 따르는 애니 계열 체크포인트로 그리는 화풍(리얼애니 후보도 애니 기반 병합)
_SDXL_TAG_STYLES = {ImageStyle.ANIME, ImageStyle.REAL_ANIME}


def _sdxl_clause(sdxl: bool, style: ImageStyle) -> str:
    if not sdxl:
        return ""
    return _SDXL_TXT2IMG_CLAUSE + _SDXL_NO_NATIONALITY + (_SDXL_TAGS_CLAUSE if style in _SDXL_TAG_STYLES else "")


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



# ── 장면 그림·영상 (2026-11-26 원작 도서관 플레이 세션용으로 되살림) ──
def _collect_char_actions(scene: dict) -> dict[str, list[str]]:
    """장면 dialogue의 캐릭터별 행동(action) 수집 → 자세/행동 표현의 근거 데이터로 사용."""
    action_map: dict[str, list[str]] = {}
    for entry in scene.get("dialogue") or []:
        if not isinstance(entry, dict):
            continue
        cid = entry.get("character_id") or ""
        act = (entry.get("action") or "").strip()
        if cid and act:
            action_map.setdefault(cid, []).append(act)
    return action_map


# 캐릭터에 인종이 명시되지 않았거나 인종을 특정하지 않는 값인 경우 대체할 국적 판단 기준
_GENERIC_RACE_VALUES = {"인류", "인간", "human"}


def _resolve_race(race: str, nationality: str) -> str:
    if not race or race.strip().lower() in _GENERIC_RACE_VALUES:
        return nationality
    return race



_SYS_SCENE = (
    "You are an expert image prompt engineer for instruction-based image editing models like FLUX Kontext (multi-image img2img). "
    "Given a scene and its characters as JSON (input may be in any language), return the building blocks of an "
    "illustration prompt as structured JSON — the final prompt is assembled by code, so fill each field exactly as specified:\n"
    "- \"opening\": one concise English sentence that opens the scene, establishing the location and the characters' "
    "overall action/posture together. Derive this from the input's 'situation' and 'outcome' fields — extract what the "
    "characters are doing and how they are positioned, and where it is happening "
    "(e.g. \"Two students confront each other tensely in a sunlit classroom.\"). Do not describe individual character "
    "appearance (hair, outfit, etc.) here — that goes in the per-character sentences below. Use an empty string if no scene context is given.\n"
    "- \"characters\": one English sentence per input character, in EXACTLY the same order as the input characters array — "
    "do not reorder, merge, add, or omit any. Each sentence describes: mood/expression + gender/age noun + hair + outfit + posture/action "
    "(e.g. \"A smiling young woman with long black hair wearing a blue school uniform, standing by the window.\"). "
    "Each character's posture and current action must be depicted concretely, derived primarily from the scene's 'situation' and 'outcome'. "
    "Use that character's 'action' field, if provided, only as supplementary detail to refine or confirm the posture/expression — not as the primary source. "
    "Hair and outfit must follow the character's current state data provided, even if it differs from a reference image. "
    "Never refer to characters by name, even if names appear in the input — describe them only by gender and age group (e.g., 'a young woman', 'a middle-aged man'). "
    "Do not mention the character's position/placement in the sentence — position labels and reference-image instructions are added automatically from the data.\n"
    'Respond with JSON: {{"opening": "<opening scene sentence>", "characters": ["<sentence per character>", ...]}}'
)

# 장면 프롬프트 최종 조합은 AI가 아닌 코드가 담당한다 (레이아웃/라벨/순서 보장).
# FLUX Kontext 컨벤션: 참조 이미지는 서수("the first image")로 지칭하고,
# 배치는 라벨 블록 대신 지시형 문장("Place ... at the left front of the scene")으로 표현한다.
_ORDINALS = {1: "first", 2: "second", 3: "third", 4: "fourth"}


def _assemble_scene_prompt(data: dict, char_visuals: list[dict], is_adult: bool, style: ImageStyle,
                           sdxl: bool = False) -> str:
    """AI의 구조적 응답(opening + 캐릭터별 문장)을 FLUX Kontext(multi img2img)용 지시형 프롬프트로 조합.

    high quality japanese animation.

    Two students confront each other tensely in a sunlit classroom.

    Place the character from the first image at the left front of the scene: A smiling young woman ...
    """
    if not isinstance(data, dict):
        data = {}
    descs = data.get("characters") or []
    if not isinstance(descs, list):
        descs = [str(descs)]
    opening = (data.get("opening") or "").strip()
    n = len(char_visuals)
    if len(descs) != n:
        logger.warning(f"scene prompt: AI returned {len(descs)} descriptions for {n} characters")

    names = _STYLE_NAMES_SDXL if sdxl else _STYLE_NAMES
    parts: list[str] = [names.get(style, names[ImageStyle.ANIME])]
    if opening:
        if not opening.endswith("."):
            opening += "."
        parts.append(opening)
    for visual, desc in zip(char_visuals, descs):
        if isinstance(desc, dict):          # 모델이 문자열 대신 필드로 나눠 돌려줄 때가 있다
            desc = ", ".join(str(v) for v in desc.values() if v)
        desc = str(desc).strip()
        if not desc:
            continue
        if not desc.endswith("."):
            desc += "."
        position = (visual.get("position") or "").strip().lower()
        ref_index = visual.get("ref_index")
        if ref_index:
            ordinal = _ORDINALS.get(ref_index, f"#{ref_index}")
            lead = f"Place the character from the {ordinal} image"
            if position:
                lead += f" at the {position} of the scene"
            parts.append(f"{lead}: {desc}")
        elif position:
            parts.append(f"Add a new character at the {position} of the scene: {desc}")
        else:
            parts.append(desc)
    # 등장인물 성인/허구 고지 문구는 프롬프트에서 제외 (필요 시 아래 주석 해제)
    # parts.append(
    #     "All characters depicted are adults (18+) years old. Fictional characters and scenario, not real."
    #     + ("" if is_adult else " Keep exposure minimal.")
    # )
    return "\n\n".join(parts)

# 자체 모델(참조 이미지 없는 SDXL txt2img, 1인) 장면 — 덧붙임 지시로는 위 지시문을 이기지 못해 따로 둔다
_SYS_SCENE_SDXL = (
    "You write prompts for Stable Diffusion XL text-to-image. It draws exactly ONE person and gets no reference images. "
    "Given a scene and exactly one character as JSON (input may be in any language), return JSON:\n"
    "- \"opening\": the setting and what this one character is doing there, taken from 'situation' and 'outcome' "
    "(location, time of day, lighting, posture/action). Mention NO other people at all, even if the situation has them.\n"
    "- \"characters\": a list with exactly one plain string describing that character: expression, gender, age group, hair "
    "color and style, eye color, outfit, posture. Follow the character's data for hair and outfit.\n"
    "Output shape: {\"opening\": \"...\", \"characters\": [\"...\"]}\n"
    "Never use names. All output in English."
) + _SDXL_NO_NATIONALITY
_SDXL_SCENE_TAGS = (
    " Write both fields as comma-separated Danbooru-style tags only, no sentences "
    "(e.g. opening \"cafe, window, table, coffee cup, spring, sunlight, sitting, waving\", "
    "character \"1girl, solo, adult, smile, black hair, bob cut, blunt bangs, grey eyes, cream sweater\")."
)


_SYS_VIDEO = (
    "You are an expert AI image and video generation prompt engineer, specialized in image-to-video (I2V) and img2img animation workflows. "
    "Given a scene description and multiple characters in motion (input may be in any language), write a structured prompt that bridges a static keyframe to dynamic video:\n"
    "1. image_prompt: A detailed, natural language prompt for the keyframe. It must perfectly describe the initial visual state, acting as a flawless textual anchor for img2img pipelines. Use strict spatial anchors for multiple characters so each subject remains distinct and structurally aligned with the reference frame. No comma-separated tags.\n"
    "2. video_prompt: A cinematic motion description in English (max 120 words) tailored for image-guided video models. Base each character's motion primarily on that character's 'action' field, if provided — use it as the main source for what movement to depict. Clearly specify how the static characters and environment from the keyframe initiate motion (e.g., 'Starting from the initial frame's composition, Character A slowly turns their head...'). Describe camera movement and simultaneous multi-subject actions while maintaining a coherent multi-agent flow.\n"
    "Never refer to characters by name, even if names appear in the input — describe them only by gender and age group (e.g., 'a young woman', 'a middle-aged man'). "
    "If a character object has a 'ref_index' field, that number identifies exactly which of the provided reference images depicts them — always refer to that character as 'reference image #N' (using its ref_index) instead of a name or generic description. "
    "If a character object has a 'position' field (a combination of left/center/right and front/rear), place them at exactly that spot in the keyframe composition (e.g., at the left front of the frame) — use it as the spatial anchor for that character and do not invent or change placements. "
    "All output must be in English. "
    'Respond with JSON: {{"image_prompt": "<detailed keyframe prompt aligned with the reference structure>", "video_prompt": "<cinematic motion description building upon the keyframe>"}}'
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
        sdxl: bool = False,
    ) -> tuple[str, str]:
        """sdxl=True: 자체 모델(참조 이미지 없는 SDXL txt2img)용 — 인물 외모를 프롬프트에 직접 쓴다."""
        # 자체 모델은 1인만 그린다(여러 인물을 그리면 외모가 섞인다) — 맨 앞 인물만
        chars = chars_static[:1 if sdxl else MAX_CHAR_REFS]
        user_data = {
            "title": title,
            "synopsis": synopsis[:400],
            "characters": [_char_visual(c) for c in chars] if sdxl else _char_visuals_indexed(chars),
        }
        if era:
            user_data["era"] = era
        user = json.dumps(user_data, ensure_ascii=False)
        system = _SYS_COVER + _adult_clause(is_adult) + _style_clause(style) + _sdxl_clause(sdxl, style)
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

    async def scene_prompt(
        self,
        scene: dict,
        chars_info: list[dict],
        style: ImageStyle,
        is_adult: bool = False,
        era: str = "",
        world_state: dict | None = None,
        nationality: str = "",
        sdxl: bool = False,
    ) -> tuple[str, str]:
        """sdxl=True: 자체 모델(참조 이미지 없는 SDXL txt2img)용 — 참조 이미지 번호 없이 외모를 직접 쓴다."""
        ws = world_state or {}
        current_site = ws.get("current_site") or {}
        current_time = ws.get("current_time") or {}
        location_str = " ".join(filter(None, [
            current_site.get("region", ""), current_site.get("place", ""),
        ])) or scene.get("location", "")
        time_period = current_time.get("time_period", "")

        user_data: dict = {
            "situation": scene.get("situation", "")[-500:],
        }
        outcome = (scene.get("outcome_description") or "")[-300:]
        if outcome:
            user_data["outcome"] = outcome
        # 자체 모델은 1인만 그린다(여러 인물을 그리면 외모가 섞인다) — 맨 앞 인물만
        chars_info = chars_info[:1 if sdxl else MAX_CHAR_REFS]
        # 참조 이미지가 있는 캐릭터를 앞에 배치 (stable sort → 상대 순서 유지로 ref_urls 순서와 일치)
        chars_info = sorted(chars_info, key=lambda c: 0 if c.get("base_image_url") else 1)
        action_map = _collect_char_actions(scene)
        char_visuals = [_char_visual(c) for c in chars_info] if sdxl else _char_visuals_indexed(chars_info)
        for visual, char in zip(char_visuals, chars_info):
            race = _resolve_race(char.get("race", ""), nationality)
            if race:
                visual["race"] = race
            actions = action_map.get(char.get("character_id") or "")
            if actions:
                visual["action"] = "; ".join(actions)[:200]
        if char_visuals:
            user_data["characters"] = char_visuals
        if era:
            user_data["era"] = era
        if location_str:
            user_data["location"] = location_str
        if time_period:
            user_data["time_period"] = time_period

        if sdxl:
            system = (_SYS_SCENE_SDXL + _adult_clause(is_adult, explicit_disclaimer=False) + _style_clause(style)
                      + (_SDXL_SCENE_TAGS if style in _SDXL_TAG_STYLES else ""))
        else:
            system = _SYS_SCENE + _adult_clause(is_adult, explicit_disclaimer=False) + _style_clause(style)
        user = json.dumps(user_data, ensure_ascii=False)
        data = await self._call(system, user, max_tokens=2048, is_adult=is_adult)

        positive = _assemble_scene_prompt(data, char_visuals, is_adult, style, sdxl=sdxl)
        return positive, STYLE_NEGATIVE_MAP.get(style, "")

    async def scene_video_prompt(
        self,
        scene: dict,
        chars_info: list[dict],
        style: ImageStyle,
        is_adult: bool = False,
        era: str = "",
        world_state: dict | None = None,
    ) -> tuple[str, str, str]:
        """장면 비디오용 이미지+모션 프롬프트 생성. Returns (image_prompt, video_prompt)"""
        ws = world_state or {}
        current_site = ws.get("current_site") or {}
        current_time = ws.get("current_time") or {}
        location_str = " ".join(filter(None, [
            current_site.get("region", ""), current_site.get("place", ""),
        ])) or scene.get("location", "")
        time_period = current_time.get("time_period", "")

        action_map = _collect_char_actions(scene)
        chars_info = chars_info[:MAX_CHAR_REFS]
        char_visuals = _char_visuals_indexed(chars_info)
        for visual, char in zip(char_visuals, chars_info):
            actions = action_map.get(char.get("character_id") or "")
            if actions:
                visual["action"] = "; ".join(actions)[:200]

        user_data: dict = {
            "situation": scene.get("situation", "")[-500:],
            "characters": char_visuals,
        }
        if era:
            user_data["era"] = era
        if location_str:
            user_data["location"] = location_str
        if time_period:
            user_data["time_period"] = time_period

        user = json.dumps(user_data, ensure_ascii=False)
        system = _SYS_VIDEO + _adult_clause(is_adult, explicit_disclaimer=False) + _style_clause(style)
        data = await self._call(system, user, max_tokens=1024, is_adult=is_adult)

        image_prompt = (data.get("image_prompt") or "").strip()
        if image_prompt:
            # 이미지 스타일을 키프레임 프롬프트 맨 앞에 추가
            image_prompt = f"{_STYLE_NAMES.get(style, 'high quality japanese animation.')}\n\n{image_prompt}"
        # 등장인물 성인/허구 고지 문구는 프롬프트에서 제외 (필요 시 아래 주석 해제)
        # disclaimer = (
        #     "All characters depicted are adults (18+) years old. Fictional characters and scenario, not real."
        #     + ("" if is_adult else " Keep exposure minimal.")
        # )
        # image_prompt = f"{image_prompt}\n\n{disclaimer}" if image_prompt else disclaimer

        return (
            image_prompt,
            data.get("video_prompt", scene.get("situation", "")[-200:]),
        )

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
