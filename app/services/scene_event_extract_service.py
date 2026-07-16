"""
v2.5 씬 기반 사건 추출 서비스

파이프라인:
  1. context → 씬(scene) 분할 (600-1200자)
  2. 씬별 AI 요약 병렬 추출
  3. 씬 순차 처리 → 동일 사건 판단 → 사건 완성
  4. 전체 사건 2차 분석 (사건 관계, 캐릭터 행동정보)
"""
import asyncio
import json
import logging
import re
from typing import Callable

from google.genai import types
from app.core.config import get_settings


logger = logging.getLogger(__name__)


class ExtractionCancelledError(Exception):
    """사용자가 상세 추출 진행 중 취소를 요청해 단계 경계에서 중단된 경우."""
    pass

MIN_SCENE = 600
MAX_SCENE = 1200


# 서사 단계 정수 스케일(0~6): 0=미발생 1=도입 2=전개 3=위기 4=절정 5=결론 6=종료
# event_dependencies의 event_stages(min_stage/max_stage)와 동일한 척도를 사용한다.

# 캐릭터 추출 결과에서 제외할 일반 명사

def _clamp_stage(value, default: int) -> int:
    try:
        return max(0, min(6, int(value)))
    except (TypeError, ValueError):
        return default


def _clamp_stage_list(values) -> list[int]:
    if not isinstance(values, list):
        return []
    return [_clamp_stage(v, 1) for v in values]


def _calc_event_stage(scene_idx: int, total: int, stage_range: list[int]) -> float:
    """씬의 사건 내 순서를 stage_range 사이에서 선형 보간한 float (0.0~6.0)."""
    s_min = float(_clamp_stage(stage_range[0], 1)) if stage_range else 1.0
    s_max = float(_clamp_stage(stage_range[-1], 5)) if stage_range else 5.0
    if total <= 1:
        return s_min
    return round(s_min + (scene_idx / (total - 1)) * (s_max - s_min), 2)
MAX_ACCUMULATED = 1500
COMPRESSED_LEN = 500
SAME_EVENT_THRESHOLD = 0.6
MAX_PARALLEL = 3  # 동시 AI 호출 제한

_PRONOUNS = frozenset({
    "그", "그녀", "나", "너", "저", "자기", "이분", "저분", "그분",
    "우리", "너희", "그들", "자신", "본인", "당신", "누군가",
    "he", "him", "she", "her", "i", "me", "you", "they", "them",
    "we", "us", "myself", "himself", "herself", "yourself", "themselves",
    "it", "someone", "somebody",
    "彼", "彼女", "私", "僕", "俺", "あなた", "君", "誰か",
    "他", "她", "我", "你", "我们", "他们", "自己", "某人",
})

def _is_pronoun(name: str) -> bool:
    return name.strip().lower() in _PRONOUNS


_LANG_NAMES = {"ko": "한국어", "en": "English", "ja": "日本語", "zh": "中文"}


def _lang_directive(source_language: str) -> str:
    """AI 응답의 자연어 텍스트 필드가 UI 언어(source_language)를 따르도록 하는 지시문.
    프롬프트에서 별도로 언어를 지정한 필드(예: title_i18n, 고정 한국어 토큰)는 그 지시가 우선한다.
    프롬프트 본문이 영어이므로 ko를 포함한 모든 언어에 대해 항상 명시한다."""
    name = _LANG_NAMES.get(source_language, "한국어")
    return (
        f"\n\n[Output language] Write every natural-language text field in {name}, "
        "except fields whose language or fixed token values are explicitly specified otherwise."
    )

# ── 프롬프트 ────────────────────────────────────────────────────

SCENE_SUMMARY_SYSTEM = """You are an editorial assistant AI for novels and screenplays.
Analyze the given scene text and return JSON.

Rules:
- summary: a summary of the scene's key content within 100 characters.
- characters: people who appear or are mentioned in the scene. Exclude personal pronouns (he, she, I, you, this person, etc.) from every field.
  Include only items confirmed in the scene (omit keys for anything not confirmed):
  - full_name: surname + given name (e.g., "김민준") — only when both the surname and given name are confirmed in the text
  - given_name: given name only (e.g., "민준") — the given-name part of full_name, or when only a given name is confirmed
  - surname: surname only (e.g., "김") — when only a surname is mentioned, without a full name
  - alias: list of nicknames/pet names — proper nouns that uniquely identify one specific individual (e.g., ["용이", "쭈니"]). Exclude common-noun descriptors and generic labels (e.g., "the handsome one", "the youngest").
  - title: list of forms of address — limited to forms containing the person's own name or surname. Include only: {given name} alone, {surname + given name}, or {own name or surname} + {common noun} (US examples: ["John", "John Smith", "Mr. Smith", "Uncle John"]; Japanese examples: ["타로", "야마다 타로", "야마다 선생님", "타나카 부장"]). Handle each language's address conventions differently: in English and Japanese, include the bare surname when the text uses it to directly address or refer to the person (e.g., "Smith", "야마다"); in Korean, a given name alone is a valid form of address without any suffix, but a surname is never used alone — it becomes a valid form of address only with an address suffix such as 씨/군/양 (e.g., "김씨", "이군", "박양"). Never include a bare Korean surname. Exclude forms that do not contain the person's own name (standalone common nouns or combinations like "선생님", "경비 대장"), relational expressions containing another person's name ("민준의 아들", "수진의 친구"), and personal pronouns.
  Extract each character as one independent individual. When the same person is referred to by surname, given name, full name, nickname, or title, group all of those under a single character — never split them into separate characters.
  For character_static and character_behavioral, use keys in this order of preference: full_name → given_name → alias[0] → surname.
  If multiple distinct characters share the same name within one scene, append A, B, C after the name to distinguish them (e.g., 장군A, 장군B).
- character_static: per-character fixed attributes stated or strongly implied in the scene. Omit keys whose value would be null or an empty string.
  - gender: "male" | "female" | "unknown"
  - age: integer (omit when only an age range is mentioned)
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령" (child | teen | young adult | adult | middle-aged | elderly — always output the exact Korean token)
  - voice_tone: based on personality/speech style, one of "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비" (lively | cold | affectionate | frail | calm | rough | refined | mysterious — always output the exact Korean token)
  - race: species (only for non-humans, e.g., elf, demon, dwarf, vampire, beastfolk; omit for humans or when unspecified)
  - personality, job, appearance, face, body_type, skin_tone, atmosphere, speech_style, talent: strings
  - initial_outfit, initial_hair, initial_region, initial_place: include only in the character's first-appearance scene
- character_behavioral: per-character behavioral/psychological attributes stated or strongly implied in the scene. Omit keys whose value would be null or an empty string.
  - background: personal history from before the story begins
  - values, restrictions, desires, abilities, trauma: strings
  - secret: a secret that may be revealed during play
  - hidden: internal information known only to the AI
  - forbidden: absolutely prohibited actions

Return JSON only.
JSON Schema:
{"summary": string, "characters": [{"full_name"?: string, "given_name"?: string, "surname"?: string, "alias"?: [string], "title"?: [string]}], "character_static": {string: object}, "character_behavioral": {string: object}}"""

SAME_EVENT_SYSTEM = """You are an analyst who segments long-form novels and screenplays into events.

Compare the [Accumulated event summary] with the [New scene summary] and judge whether they belong to the same event.

Criteria:
1. The most important criterion is continuity of the core conflict and situation.
2. Even if goals shift, treat it as the same event while it remains the process of resolving the same conflict.
3. Do not split events merely because the location changes.
4. Do not split events merely because the cast changes.
5. If the outcome of the previous scene is the cause of the current scene, the same event is likely.
6. If a new conflict, a new threat, or a newly raised problem begins, a new event is likely.
7. A large time jump raises the likelihood of a new event.
8. Keep events at narratively meaningful units; do not fragment them unnecessarily.
9. isEventRelevant: judge whether the new scene contains narratively meaningful event material (conflict, action, change).
   A scene consisting only of scenery description, worldbuilding exposition, scene transitions, or inner monologue is false.

sameEventScore is a value between 0.0 and 1.0.

Return JSON only.
JSON Schema:
{"sameEventScore": number, "sameEvent": boolean, "isEventRelevant": boolean}"""

EVENT_FINALIZE_SYSTEM = """You are an analyst who structures event information from novels and screenplays.

Analyze the given list of scene summaries and extract one event as JSON.

Rules:
- name: event name within 20 characters
- summary: summary of the whole event within 100 characters (150 max)
- first_occurrence_condition.time: time/season at the moment the event begins (empty string if none)
- first_occurrence_condition.character_changes: key character state changes at the start of the event, as {name: change}
- stage_range: [narrative stage of the first scene, narrative stage of the last scene] (integers 0-6: 0=not started 1=introduction 2=development 3=crisis 4=climax 5=resolution 6=finished)
- scene_stages: narrative stages per scene, as {scene_id: [integer, ...]} (same 0-6 scale as stage_range)
- required_characters: names of characters required for the event to occur (or [])
- forbidden_characters: names of characters whose presence prevents the event (or [])
- character_locations: character-location occurrence conditions [{character_name, location_keyword}] (or [])
- character_states: character-state occurrence conditions [{character_name, stat, min_value, max_value}] (or [])
  stat values: joy|anger|sadness|pleasure|stamina|reason|will|injury|stress|fatigue
    (emotions: joy/anger/sadness/pleasure; energy: stamina/reason/will [0:depleted - 100:full]; impairments: injury/stress/fatigue [0:none - 100:severe])
  min_value/max_value: integers between 0 and 100
- character_relations: character-relationship occurrence conditions [{char_a, char_b, relation, min_value, max_value}] (or [])
  relation values: affection|hostility|trust|fear
  min_value/max_value: integers between 0 and 100
- world_state: state of the world at the start of the event (empty strings if unknown)
  - era: era (e.g., medieval, early modern, modern, future / empty string if none)
  - period: century/decade (e.g., 14th century, 1900s / empty string if none)
  - date: date/season (e.g., spring, March 15 / empty string if none)
  - time_of_day: time of day (dawn/morning/afternoon/evening/night / empty string if none)
  - region: main region (empty string if none)
  - place: main place (empty string if none)
Return JSON only.
JSON Schema:
{
    "name": string,
    "summary": string,
    "first_occurrence_condition": {
        "time": string,
        "character_changes": {string: string}
    },
    "stage_range": [integer, integer],
    "scene_stages": {string: [integer]},
    "required_characters": [string],
    "forbidden_characters": [string],
    "character_locations": [{
        "character_name": string, "location_keyword": string
    }],
    "character_states": [{
        "character_name": string, "stat": string, "min_value": number, "max_value": number
    }],
    "character_relations": [{
        "char_a": string, "char_b": string, "relation": string, "min_value": number, "max_value": number
    }],
    "world_state": {
        "era": string, "period": string, "date": string, "time_of_day": string, "region": string, "place": string
    }
}
"""

EVENT_COMPRESS_SYSTEM = EVENT_FINALIZE_SYSTEM + """

Additional field:
- compressed_summary: compress the core content of this event into at most 500 characters (omit scene IDs; focus on the flow of the event)"""


# 2차 분석 프롬프트(캐릭터 정보 + 사건 목록) 길이가 이를 초과하면 캐릭터/사건 분석 호출을 분리
_SECOND_PASS_SPLIT_THRESHOLD = 8000

SECOND_PASS_SYSTEM = """You are an AI that analyzes event dependencies and character behavior in novels and screenplays.

The input contains aggregated per-character info (fragmentary static/behavioral data collected across scenes) and/or the full event list. Either or both may be present.

Rules:
- character_static: consolidated fixed attributes per character, synthesized from the aggregated info and the overall event analysis. Merge fragmentary, duplicated, or contradictory pieces into one coherent value. Include only what is stated or strongly implied; omit keys whose value would be null or an empty string.
  - intro: a one-sentence character introduction within 100 characters (condensing role, personality, defining traits). Do not state abilities or secrets directly — only hint at them — and never spoil the plot or twists.
  - gender: "male" | "female" | "unknown"
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령" (child | teen | young adult | adult | middle-aged | elderly — always output the exact Korean token)
  - voice_tone: "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비" (lively | cold | affectionate | frail | calm | rough | refined | mysterious — always output the exact Korean token)
  - race: species (only for non-humans, e.g., elf, demon, dwarf, vampire, beastfolk; omit for humans or when unspecified)
  - personality, job, appearance, atmosphere, speech_style, talent: strings
- character_behavioral: consolidated behavioral info and secrets per character, synthesized the same way (exclude goals/plans/tasks). Merge fragmentary, duplicated, or contradictory pieces into one coherent value.
  - behavioral info: background (personal history from before the story begins), values, restrictions, desires, abilities, trauma
  - secret: a secret that may be revealed during play (empty string if none)
  - hidden: internal information known only to the AI (empty string if none)
  - forbidden: absolutely prohibited actions (empty string if none)
- event_dependencies: secondary occurrence conditions per event
  - event_stages: the event occurs only while another event is within a stage range [{event_id, event_name, min_stage, max_stage}] (e.g., min_stage=2, max_stage=5 → between development and climax)
    - Set max_stage to 6 across the board, except when the event holding this condition has a greater priority value than the prerequisite event (event_id) (priority values: 0=urgent, 1=main, 2=sub, 3=daily; greater value = lower urgency).
  - event_results: outcome conditions triggered when another event completes (stage 6) [{event_id, event_name, stage, result}]
  - Use an empty object {} for events that occur independently.


Additional task — metadata translation:
- If the input contains a "Translation source" section, translate the title, synopsis, genre, and era into the other three languages of ko/en/ja/zh (excluding source_language) and include them in title_i18n, synopsis_i18n, genre_i18n, and era_i18n.
- For each character in character_static, translate their name into ko/en/ja/zh and include it as "name_i18n": {"ko": string, "en": string, "ja": string, "zh": string} inside the character's object.
- Also include the original source_language text unchanged.
- Translate naturally, matching the tone of a game/novel.

Return JSON only.
JSON Schema:
{
    "character_static": {string: {"name_i18n": {"ko": string, "en": string, "ja": string, "zh": string}, ...}},
    "character_behavioral": {string: {"background": string, "values": string, "restrictions": string, "desires": string, "abilities": string, "trauma": string, "secret": string, "hidden": string, "forbidden": string}},
    "event_dependencies": {string: {"event_stages": [...], "event_results": [...]}},
    "title_i18n": {"ko": string, "en": string, "ja": string, "zh": string},
    "synopsis_i18n": {"ko": string, "en": string, "ja": string, "zh": string},
    "genre_i18n": {"ko": string, "en": string, "ja": string, "zh": string},
    "era_i18n": {"ko": string, "en": string, "ja": string, "zh": string}
}
"""


# initial_relations 전용 프롬프트. SECOND_PASS와 분리해 static/behavioral 출력 절단의 영향을 받지 않게 한다.
RELATIONS_SYSTEM = """You are an AI that analyzes initial relationships between characters in novels and screenplays.

The input contains aggregated per-character info and the event list. Extract the initial relationships between characters.

Rules:
- char_a/char_b use character names.
- affection/hostility/trust/fear are integers between 0 and 100. Neutral is 0.
- Include only pairs whose relationship is explicit or strongly implied.

Return JSON only.
JSON Schema:
{
    "initial_relations": [{"char_a": string, "char_b": string, "affection": number, "hostility": number, "trust": number, "fear": number}]
}
"""



# ── 헬퍼 함수 ───────────────────────────────────────────────────

# static 필드 중 열거형/단일값 — 선착순 유지 (텍스트 병합 제외)
_FIXED_STATIC_FIELDS = {
    "gender", "age", "age_group", "voice_tone",
    "initial_outfit", "initial_hair", "initial_region", "initial_place",
}



def _merge_text(existing: str, new_val: str, max_parts: int = 0) -> str:
    """기존 텍스트에 신규 정보 추가. 중복이면 그대로 반환.
    max_parts > 0이면 최대 해당 횟수까지만 누적."""
    if not existing:
        return new_val
    if new_val in existing:
        return existing
    if max_parts > 0 and existing.count("; ") >= max_parts - 1:
        return existing
    return existing + "; " + new_val


def _get_char_ref(char_obj: dict) -> str:
    """캐릭터 객체에서 최적 식별자 반환 (full_name > given_name > alias[0] > surname > title[0])."""
    for val in (
        char_obj.get("full_name"),
        char_obj.get("given_name"),
        (char_obj.get("alias") or [None])[0],
        char_obj.get("surname"),
        (char_obj.get("title") or [None])[0],
    ):
        if val and not _is_pronoun(val):
            return val
    return ""


def _clamp_opt(value, lo: int, hi: int) -> int | None:
    if value is None or value == "":
        return None
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return None


def _truncate_at_sentence(text: str, max_chars: int) -> str:
    """max_chars 이내 마지막 문장 끝(. ? !)에서 절단."""
    if len(text) <= max_chars:
        return text
    sub = text[:max_chars]
    for i in range(len(sub) - 1, -1, -1):
        if sub[i] in '.?!':
            return sub[:i + 1]
    return sub


def _split_into_scenes(context: str) -> list[dict]:
    """줄바꿈 기준 문단 분리 후 600-1200자 씬으로 묶기.
    각 씬은 {text, offset, size} — offset/size는 원본 context 내 위치."""
    paras: list[tuple[int, int, str]] = []
    pos = 0
    for line in context.split('\n'):
        end = pos + len(line)
        stripped = line.strip()
        if stripped:
            paras.append((pos, end, stripped))
        pos = end + 1  # skip '\n'

    scenes: list[dict] = []
    cur_text = ""
    cur_offset = 0
    cur_end = 0

    for para_start, para_end, stripped in paras:
        if len(stripped) > MAX_SCENE:
            stripped = _truncate_at_sentence(stripped, MAX_SCENE)

        if not cur_text:
            cur_text = stripped
            cur_offset = para_start
            cur_end = para_end
        elif len(cur_text) < MIN_SCENE:
            candidate = cur_text + "\n" + stripped
            if len(candidate) <= MAX_SCENE:
                cur_text = candidate
                cur_end = para_end
            else:
                scenes.append({"text": cur_text, "offset": cur_offset, "size": cur_end - cur_offset})
                cur_text = stripped
                cur_offset = para_start
                cur_end = para_end
        else:
            scenes.append({"text": cur_text, "offset": cur_offset, "size": cur_end - cur_offset})
            cur_text = stripped
            cur_offset = para_start
            cur_end = para_end

    if cur_text:
        scenes.append({"text": cur_text, "offset": cur_offset, "size": cur_end - cur_offset})
    return scenes


def _repair_truncated_json(s: str) -> dict:
    """토큰 초과로 잘린 JSON을 닫힌 구조로 복원 시도."""
    start = s.find('{')
    if start == -1:
        return {}
    s = s[start:]
    # 마지막 불완전 토큰(trailing comma 등) 제거
    s = re.sub(r',\s*$', '', s.rstrip())
    stack: list[str] = []
    in_string = False
    escape_next = False
    for c in s:
        if escape_next:
            escape_next = False
            continue
        if c == '\\' and in_string:
            escape_next = True
            continue
        if c == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if c in '{[':
            stack.append('}' if c == '{' else ']')
        elif c in '}]':
            if stack and stack[-1] == c:
                stack.pop()
    if in_string:
        s += '"'
    while stack:
        s += stack.pop()
    try:
        result = json.loads(s)
        return result if isinstance(result, dict) else {}
    except json.JSONDecodeError:
        return {}


def _parse_json(raw: str) -> dict:
    raw = raw.strip()
    # 정상 파싱 시도
    try:
        result = json.loads(raw)
        return result if isinstance(result, dict) else {}
    except json.JSONDecodeError:
        pass
    # {...} 블록 추출 후 파싱
    match = re.search(r'\{.*\}', raw, re.DOTALL)
    if match:
        try:
            result = json.loads(match.group())
            return result if isinstance(result, dict) else {}
        except json.JSONDecodeError:
            pass
    # 잘린 JSON 복원 시도
    return _repair_truncated_json(raw)


async def _call_ai(
    system: str,
    user: str,
    max_tokens: int = 1024,
    model: str | None = None,
    response_schema=None,
    is_adult: bool = False,
    provider: str = "vertex",
) -> str:
    from app.services.vertex_ai_service import _ensure_genai_init, ContentSafetyError, _call_gpt_oss

    if provider == "gpt_oss":
        text, _ = await _call_gpt_oss(system, user, max_output_tokens=max_tokens, is_adult=is_adult)
        return text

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
        response_schema=response_schema,
        safety_settings=safety_settings,
    )

    response = await client.aio.models.generate_content(
        model=model or settings.vertex_ai_model,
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
        logger.warning(f"AI output truncated (max_tokens={max_tokens})")
    return response.text

# ── 서비스 ────────────────────────────────────────────────────

class SceneEventExtractService:

    async def extract_with_progress(
        self,
        context: str,
        title: str = "",
        synopsis: str = "",
        genre: str = "",
        era: str = "",
        max_characters: int = 3,
        max_events: int = 9,
        progress_queue: asyncio.Queue | None = None,
        source_language: str = "ko",
        content_id: str = "",
        is_adult: bool = False,
        db=None,
    ) -> dict:
        self.is_adult = is_adult
        total_chars = len(context)

        async def _push(data: dict) -> None:
            if progress_queue is not None:
                await progress_queue.put(data)

        def _check_cancelled() -> None:
            """단계 경계에서 사용자 취소 요청 여부 확인. AI 호출 도중에는 확인하지 않는다."""
            if not content_id or db is None:
                return
            doc = db.collection("contents_public").document(content_id).get(
                field_paths=["extraction_cancel_requested"]
            )
            if (doc.to_dict() or {}).get("extraction_cancel_requested"):
                raise ExtractionCancelledError("The user cancelled the extraction.")

        # Phase 1: 씬 분할
        if content_id:
            from app.services.embedding_service import delete_scene_embeddings
            await delete_scene_embeddings(content_id)
        scene_dicts = _split_into_scenes(context)
        scenes = [
            {"scene_id": f"scene_{i + 1:03d}", "text": d["text"], "offset": d["offset"], "size": d["size"]}
            for i, d in enumerate(scene_dicts)
        ]
        total_scenes = len(scenes)
        logger.info(f"Split context ({total_chars}chars) into {total_scenes} scenes")

        # Phase 2: 씬 요약 (씬 1개씩 요약 AI 호출과 임베딩 생성/저장을 동시 수행)
        await _push({
            "type": "progress",
            "stage": "scene_extraction",
            "accumulated_chars": 0,
            "total_chars": total_chars,
        })
        summarized = await self._extract_all_summaries(
            scenes, total_chars, _push, content_id=content_id, source_language=source_language,
        )

        _check_cancelled()
        # Phase 3: 순차 사건 결정
        events_raw, scene_event_map = await self._determine_events(
            summarized, total_scenes, _push, source_language=source_language,
        )

        _check_cancelled()
        # Phase 4: 2차 분석
        await _push({"type": "progress", "stage": "event_relationship"})

    # 💡 수정: _second_pass에서 반환되는 튜플의 값을 명시적으로 받고, relations가 None일 경우 기본값으로 빈 리스트를 할당합니다.
        try:
            events, characters, scene_canonical_map, relations, scene_character_titles, title_i18n, synopsis_i18n, genre_i18n, era_i18n = await self._second_pass(
                events_raw, summarized,
                title=title, synopsis=synopsis, genre=genre, era=era, source_language=source_language,
            )
        except (TypeError, ValueError):
            events, characters, scene_canonical_map, relations, scene_character_titles, title_i18n, synopsis_i18n, genre_i18n, era_i18n = await self._second_pass(
                events_raw, summarized,
                title=title, synopsis=synopsis, genre=genre, era=era, source_language=source_language,
            )

        # relations가 None일 경우를 대비
        if relations is None:
            relations = []

        # max 제한 적용 (우선도 낮은 사건부터 제거)
        events = sorted(events, key=lambda e: e.priority)[:max_events]
        characters = characters[:max_characters]

        # 씬에 event_id / stage_labels / canonical_characters / character_titles 부여
        final_scenes = self._build_final_scenes(summarized, scene_event_map, events, scene_canonical_map, scene_character_titles)

        return {
            "scenes": [s.model_dump() for s in final_scenes],
            "events": [e.model_dump() for e in events],
            "characters": [c.model_dump() for c in characters],
            "initial_relations": relations,
            "title_i18n": title_i18n,
            "synopsis_i18n": synopsis_i18n,
            "genre_i18n": genre_i18n,
            "era_i18n": era_i18n,
            "scene_count": total_scenes,
            "event_count": len(events),
            "character_count": len(characters),
            "warnings": [],
        }

    # ── Phase 2 ───────────────────────────────────────────────

    async def _extract_all_summaries(
        self,
        scenes: list[dict],
        total_chars: int,
        push: Callable,
        content_id: str = "",
        source_language: str = "ko",
    ) -> list[dict]:
        # 씬별 요약은 서로 독립적이므로 MAX_PARALLEL개씩 동시에 처리한다.
        semaphore = asyncio.Semaphore(MAX_PARALLEL)
        accumulated_chars = 0

        async def _summarize(scene: dict) -> dict:
            try:
                raw = await _call_ai(
                    SCENE_SUMMARY_SYSTEM + _lang_directive(source_language),
                    _truncate_at_sentence(scene["text"], 3000),
                    max_tokens=1024,
                    is_adult=self.is_adult,
                )
                return _parse_json(raw)
            except Exception as e:
                logger.warning(f"Scene summary failed for {scene['scene_id']}: {e}")
                return {}

        async def _embed_scene(scene: dict) -> None:
            if not content_id:
                return
            from app.services.embedding_service import generate_embedding, index_one_scene_embedding
            embedding = await generate_embedding(scene["text"][:2000])
            await index_one_scene_embedding(content_id, scene["scene_id"], embedding)

        async def _process_one(scene: dict) -> dict:
            nonlocal accumulated_chars
            # 씬 요약 AI 호출과 임베딩 생성/Supabase 저장을 씬 1개 단위로 동시 수행
            async with semaphore:
                data, _ = await asyncio.gather(_summarize(scene), _embed_scene(scene))

            # asyncio.gather로 여러 씬이 동시 진행되므로 완료 순서는 씬 순서와 다를 수
            # 있지만, 진행률은 누적 글자 수 합계만 의미가 있어 문제 없다.
            accumulated_chars += len(scene["text"])
            await push({
                "type": "progress",
                "stage": "scene_extraction",
                "accumulated_chars": min(accumulated_chars, total_chars),
                "total_chars": total_chars,
            })
            char_objs_raw = data.get("characters") or []
            char_objs = [
                c if isinstance(c, dict) else {"full_name": str(c)}
                for c in char_objs_raw
            ]
            char_objs = [c for c in char_objs if _get_char_ref(c)]
            raw_static = data.get("character_static") or {}
            raw_behavioral = data.get("character_behavioral") or {}
            return {
                "scene_id": scene["scene_id"],
                "text": scene["text"],
                "offset": scene.get("offset", 0),
                "size": scene.get("size", 0),
                "summary": str(data.get("summary") or scene["text"][:100]),
                "char_objects": char_objs,
                "characters": [r for c in char_objs if (r := _get_char_ref(c))],
                "character_titles": {},
                "character_static": {k: v for k, v in raw_static.items() if not _is_pronoun(k)},
                "character_behavioral": {k: v for k, v in raw_behavioral.items() if not _is_pronoun(k)},
            }

        # asyncio.gather는 입력 순서대로 결과를 반환하므로, 동시 실행돼도
        # 반환되는 results 순서는 scenes 순서와 항상 일치한다.
        return await asyncio.gather(*[_process_one(scene) for scene in scenes])

    # ── Phase 3 ───────────────────────────────────────────────

    async def _determine_events(
        self,
        scenes: list[dict],
        total_scenes: int,
        push: Callable,
        source_language: str = "ko",
    ) -> tuple[list[dict], dict[str, str]]:
        """씬을 순차 처리해 사건 경계를 결정하고 사건 목록을 반환.

        동일 인물 판단은 여기서 하지 않는다 — Phase 2가 씬 단위로 이미 추출한
        given_name/full_name/surname/alias(char_objects)를 Phase 4(_second_pass)가
        구조적으로 매칭해 처리하며, 모호하면 병합하지 않는 원칙이 이미 내장돼 있다.
        여기서 사건 텍스트만 보고 별도로 동일인을 판단하면 이 안전장치를 우회해
        서로 다른 인물이 잘못 합쳐질 위험이 있어 제거했다.

        Returns:
            events_raw: 완성된 사건 dict 목록
            scene_event_map: {scene_id: event_id}
        """
        if not scenes:
            return [], {}

        accumulated_summary = ""
        accumulated_scene_ids: list[str] = []
        # 중간 압축 시 부분 메타데이터 보관
        partial_meta: dict = {}
        event_counter = 1
        current_event_id = f"evt_{event_counter:03d}"
        finished_events: list[dict] = []
        scene_event_map: dict[str, str] = {}

        for i, scene in enumerate(scenes):
            sid = scene["scene_id"]
            summary = scene["summary"]

            await push({
                "type": "progress",
                "stage": "event_determination",
                "processed_scenes": i,
                "total_scenes": total_scenes,
            })

            if i == 0:
                # 첫 씬도 사건 관련성 판단
                first_relevant = await self._judge_event_relevant(summary)
                if first_relevant:
                    accumulated_summary = summary
                    accumulated_scene_ids = [sid]
                    scene_event_map[sid] = current_event_id
                else:
                    accumulated_summary = ""
                    accumulated_scene_ids = []
            else:
                # 아직 누적된 사건이 없으면 (이전 씬이 모두 무관) 단독 관련성 판단
                if not accumulated_summary:
                    is_relevant = await self._judge_event_relevant(summary)
                    if is_relevant:
                        accumulated_summary = summary
                        accumulated_scene_ids = [sid]
                        scene_event_map[sid] = current_event_id
                    continue

                # 동일 사건 판단
                prev_event_summary = finished_events[-1]["summary"] if finished_events else ""
                is_same, is_relevant = await self._judge_same_event(accumulated_summary, summary, prev_event_summary)

                if not is_relevant:
                    pass
                elif is_same:
                    accumulated_summary += "\n" + summary
                    accumulated_scene_ids.append(sid)
                    scene_event_map[sid] = current_event_id

                    # 누적 1500자 이상이면 중간 압축
                    if len(accumulated_summary) >= MAX_ACCUMULATED:
                        new_meta, compressed = await self._compress_event(
                            accumulated_summary, accumulated_scene_ids, current_event_id,
                            source_language=source_language,
                        )
                        # scene_stages 누적 병합 (연속 압축 시 이전 meta 유실 방지)
                        merged_stages = dict(partial_meta.get("scene_stages") or {})
                        merged_stages.update(new_meta.get("scene_stages") or {})
                        partial_meta = {"scene_stages": merged_stages}
                        accumulated_summary = compressed
                else:
                    # 현재 사건 완성
                    event_data = await self._finalize_event(
                        accumulated_summary, accumulated_scene_ids, current_event_id,
                        priority=0 if event_counter == 1 else 1,
                        partial_meta=partial_meta,
                        source_language=source_language,
                    )
                    finished_events.append(event_data)
                    partial_meta = {}

                    # 새 사건 시작
                    event_counter += 1
                    current_event_id = f"evt_{event_counter:03d}"
                    accumulated_summary = summary
                    accumulated_scene_ids = [sid]
                    scene_event_map[sid] = current_event_id

        # EOF: 마지막 사건 완성
        if accumulated_scene_ids:
            event_data = await self._finalize_event(
                accumulated_summary, accumulated_scene_ids, current_event_id,
                priority=0 if event_counter == 1 else 1,
                partial_meta=partial_meta,
                source_language=source_language,
            )
            finished_events.append(event_data)

        await push({
            "type": "progress",
            "stage": "event_determination",
            "processed_scenes": total_scenes,
            "total_scenes": total_scenes,
        })

        return finished_events, scene_event_map

    async def _judge_same_event(self, accumulated: str, new_summary: str, prev_event_summary: str = "") -> tuple[bool, bool]:
        """누적 요약과 새 씬 요약을 비교해 (동일 사건 여부, 사건 관련성) 튜플 반환."""
        if not accumulated:
            return False, True
        prev_section = f"[Previous completed event summary]\n{prev_event_summary}\n\n" if prev_event_summary else ""
        user = (
            f"{prev_section}"
            f"[Accumulated event summary]\n{accumulated}\n\n"
            f"[New scene summary]\n{new_summary}"
        )
        try:
            raw = await _call_ai(SAME_EVENT_SYSTEM, user, max_tokens=512, is_adult=self.is_adult)
            data = _parse_json(raw)
            score = float(data.get("sameEventScore", 0.0))
            same = bool(data.get("sameEvent", False))
            relevant = data.get("isEventRelevant", True)
            if relevant is None:
                relevant = True
            return score >= SAME_EVENT_THRESHOLD and same, bool(relevant)
        except Exception as e:
            logger.warning(f"Same event judgment failed: {e}")
            return True, True

    async def _judge_event_relevant(self, summary: str) -> bool:
        """단일 씬의 사건 관련성을 판단 (누적 요약이 없을 때 사용)."""
        user = f"[Accumulated event summary]\n\n[New scene summary]\n{summary}"
        try:
            raw = await _call_ai(SAME_EVENT_SYSTEM, user, max_tokens=512, is_adult=self.is_adult)
            data = _parse_json(raw)
            relevant = data.get("isEventRelevant", True)
            return bool(relevant) if relevant is not None else True
        except Exception as e:
            logger.warning(f"Event relevance judgment failed: {e}")
            return True

    async def _finalize_event(
        self,
        accumulated_summary: str,
        scene_ids: list[str],
        event_id: str,
        priority: int,
        partial_meta: dict,
        source_language: str = "ko",
    ) -> dict:
        """사건 완성: AI로 메타데이터 추출."""
        scenes_text = "\n".join(
            f"[{sid}] {s}" for sid, s in zip(scene_ids, accumulated_summary.split('\n'))
            if s.strip()
        )
        user = (
            f"event_id: {event_id}\n"
            f"Scene list: {scene_ids}\n\n"
            f"Scene summaries:\n{scenes_text}"
        )
        try:
            raw = await _call_ai(EVENT_FINALIZE_SYSTEM + _lang_directive(source_language), user, max_tokens=2048, is_adult=self.is_adult)
            data = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Event finalization failed for {event_id}: {e}")
            data = {}

        # partial_meta에서 이미 추출된 scene_stages 병합
        scene_stages = dict(partial_meta.get("scene_stages") or {})
        new_stages = data.get("scene_stages") or {}
        if isinstance(new_stages, dict):
            scene_stages.update({k: _clamp_stage_list(v) for k, v in new_stages.items()})

        focc = data.get("first_occurrence_condition") or {}
        if not isinstance(focc, dict):
            focc = {}

        ws = data.get("world_state") or {}
        if not isinstance(ws, dict):
            ws = {}

        return {
            "event_id": event_id,
            "name": str(data.get("name") or f"사건 {event_id}")[:20],
            "summary": str(data.get("summary") or accumulated_summary[:150])[:150],
            "priority": priority,
            "scene_ids": list(scene_ids),
            "scene_stages": scene_stages,
            "stage_range": _clamp_stage_list(data.get("stage_range")),
            "first_occurrence_condition": {
                "time": str(focc.get("time") or ""),
                "character_changes": dict(focc.get("character_changes") or {}),
            },
            "second_occurrence_condition": {"event_stages": [], "event_results": []},
            "required_characters": list(data.get("required_characters") or []),
            "forbidden_characters": list(data.get("forbidden_characters") or []),
            "character_locations": list(data.get("character_locations") or []),
            "character_states": [
                {**s, "min_value": _clamp_opt(s.get("min_value"), 0, 100), "max_value": _clamp_opt(s.get("max_value"), 0, 100)}
                for s in (data.get("character_states") or [])
                if isinstance(s, dict)
            ],
            "character_relations": [
                {**r, "min_value": _clamp_opt(r.get("min_value"), 0, 100), "max_value": _clamp_opt(r.get("max_value"), 0, 100)}
                for r in (data.get("character_relations") or [])
                if isinstance(r, dict)
            ],
            "world_state": {
                "era": str(ws.get("era") or ""),
                "period": str(ws.get("period") or ""),
                "date": str(ws.get("date") or ""),
                "time_of_day": str(ws.get("time_of_day") or ""),
                "region": str(ws.get("region") or ""),
                "place": str(ws.get("place") or ""),
            },
        }

    async def _compress_event(
        self,
        accumulated_summary: str,
        scene_ids: list[str],
        event_id: str,
        source_language: str = "ko",
    ) -> tuple[dict, str]:
        """누적 요약 1500자↑ 시 중간 메타 추출 + 500자로 압축."""
        user = (
            f"event_id: {event_id}\n"
            f"Scene list: {scene_ids}\n\n"
            f"Scene summaries:\n{accumulated_summary}"
        )
        try:
            raw = await _call_ai(EVENT_COMPRESS_SYSTEM + _lang_directive(source_language), user, max_tokens=2048, is_adult=self.is_adult)
            data = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Event compression failed for {event_id}: {e}")
            data = {}

        compressed = str(data.get("compressed_summary") or accumulated_summary[-COMPRESSED_LEN:])[:COMPRESSED_LEN]
        raw_stages = data.get("scene_stages") or {}
        partial = {
            "scene_stages": {k: _clamp_stage_list(v) for k, v in raw_stages.items()} if isinstance(raw_stages, dict) else {},
        }
        return partial, compressed

    # ── Phase 4 ───────────────────────────────────────────────

    async def _second_pass(
        self,
        events_raw: list[dict],
        scenes: list[dict],
        title: str = "",
        synopsis: str = "",
        genre: str = "",
        era: str = "",
        source_language: str = "ko",
    ) -> tuple:
        """2차 분석: 사건 관계 + 캐릭터 행동정보 + 캐릭터 고정정보 추출."""
        from app.models.content import (
            SceneExtractedEvent, SceneExtractedCharacter,
            SceneEventFirstCondition, SceneEventSecondCondition,
        )

        if not events_raw:
            return [], [], {}, [], {}

        _BEHAVIORAL_KEYS = {"background", "values", "restrictions", "desires", "abilities", "trauma"}
        _SECRET_KEYS = {"secret", "hidden", "forbidden"}
        _VALID_VOICE_TONES = {"활발", "냉정", "다정", "병약", "차분", "거침", "고상", "신비"}
        _VALID_AGE_GROUPS = {"아동", "청소년", "청년", "성인", "중년", "고령", "불명"}

        # ── 캐릭터별 등장 씬 수집 (씬별 char_objects의 최적 식별자 기준)
        char_scenes: dict[str, list[dict]] = {}
        char_titles: dict[str, set[str]] = {}

        # canonical(대표 이름) 선정용 이름 유형 랭크: 실명(성+이름) > 이름 > 고유명사 별칭 > 성 > 호칭.
        # 병합 시 길이만으로 대표를 고르면 실명보다 긴 별칭·호칭이 대표 이름이 되는 사례가
        # 발생하므로, 유형 랭크를 우선하고 동순위일 때만 더 긴(더 완전한) 쪽을 남긴다.
        _RANK_FULL, _RANK_GIVEN, _RANK_ALIAS, _RANK_SURNAME, _RANK_TITLE = 0, 1, 2, 3, 4
        name_rank: dict[str, int] = {}

        def _note_rank(value, rank: int) -> None:
            if value and not _is_pronoun(value):
                name_rank[value] = min(name_rank.get(value, 99), rank)

        def _pick_canonical(a: str, b: str) -> tuple[str, str]:
            """(대표로 남길 이름, 병합될 이름) — 유형 랭크 우선, 동순위면 긴 쪽."""
            if (name_rank.get(a, 99), -len(a)) <= (name_rank.get(b, 99), -len(b)):
                return a, b
            return b, a
        # 동일 인물 병합 판단용 식별자: 실명(given/full/surname) + 고유명사 애칭(alias)만 추적.
        # 일반 명사 호칭은 여러 인물이 공유할 수 있어 병합 근거에서 제외한다.
        char_name_aliases: dict[str, set[str]] = {}
        scene_titles_map: dict[str, dict[str, set[str]]] = {}

        for scene in scenes:
            sid = scene["scene_id"]
            char_objs = scene.get("char_objects") or []
            if char_objs:
                for char_obj in char_objs:
                    ref = _get_char_ref(char_obj)
                    if not ref:
                        continue
                    canonical = ref
                    _note_rank(char_obj.get("full_name"), _RANK_FULL)
                    _note_rank(char_obj.get("given_name"), _RANK_GIVEN)
                    for a in (char_obj.get("alias") or []):
                        _note_rank(a, _RANK_ALIAS)
                    _note_rank(char_obj.get("surname"), _RANK_SURNAME)
                    for t in (char_obj.get("title") or []):
                        _note_rank(t, _RANK_TITLE)
                    char_scenes.setdefault(canonical, []).append(scene)
                    scene_titles = scene_titles_map.setdefault(sid, {}).setdefault(canonical, set())
                    # 별명·호칭(LLM이 규칙대로 구성: {이름} 또는 {이름·성씨·일반명사 2개 이상 조합})
                    # 인칭대명사는 호칭에서 제외한다.
                    for t in [*(char_obj.get("alias") or []), *(char_obj.get("title") or [])]:
                        if t and t != canonical and not _is_pronoun(t):
                            char_titles.setdefault(canonical, set()).add(t)
                            scene_titles.add(t)
                    gn = char_obj.get("given_name")
                    fn = char_obj.get("full_name")
                    sn = char_obj.get("surname")
                    # {이름} 단독, {성+이름} 조합은 호칭으로 인정. {성씨} 단독은 호칭이 아니므로 병합 판단에만 사용.
                    for alt in [gn, fn]:
                        if alt and alt != canonical and not _is_pronoun(alt):
                            char_titles.setdefault(canonical, set()).add(alt)
                            scene_titles.add(alt)
                    # 실명(이름·성+이름·성씨)과 고유명사 애칭(alias)을 동일 인물 병합 식별자로 등록
                    for alt in [gn, fn, sn, *(char_obj.get("alias") or [])]:
                        if alt and alt != canonical and not _is_pronoun(alt):
                            char_name_aliases.setdefault(canonical, set()).add(alt)
                logger.debug(
                    "[extract] scene=%s | chars=%s",
                    sid, [_get_char_ref(c) for c in char_objs],
                )

        # 씬 중복 제거
        for name in char_scenes:
            seen_ids: set[str] = set()
            deduped = []
            for s in char_scenes[name]:
                if s["scene_id"] not in seen_ids:
                    deduped.append(s)
                    seen_ids.add(s["scene_id"])
            char_scenes[name] = deduped

        # 실명형 별칭(given_name/full_name/surname)이 정규 실명 캐릭터의 호칭으로 연결돼 있는데
        # 동일 이름(이름·성)이 독립 캐릭터로도 남아 중복되는 경우, 정규 캐릭터로 병합한다.
        # (일반 호칭은 다수 캐릭터가 공유할 수 있어 제외하고 실명형 별칭만 대상으로 한다.)
        # 성·외자(한 글자) 이름은 서로 다른 인물이 공유할 수 있으므로, 같은 이름-별칭을
        # 둘 이상의 정규 캐릭터가 주장하면 모호하다고 보고 병합하지 않는다.
        alias_owners: dict[str, set[str]] = {}
        for owner, aliases in char_name_aliases.items():
            if owner not in char_scenes:
                continue
            for a in aliases:
                if a != owner:
                    alias_owners.setdefault(a, set()).add(owner)
        name_alias_owner: dict[str, str] = {
            a: next(iter(owners)) for a, owners in alias_owners.items() if len(owners) == 1
        }
        merged_name_aliases: dict[str, str] = {}
        for name in list(char_scenes.keys()):
            if name not in char_scenes:
                continue
            # Find the actual current owner tracking from merged_name_aliases
            owner = name_alias_owner.get(name)
            while owner in merged_name_aliases:
                owner = merged_name_aliases[owner]

            if not owner or owner == name or owner not in char_scenes:
                continue

            owner, name = _pick_canonical(owner, name)

            char_scenes[owner].extend(char_scenes.pop(name))
            merged_name_aliases[name] = owner
            # 병합 대상의 호칭/별칭도 owner로 이전 (N 자체는 owner의 호칭이 됨)
            owner_titles = char_titles.setdefault(owner, set())
            owner_titles.update(char_titles.pop(name, set()))
            owner_titles.add(name)
            owner_titles.discard(owner)
            seen_ids = set()
            deduped = []
            for s in char_scenes[owner]:
                if s["scene_id"] not in seen_ids:
                    deduped.append(s)
                    seen_ids.add(s["scene_id"])
            char_scenes[owner] = deduped

        # 호칭(본인 이름 포함형)으로만 등장한 씬을 실명(canonical) 등장으로 병합/누적.
        # 호칭이 단일 canonical에만 속할 때만 병합 (공유 호칭은 모호하므로 제외).
        # 실명형 병합과 동일하게 병합 대상 명의의 호칭·static/behavioral도 owner로 이전해
        # 애칭·호칭 키로 수집된 정보가 유실되지 않도록 한다.
        title_owners: dict[str, set[str]] = {}
        for owner, titles in char_titles.items():
            if owner not in char_scenes:
                continue
            for t in titles:
                if t != owner:
                    title_owners.setdefault(t, set()).add(owner)
        for name in list(char_scenes.keys()):
            if name not in char_scenes:
                continue
            owners = title_owners.get(name)
            if not owners or len(owners) != 1:
                continue
            owner = next(iter(owners))

            while owner in merged_name_aliases:
                owner = merged_name_aliases[owner]

            if owner == name or owner not in char_scenes:
                continue

            owner, name = _pick_canonical(owner, name)

            char_scenes[owner].extend(char_scenes.pop(name))
            merged_name_aliases[name] = owner
            owner_titles = char_titles.setdefault(owner, set())
            owner_titles.update(char_titles.pop(name, set()))
            owner_titles.add(name)
            owner_titles.discard(owner)
            seen_ids = set()
            deduped = []
            for s in char_scenes[owner]:
                if s["scene_id"] not in seen_ids:
                    deduped.append(s)
                    seen_ids.add(s["scene_id"])
            char_scenes[owner] = deduped

        # 실명 포함관계 기반 교차 병합: 짧은 이름(예: "민준")과 긴 실명(예: "김민준")이
        # 같은 인물 표현 안에서 함께 관측되지 않아(예: 서로 다른 씬에서 각각 등장) 위의
        # 별칭 인덱스로는 연결되지 않은 경우를 위한 보완 규칙. 짧은 이름이 정확히 하나의
        # 긴 이름에만 포함되면(모호하지 않으면) 병합한다. 대표 이름은 길이가 아니라
        # 유형 랭크(실명 > 이름 > 고유명사 별칭)로 고른다 — 긴 쪽이 별칭이면 실명이 남는다.
        # 외자(1자) 이름은 우연한 포함 관계가 흔하므로 대상에서 제외한다.
        substring_owners: dict[str, set[str]] = {}
        for shorter in char_scenes:
            if len(shorter) < 2:
                continue
            for longer in char_scenes:
                if len(longer) <= len(shorter):
                    continue
                if shorter in longer:
                    substring_owners.setdefault(shorter, set()).add(longer)
        for shorter, owners in substring_owners.items():
            if shorter not in char_scenes:
                continue
            if len(owners) != 1:
                continue
            owner = next(iter(owners))

            while owner in merged_name_aliases:
                owner = merged_name_aliases[owner]

            if shorter not in char_scenes or owner not in char_scenes:
                continue
            owner, merged = _pick_canonical(owner, shorter)
            if owner == merged:
                continue
            char_scenes[owner].extend(char_scenes.pop(merged))
            merged_name_aliases[merged] = owner
            owner_titles = char_titles.setdefault(owner, set())
            owner_titles.update(char_titles.pop(merged, set()))
            owner_titles.add(merged)
            owner_titles.discard(owner)
            seen_ids = set()
            deduped = []
            for s in char_scenes[owner]:
                if s["scene_id"] not in seen_ids:
                    deduped.append(s)
                    seen_ids.add(s["scene_id"])
            char_scenes[owner] = deduped

        # 연쇄 병합(A→B→C) 평탄화: static/behavioral 리다이렉트가 최종 owner를 가리키도록
        for a in list(merged_name_aliases):
            owner = merged_name_aliases[a]
            seen_chain = {a}
            while owner in merged_name_aliases and owner not in seen_chain:
                seen_chain.add(owner)
                owner = merged_name_aliases[owner]
            merged_name_aliases[a] = owner

        # 호칭 전용 항목 제거: char_titles에만 있고 char_scenes에 독립 등장하지 않는 것
        all_titles = {t for ts in char_titles.values() for t in ts} - set(char_scenes.keys())
        char_scenes = {n: v for n, v in char_scenes.items() if n not in all_titles}

        # 씬별 호칭: 호칭 전용 항목 제거 후 정렬된 리스트로 변환
        scene_character_titles: dict[str, dict[str, list[str]]] = {}
        for sid, names in scene_titles_map.items():
            for name, titles in names.items():
                if name in all_titles or not titles:
                    continue
                scene_character_titles.setdefault(sid, {})[name] = sorted(titles)

        # 병합 결과 디버그
        logger.debug("[extract] merge result:")
        for name, scene_list in char_scenes.items():
            titles_for = sorted(char_titles.get(name) or [])
            scene_ids = [s["scene_id"] for s in scene_list]
            logger.debug("  name='%s' | titles=%s | scenes=%s", name, titles_for, scene_ids)

        # 호칭 → 실명 역인덱스 (char_behavioral_map 정규화용)
        title_to_canonical: dict[str, str] = {}
        for name, titles in char_titles.items():
            for t in titles:
                title_to_canonical.setdefault(t, name)
        # 병합된 실명형 별칭은 정규 캐릭터로 강제 리다이렉트 (static/behavioral 취합이 owner로 모이도록)
        for alias, owner in merged_name_aliases.items():
            title_to_canonical[alias] = owner

        # 씬별 character_static / character_behavioral 취합 (AI 입력 구성 및 최종 병합에 사용)
        char_static_map: dict[str, dict] = {}
        char_behavioral_scene_map: dict[str, dict] = {}
        for scene in scenes:
            for raw_name, static_data in (scene.get("character_static") or {}).items():
                if not isinstance(static_data, dict) or not static_data:
                    continue
                canonical = title_to_canonical.get(raw_name, raw_name)
                if canonical in all_titles:
                    continue
                existing = char_static_map.setdefault(canonical, {})
                for k, v in static_data.items():
                    if not v:
                        continue
                    if k == "voice_tone" and v not in _VALID_VOICE_TONES:
                        continue
                    if k == "age_group" and v not in _VALID_AGE_GROUPS:
                        continue
                    if k in _FIXED_STATIC_FIELDS:
                        if not existing.get(k):
                            existing[k] = v
                    else:
                        existing[k] = _merge_text(existing.get(k, ""), str(v), max_parts=3)

            for raw_name, beh_data in (scene.get("character_behavioral") or {}).items():
                if not isinstance(beh_data, dict) or not beh_data:
                    continue
                canonical = title_to_canonical.get(raw_name, raw_name)
                if canonical in all_titles:
                    continue
                existing = char_behavioral_scene_map.setdefault(canonical, {})
                for k, v in beh_data.items():
                    if not v:
                        continue
                    existing[k] = _merge_text(existing.get(k, ""), str(v))

        # ── AI 입력 구성: 캐릭터별 취합 정보(static+behavioral 요약 대상) + 사건 목록
        char_info_lines = []
        for name in char_scenes:
            info = {}
            if char_static_map.get(name):
                info["static"] = char_static_map[name]
            if char_behavioral_scene_map.get(name):
                info["behavioral"] = char_behavioral_scene_map[name]
            if info:
                char_info_lines.append(f"[{name}] {json.dumps(info, ensure_ascii=False)}")
        char_block = ("Aggregated per-character info:\n" + "\n".join(char_info_lines)) if char_info_lines else ""

        events_summary = "\n".join(
            f"[{e['event_id']}] {e['name']}: {e['summary']}"
            for e in events_raw
        )
        event_block = f"Event list:\n{events_summary}"

        translate_block = ""
        if title or synopsis or genre or era:
            translate_block = f"\n\nTranslation source (source_language={source_language}):\ntitle: {title}\nsynopsis: {synopsis}\ngenre: {genre}\nera: {era}"

        combined_user = f"{char_block}\n\n{event_block}" if char_block else event_block
        combined_user += translate_block

        # initial_relations는 static/behavioral 출력 절단의 영향을 받지 않도록 별도 호출로 분리.
        # 관계 호출 실패가 static/behavioral 결과를 무효화하지 않도록 독립 코루틴으로 병렬 실행한다.
        relations_input = f"{char_block}\n\n{event_block}" if char_block else event_block
        rel_task = asyncio.create_task(
            _call_ai(RELATIONS_SYSTEM, relations_input, max_tokens=30000, is_adult=self.is_adult)
        )

        second_pass_ok = True
        try:
            if len(combined_user) > _SECOND_PASS_SPLIT_THRESHOLD:
                # 프롬프트가 너무 길어질 것으로 예상되면 캐릭터 분석/사건 분석 호출을 분리
                logger.debug("[DEBUG] dual second pass system")
                char_input = (char_block or event_block) + translate_block
                second_pass_system = SECOND_PASS_SYSTEM + _lang_directive(source_language)
                char_raw, event_raw = await asyncio.gather(
                    _call_ai(second_pass_system, char_input, max_tokens=30000, is_adult=self.is_adult),
                    _call_ai(second_pass_system, event_block, max_tokens=30000, is_adult=self.is_adult),
                )
                char_data = _parse_json(char_raw)
                event_data = _parse_json(event_raw)
                data = {
                    "character_static": char_data.get("character_static") or {},
                    "character_behavioral": char_data.get("character_behavioral") or {},
                    "event_dependencies": event_data.get("event_dependencies") or {},
                    "title_i18n": char_data.get("title_i18n") or {},
                    "synopsis_i18n": char_data.get("synopsis_i18n") or {},
                    "genre_i18n": char_data.get("genre_i18n") or {},
                    "era_i18n": char_data.get("era_i18n") or {},
                }
            else:
                logger.debug("[DEBUG] single second pass system")
                raw = await _call_ai(SECOND_PASS_SYSTEM + _lang_directive(source_language), combined_user, max_tokens=8192, is_adult=self.is_adult)
                data = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Second pass analysis failed: {e}")
            data = {}
            second_pass_ok = False

        try:
            rel_raw = await rel_task
            data["initial_relations"] = _parse_json(rel_raw).get("initial_relations") or []
        except Exception as e:
            logger.warning(f"Relations extraction failed: {e}")
            data.setdefault("initial_relations", [])

        deps = data.get("event_dependencies") or {}
        char_behavioral_map: dict[str, dict] = data.get("character_behavioral") or {}
        second_pass_static_map: dict[str, dict] = data.get("character_static") or {}

        normalized_behavioral: dict[str, dict] = {}
        for key, val in char_behavioral_map.items():
            canonical = title_to_canonical.get(key, key)
            existing = normalized_behavioral.get(canonical) or {}
            # 두 dict 병합: 어느 쪽이든 비어있지 않은 값을 우선 (실명 > 호칭)
            merged = {**val}
            for k, v in existing.items():
                if v:
                    merged[k] = v
            normalized_behavioral[canonical] = merged
        char_behavioral_map = normalized_behavioral

        # scene_id → 정규화된 실명 목록 역인덱스
        scene_canonical_map: dict[str, list[str]] = {}
        for canonical_name, scene_list in char_scenes.items():
            for s in scene_list:
                scene_canonical_map.setdefault(s["scene_id"], []).append(canonical_name)

        # 사건 모델 구성 (정규화된 char_behavioral_map 사용)
        priority_map = {e["event_id"]: max(0, min(3, int(e.get("priority") or 1))) for e in events_raw}

        events: list[SceneExtractedEvent] = []
        for e in events_raw:
            eid = e["event_id"]
            dep = deps.get(eid) or {}
            priority = priority_map[eid]
            focc_raw = e.get("first_occurrence_condition") or {}

            def _max_stage(s: dict) -> int:
                # 이 사건의 우선순위가 선행 사건보다 높을 때를 제외하고는 max_stage를 일괄 6으로 설정
                if priority > priority_map.get(s.get("event_id"), 0):
                    return _clamp_opt(s.get("max_stage"), 0, 6) or 6
                return 6

            socc = SceneEventSecondCondition(
                event_stages=[
                    {**s, "min_stage": _clamp_opt(s.get("min_stage"), 0, 6), "max_stage": _max_stage(s)}
                    for s in (dep.get("event_stages") or [])
                    if isinstance(s, dict)
                ],
                event_results=dep.get("event_results") or [],
            )

            events.append(SceneExtractedEvent(
                event_id=eid,
                name=e["name"],
                summary=e["summary"],
                priority=priority,
                scene_ids=e.get("scene_ids") or [],
                scene_stages=e.get("scene_stages") or {},
                stage_range=e.get("stage_range") or [],
                first_occurrence_condition=SceneEventFirstCondition(
                    time=focc_raw.get("time") or "",
                    character_changes=focc_raw.get("character_changes") or {},
                ),
                second_occurrence_condition=socc,
                required_characters=e.get("required_characters") or [],
                forbidden_characters=e.get("forbidden_characters") or [],
                character_locations=e.get("character_locations") or [],
                character_states=e.get("character_states") or [],
                character_relations=e.get("character_relations") or [],
                world_state=e.get("world_state") or {},
            ))

        all_names = sorted(
            (n for n in char_scenes if n),
            key=lambda n: len(char_scenes[n]),
            reverse=True,
        )

        # 씬 추출 behavioral과 SECOND_PASS behavioral 병합
        # AI 호출이 정상이면 단편적인 씬 원문 대신 SECOND_PASS 요약으로 대체, 실패 시에만 원문으로 보완
        for name, scene_beh in char_behavioral_scene_map.items():
            pass_beh = char_behavioral_map.get(name, {})
            if second_pass_ok and pass_beh:
                char_behavioral_map[name] = pass_beh
            else:
                merged: dict[str, str] = {}
                for k in set(scene_beh) | set(pass_beh):
                    sv, pv = scene_beh.get(k, ""), pass_beh.get(k, "")
                    merged[k] = _merge_text(sv, pv) if sv else pv
                char_behavioral_map[name] = merged

        # SECOND_PASS static → char_static_map 병합
        # AI 호출이 정상이면 단편적인 씬 원문 텍스트를 SECOND_PASS 요약으로 대체, 실패 시에만 원문에 보완 병합
        for name, pass_static in second_pass_static_map.items():
            if not isinstance(pass_static, dict) or not pass_static:
                continue
            canonical = title_to_canonical.get(name, name)
            if canonical in all_titles:
                continue
            existing = char_static_map.setdefault(canonical, {})
            for k, v in pass_static.items():
                if not v:
                    continue
                if k == "voice_tone" and v not in _VALID_VOICE_TONES:
                    continue
                if k == "age_group" and v not in _VALID_AGE_GROUPS:
                    continue
                if k in _FIXED_STATIC_FIELDS:
                    if not existing.get(k):
                        existing[k] = v
                elif second_pass_ok:
                    existing[k] = v
                else:
                    existing[k] = _merge_text(existing.get(k, ""), str(v))

        # secret/hidden/forbidden → char_static_map 병합
        for name in all_names:
            beh = char_behavioral_map.get(name) or {}
            secrets = {k: v for k, v in beh.items() if k in _SECRET_KEYS and v}
            if secrets:
                static = char_static_map.setdefault(name, {})
                for k, v in secrets.items():
                    static[k] = _merge_text(static.get(k, ""), v)

        protagonist = max(all_names, key=lambda n: len(char_scenes.get(n) or []), default=None)

        characters: list[SceneExtractedCharacter] = []
        for name in all_names:
            characters.append(SceneExtractedCharacter(
                name=name,
                titles=sorted(char_titles.get(name) or []),
                static=char_static_map.get(name) or {},
                behavioral={
                    k: v
                    for k, v in (char_behavioral_map.get(name) or {}).items()
                    if k in _BEHAVIORAL_KEYS
                },
                is_protagonist=(name == protagonist),
            ))


        # ── 💡 [신규] initial_relations 추출, 정규화 및 필터링 로직 추가
        raw_relations = data.get("initial_relations") or []
        if not isinstance(raw_relations, list):
            raw_relations = []

        relations: list[dict] = []
        for r in raw_relations:
            if not isinstance(r, dict):
                continue
            
            raw_a = str(r.get("char_a") or "").strip()
            raw_b = str(r.get("char_b") or "").strip()
            
            # 이름이 비어있으면 제외
            if not raw_a or not raw_b:
                continue
                
            # 대표 실명으로 치환
            canonical_a = title_to_canonical.get(raw_a, raw_a)
            canonical_b = title_to_canonical.get(raw_b, raw_b)
            
            # 단독 호칭 필터링 및 자기 자신과의 관계 형성 방지
            if canonical_a in all_titles or canonical_b in all_titles:
                continue
            if canonical_a == canonical_b:
                continue

            def _clamp_local(val) -> int:
                try:
                    return max(0, min(100, int(val if val is not None else 0)))
                except (ValueError, TypeError):
                    return 0

            relations.append({
                "char_a": canonical_a[:40],
                "char_b": canonical_b[:40],
                "affection": _clamp_local(r.get("affection")),
                "hostility": _clamp_local(r.get("hostility")),
                "trust": _clamp_local(r.get("trust")),
                "fear": _clamp_local(r.get("fear"))
            })

        title_i18n = data.get("title_i18n") or {}
        synopsis_i18n = data.get("synopsis_i18n") or {}
        genre_i18n = data.get("genre_i18n") or {}
        era_i18n = data.get("era_i18n") or {}

        return events, characters, scene_canonical_map, relations, scene_character_titles, title_i18n, synopsis_i18n, genre_i18n, era_i18n

    # ── 씬 최종 조립 ──────────────────────────────────────────

    def _build_final_scenes(
        self,
        scenes: list[dict],
        scene_event_map: dict[str, str],
        events: list,
        scene_canonical_map: dict[str, list[str]] | None = None,
        scene_character_titles: dict[str, dict[str, list[str]]] | None = None,
    ) -> list:
        from app.models.content import SceneInfo

        event_stage_map: dict[str, dict[str, list[int]]] = {}
        event_scene_ids: dict[str, list[str]] = {}
        event_stage_range: dict[str, list[int]] = {}
        for e in events:
            eid = e.event_id if hasattr(e, "event_id") else e.get("event_id", "")
            event_stage_map[eid] = e.scene_stages if hasattr(e, "scene_stages") else e.get("scene_stages", {})
            event_scene_ids[eid] = e.scene_ids if hasattr(e, "scene_ids") else e.get("scene_ids", [])
            event_stage_range[eid] = e.stage_range if hasattr(e, "stage_range") else e.get("stage_range", [])

        event_scene_idx: dict[str, dict[str, int]] = {
            eid: {sid: i for i, sid in enumerate(sids)}
            for eid, sids in event_scene_ids.items()
        }

        result = []
        for s in scenes:
            sid = s["scene_id"]
            eid = scene_event_map.get(sid, "")
            stage_labels = event_stage_map.get(eid, {}).get(sid, [])
            scene_ids_in_event = event_scene_ids.get(eid, [])
            scene_idx = event_scene_idx.get(eid, {}).get(sid, 0)
            event_stage = _calc_event_stage(
                scene_idx, len(scene_ids_in_event), event_stage_range.get(eid, [])
            )
            result.append(SceneInfo(
                scene_id=sid,
                text=s["text"],
                summary=s["summary"],
                characters=s.get("characters") or [],
                canonical_characters=(scene_canonical_map or {}).get(sid, []),
                character_titles=(scene_character_titles or {}).get(sid) or s.get("character_titles") or {},
                event_id=eid,
                event_stage=event_stage,
                event_stage_labels=stage_labels,
                offset=s.get("offset", 0),
                size=s.get("size", 0),
            ))
        return result


