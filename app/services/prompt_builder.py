"""
Animagine XL 프롬프트 빌더
캐릭터 내부정보 / 배경 정보를 Stable Diffusion 프롬프트로 변환
"""
from app.models.image import ImageStyle, STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP

# 감정 → 프롬프트 매핑
MOOD_PROMPT_MAP = {
    "neutral":    "neutral expression",
    "happy":      "smile, happy expression",
    "sad":        "sad expression, teary eyes",
    "angry":      "angry expression, furrowed brows",
    "suspicious": "suspicious look, narrowed eyes",
    "nervous":    "nervous expression, anxious",
    "surprised":  "surprised expression, wide eyes",
    "cold":       "cold expression, emotionless",
    "shy":        "shy expression, blushing",
    "confident":  "confident expression, determined look",
}

# 시대 → 배경 프롬프트
ERA_PROMPT_MAP = {
    "ancient":              "ancient setting, stone architecture",
    "medieval":             "medieval setting, castle, stone walls",
    "modern":               "modern setting, contemporary architecture",
    "contemporary":         "contemporary urban setting",
    "near_future":          "near future setting, sleek technology",
    "future":               "futuristic setting, sci-fi",
    "80s":                  "1980s setting, retro aesthetic, neon lights",
    "90s":                  "1990s setting, retro, vintage",
    "china_three_kingdoms": "ancient Chinese setting, Three Kingdoms era, hanfu",
    "korea_three_kingdoms": "ancient Korean setting, Three Kingdoms era, hanbok",
}

TIME_PROMPT_MAP = {
    "dawn":      "dawn, early morning light, soft pink sky",
    "morning":   "morning, bright daylight, clear sky",
    "afternoon": "afternoon, warm sunlight",
    "evening":   "evening, golden hour, sunset",
    "midnight":  "night, moonlight, dark sky, stars",
}

SPECIAL_PROMPT_MAP = {
    "magic":       "magical atmosphere, glowing effects, mystical",
    "fantasy":     "fantasy world, magical elements",
    "apocalypse":  "post-apocalyptic, ruined buildings, dramatic sky",
    "real_history":"historical, realistic period setting",
    "none":        "",
}


class PromptBuilder:

    def build_character_prompt(
        self,
        character_static: dict,
        style: ImageStyle,
    ) -> tuple[str, str]:
        """
        캐릭터 이미지 프롬프트 생성
        Returns: (positive_prompt, negative_prompt)
        """
        stat = character_static

        # 성별 / 연령대
        gender = stat.get("gender", "")
        race = stat.get("race)", "")
        age_group = stat.get("age_group", "")
        if age_group == "중년":
            gender_tag = "middle-aged woman" if gender == "female" else "middle-aged man" if gender == "male" else "middle-aged person"
        elif age_group == "성인":
            gender_tag = "young woman" if gender == "female" else "young man" if gender == "male" else "young person"
        elif age_group == "고령":
            gender_tag = "old woman" if gender == "female" else "old man" if gender == "male" else "old person"
        else:
           gender_tag = "girl" if gender == "female" else "boy" if gender == "male" else "person"
        if race != "human" and race !="":
            gender_tag = gender_tag + " " + race

        # 외모 / 체형
        appearance = stat.get("appearance", "")
        body_type = stat.get("body_type", "")
        skin_tone = stat.get("skin_tone", "")

        # 분위기
        # mood = stat.get("mood", "neutral")
        # mood_tag = MOOD_PROMPT_MAP.get(mood, "neutral expression")
        mood = stat.get("atmosphere", "neutral")

        # 배경 투명 (캐릭터 단독)
        base_tags = [
            gender_tag,
            "solo",
            "transparent background",
            "full body",
            "standing",
        ]

        desc_tags = [t for t in [appearance, body_type, skin_tone, mood] if t]
        style_tag = STYLE_PROMPT_MAP.get(style, STYLE_PROMPT_MAP[ImageStyle.ANIME])

        positive = f"{style_tag}, {', '.join(base_tags)}, {', '.join(desc_tags)}"
        negative = STYLE_NEGATIVE_MAP.get(style, "") + ", background, scenery, multiple people"

        return positive, negative

    def build_background_prompt(
        self,
        background: dict,
        style: ImageStyle,
    ) -> tuple[str, str]:
        """
        배경 이미지 프롬프트 생성
        Returns: (positive_prompt, negative_prompt)
        """
        era = background.get("era", "contemporary")
        time_of_day = background.get("time_of_day", "afternoon")
        special = background.get("special", "none")
        description = background.get("description", "")

        era_tag = ERA_PROMPT_MAP.get(era, "")
        time_tag = TIME_PROMPT_MAP.get(time_of_day, "")
        special_tag = SPECIAL_PROMPT_MAP.get(special, "")
        style_tag = STYLE_PROMPT_MAP.get(style, STYLE_PROMPT_MAP[ImageStyle.ANIME])

        tags = [t for t in [
            style_tag, "background", "scenery", "no humans",
            era_tag, time_tag, special_tag, description[:100],
        ] if t]

        positive = ", ".join(tags)
        negative = STYLE_NEGATIVE_MAP.get(style, "") + ", people, characters, text"

        return positive, negative
