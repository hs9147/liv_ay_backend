"""
Animagine XL 프롬프트 빌더
캐릭터 내부정보 / 배경 정보를 Stable Diffusion 프롬프트로 변환
"""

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