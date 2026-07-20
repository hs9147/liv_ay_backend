"""
에피소드 생성 서비스

1차 호출로 에피소드 텍스트를 생성하고, 2차 호출로 생성된 텍스트에서
사건 + 신규 인물 + 관계를 추출한다. 텍스트(긴 분량)와 추출 결과를 분리해
토큰 한도로 인한 신규 인물 누락을 방지한다.
"""
import logging
import re
from typing import Optional

from pydantic import BaseModel

from app.core.config import get_settings
from app.domains.content.services.scene_event_extract_service import (
    _call_ai,
    _get_char_ref,
    _parse_json,
)

logger = logging.getLogger(__name__)

_SENTENCE_END = re.compile(r'[.。!！?？…」』""\n]\s*')


def split_episode_into_chunks(text: str, n: int = 5) -> list[tuple[int, str]]:
    """텍스트를 n등분하되 문장 경계에서 분할. 반환: [(offset_within_text, chunk_text), ...]"""
    if not text or n <= 0:
        return []
    if n == 1:
        return [(0, text)]

    target_size = len(text) / n
    chunks: list[tuple[int, str]] = []
    start = 0

    for i in range(n - 1):
        ideal = int(target_size * (i + 1))
        best = ideal
        # ideal 위치 이후에서 가장 가까운 문장 끝 탐색
        m = _SENTENCE_END.search(text, ideal)
        if m and m.end() - ideal < target_size * 0.4:
            best = m.end()
        else:
            # 이전 방향으로 탐색
            for match in _SENTENCE_END.finditer(text, max(start, ideal - int(target_size * 0.4)), ideal):
                best = match.end()
        if best <= start:
            best = ideal
        chunks.append((start, text[start:best]))
        start = best

    chunks.append((start, text[start:]))
    return [(off, chunk) for off, chunk in chunks if chunk]


def _episode_model() -> str | None:
    s = get_settings()
    return s.ai_model_episode or s.vertex_ai_model


# ── 구조화 출력 스키마 ──────────────────────────────────────────

class _CharStatic(BaseModel):
    intro: str = ""
    gender: str = ""
    age_group: str = ""
    voice_tone: str = ""
    race: str = ""
    personality: str = ""
    job: str = ""
    appearance: str = ""
    atmosphere: str = ""
    speech_style: str = ""
    talent: str = ""

class _CharBehavioral(BaseModel):
    background: str = ""
    values: str = ""
    restrictions: str = ""
    desires: str = ""
    abilities: str = ""
    trauma: str = ""
    secret: str = ""
    hidden: str = ""
    forbidden: str = ""

class _NewCharacter(BaseModel):
    full_name: str = ""
    given_name: str = ""
    surname: str = ""
    alias: list[str] = []
    static: Optional[_CharStatic] = None
    behavioral: Optional[_CharBehavioral] = None
    is_protagonist: bool = False

class _Event(BaseModel):
    name: str = ""
    summary: str = ""
    priority: int = 1
    required_characters: list[str] = []
    forbidden_characters: list[str] = []
    character_states: list[dict] = []
    character_relations: list[dict] = []
    character_locations: list[dict] = []
    current_time: str = ""
    event_results: list[dict] = []
    stage_range: list[int] = []  # 0~6 정수 척도
    world_state: Optional[dict] = None

class _Relationship(BaseModel):
    char_a: str
    char_b: str
    affection: int = 0
    hostility: int = 0
    trust: int = 0
    fear: int = 0

class EpisodeTextSchema(BaseModel):
    episode_title: str = ""
    episode_text: str

class EpisodeExtractSchema(BaseModel):
    new_characters: list[_NewCharacter] = []
    relationships: list[_Relationship] = []
    event: Optional[_Event] = None


EPISODE_GEN_SYSTEM = """You are an episode writer for an interactive novel.

Rules:
- Write the episode based on the given synopsis and setting.
- The episode is a narrative scene of roughly 4000 characters (Korean-equivalent length) that includes character dialogue and actions.
- Narrate in third-person omniscient point of view.
- Structure the scene to follow the arc: introduction → development → crisis → climax → resolution.
- Keep a balanced ratio of dialogue to narration; do not let either dominate.
- Refer to characters by name instead of personal pronouns (he/she, etc.).
- When a character not in the [Existing character list] appears for the first time in this episode, include a description of their appearance/impression (looks, expression, atmosphere) at that first appearance.
- episode_title: write a subtitle within 15 characters that condenses the episode's content.
- If the recent story contains separators in the form "### subtitle", each marks the boundary of a previous episode; use them to continue naturally into the new episode.
- Carry over the characters and events of previous episodes naturally.
- If a user direction is given, develop the story in that direction.
- End the episode with a lingering note that can lead into the next installment."""


EPISODE_EXTRACT_SYSTEM = """You are an analyst who extracts events, new characters, and relationship info from a novel episode as structured JSON.

New character extraction rules:
- From the given episode text, extract every character not present in the [Existing character list] (exclude existing characters).
- Identity: extract only full_name (surname + given name, e.g., "김민준"), given_name (given name only), surname (surname only), and alias (list of nicknames/pet names — proper nouns that uniquely identify one specific individual). Omit keys not confirmed in the text. Do NOT extract forms of address (호칭).
- Do not decide yourself whether a character is the same person as another one you extracted or an existing character — extract each name occurrence with its identity fields as observed; same-person matching is handled separately after extraction.
- static: include only what is stated or strongly implied. Omit empty-string fields.
  - intro: a one-sentence character introduction within 100 characters. Do not state abilities or secrets directly.
  - gender: "male" | "female" | "unknown"
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령" (child | teen | young adult | adult | middle-aged | elderly — always output the exact Korean token)
  - voice_tone: "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비" (lively | cold | affectionate | frail | calm | rough | refined | mysterious — always output the exact Korean token)
  - race: species (only for non-humans; omit for humans or when unspecified)
  - personality, job, appearance, atmosphere, speech_style, talent: strings
- behavioral: include only what is stated or strongly implied. Omit empty-string fields.
  - background: personal history/backstory
  - values, restrictions, desires, abilities, trauma: strings
  - secret: a secret that may be revealed during play
  - hidden: internal information known only to the AI
  - forbidden: absolutely prohibited actions

Relationship extraction rules:
- If a new character has a relationship with an existing character, set initial relationship values.
- affection/hostility/trust/fear are integers between 0 and 100. Neutral is 0. Omit zero values.

Event extraction rules:
- Extract the single core event that occurs in the episode.
- name: event name within 20 characters
- summary: summary of the whole event within 100 characters
- priority: integer 0(urgent)|1(main)|2(sub)|3(daily). 0 for must-fire-first events, 1 for core story events, 2 for supporting events, 3 for background/daily events.
- stage_range: [narrative stage of the first scene, narrative stage of the last scene] (integers 0-6: 0=not started 1=introduction 2=development 3=crisis 4=climax 5=resolution 6=finished)
- required_characters: names of characters required for the event to occur
- forbidden_characters: names of characters whose presence prevents the event (or [])
- character_states: character-state occurrence conditions [{character_name, stat, min_value, max_value}] (or [])
  stat values: joy|anger|sadness|pleasure|stamina|reason|will|injury|stress|fatigue
    (emotions: joy/anger/sadness/pleasure; energy: stamina/reason/will [0:depleted - 100:full]; impairments: injury/stress/fatigue [0:none - 100:severe])
  min_value/max_value: integers between 0 and 100
- character_relations: character-relationship occurrence conditions [{char_a, char_b, relation, min_value, max_value}] (or [])
  relation values: affection|hostility|trust|fear
  min_value/max_value: integers between 0 and 100
- character_locations: character-location occurrence conditions [{character_name, location_keyword}] (or [])
- current_time: time keyword for when the event occurs (e.g., night, morning, summer; empty string if none)
- event_results: outcome conditions triggered when another event completes (stage 6) [{event_id, event_name, stage, result}] (or [])
- world_state: state of the world at the time of the event {era, period, region, place, ...} (or null)"""


class EpisodeGenService:

    async def generate_episode(
        self,
        synopsis: str,
        era: str,
        background_description: str,
        episode_number: int,
        characters: list[dict],
        previous_events: list[dict],
        user_direction: str,
        source_language: str,
        recent_context: str = "",
        existing_character_names: list[str] | None = None,
        is_adult: bool = False,
    ) -> dict:
        adult_note = (
            "\n\n[Adult content allowed: explicit adult expression is permitted]"
            if is_adult
            else "\n\n[Content rating 15 and under: no violence, gore, sexual content, profanity, or drug use; keep the narrative wholesome and age-appropriate]"
        )
        system_prompt = EPISODE_GEN_SYSTEM + adult_note

        parts = []
        if not recent_context and synopsis:
            parts.append(f"Synopsis: {synopsis}")
        parts.append(f"Era/Setting: {era}")
        if background_description:
            parts.append(f"Setting description: {background_description}")

        char_lines = []
        if characters:
            for c in characters:
                s = c.get("static") or {}
                b = c.get("behavioral") or {}
                name = s.get("name") or c.get("name", "")
                if not name:
                    continue
                fields = {k: v for k, v in s.items() if v and k != "name"}
                fields.update({k: v for k, v in b.items() if v})
                if fields:
                    detail = ", ".join(f"{k}={v}" for k, v in fields.items())
                    char_lines.append(f"- {name}: {detail}")
                else:
                    char_lines.append(f"- {name}")
            if char_lines:
                parts.append("Characters:\n" + "\n".join(char_lines))

        if existing_character_names:
            parts.append(f"[Existing character list]: {', '.join(existing_character_names)}")

        if recent_context:
            parts.append(f"Recent story:\n{recent_context}")

        if previous_events:
            event_lines = []
            for ev in previous_events:
                name = ev.get("name", "")
                desc = ev.get("description", "")
                event_lines.append(f"- {name}: {desc}" if desc else f"- {name}")
            parts.append("Previous events:\n" + "\n".join(event_lines))

        if user_direction:
            parts.append(f"User direction: {user_direction}")

        parts.append(f"Write episode #{episode_number}, roughly 4000 characters long.")
        # 프롬프트가 영어이므로 ko를 포함해 항상 출력 언어를 명시한다
        lang_map = {"ko": "Korean", "en": "English", "ja": "Japanese", "zh": "Chinese"}
        parts.append(f"Output language: {lang_map.get(source_language, source_language)}")

        user_msg = "\n\n".join(parts)
        text_raw = await _call_ai(
            system_prompt, user_msg,
            max_tokens=8192,
            model=_episode_model(),
            response_schema=EpisodeTextSchema,
            is_adult=is_adult,
            provider=get_settings().ai_provider_episode,
        )
        text_data = _parse_json(text_raw)
        episode_text = text_data.get("episode_text") or text_raw.strip()
        episode_title = (text_data.get("episode_title") or "").strip()

        extract_parts = [f"Episode text:\n{episode_text}"]
        if char_lines:
            extract_parts.append("Characters:\n" + "\n".join(char_lines))
        if existing_character_names:
            extract_parts.append(f"[Existing character list]: {', '.join(existing_character_names)}")
        extract_parts.append(
            f"Output language for natural-language fields: {lang_map.get(source_language, source_language)}"
        )
        extract_msg = "\n\n".join(extract_parts)
        extract_raw = await _call_ai(
            EPISODE_EXTRACT_SYSTEM, extract_msg,
            max_tokens=6144,
            model=_episode_model(),
            response_schema=EpisodeExtractSchema,
            is_adult=is_adult,
            provider=get_settings().ai_provider_episode,
        )
        extract_data = _parse_json(extract_raw)

        return {
            "episode_title": episode_title,
            "episode_text": episode_text,
            "event": extract_data.get("event"),
            "new_characters": extract_data.get("new_characters", []),
            "relationships": extract_data.get("relationships", []),
        }
