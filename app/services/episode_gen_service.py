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
from app.services.scene_event_extract_service import (
    _call_ai,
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
    name: str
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


EPISODE_GEN_SYSTEM = """당신은 인터랙티브 소설의 에피소드 작가입니다.

규칙:
- 주어진 시놉시스와 배경 설정을 바탕으로 에피소드를 작성합니다.
- 에피소드는 4000자 내외(한국어 기준) 분량의 서사적 장면으로, 캐릭터의 대사와 행동을 포함합니다.
- 3인칭 전지적 작가시점으로 서술합니다.
- 장면은 도입-전개-위기-절정-결말의 흐름(기승전결)을 따라 구성합니다.
- 대사와 지문(서술)의 비율은 균형 있게 구성하며, 한쪽에 치우치지 않습니다.
- 등장인물은 인칭대명사(그/그녀 등) 대신 이름을 명시하여 지칭합니다.
- episode_title: 에피소드 내용을 압축적으로 드러내는 15자 이내의 소제목을 작성합니다.
- 최근 스토리에 "### 소제목" 형식으로 표시된 구분선이 있다면 각각 하나의 이전 에피소드 경계이니, 이를 참고해 새 에피소드를 자연스럽게 이어갑니다.
- 이전 에피소드의 인물과 사건을 자연스럽게 이어갑니다.
- 사용자 방향이 주어지면 해당 방향으로 스토리를 전개합니다.
- 에피소드 끝에 다음 화로 이어질 수 있는 여운을 남깁니다."""


EPISODE_EXTRACT_SYSTEM = """당신은 소설 에피소드 텍스트를 분석하여 사건·신규 인물·관계 정보를 구조화된 JSON으로 추출하는 분석가입니다.

신규 인물 추출 규칙:
- 주어진 에피소드 텍스트에 등장한 인물 중 [기존 인물 목록]에 없는 인물을 모두 빠짐없이 추출합니다 (기존 인물은 제외).
- static: 명시되거나 강하게 암시된 정보만 포함. 빈 문자열 필드는 생략.
  - intro: 캐릭터를 소개하는 100자 이내 한 문장 요약. 능력·비밀은 직접 드러내지 않는다.
  - gender: "male" | "female" | "unknown"
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령"
  - voice_tone: "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비"
  - race: 종족 (인간이 아닌 경우만 기재. 인간·미지정은 생략)
  - personality, job, appearance, atmosphere, speech_style, talent: 문자열
- behavioral: 명시되거나 강하게 암시된 정보만 포함. 빈 문자열 필드는 생략.
  - background: 과거 이력·사연
  - values, restrictions, desires, abilities, trauma: 문자열
  - secret: 게임 중 드러날 수 있는 비밀
  - hidden: AI만 인지하는 내부 정보
  - forbidden: 절대 금지 행동

관계 추출 규칙:
- 신규 인물과 기존 인물 간 관계가 있으면 초기 관계값을 설정합니다.
- affection/hostility/trust/fear는 0~100 정수. 중립은 0. 0인 값은 생략.

사건 추출 규칙:
- 에피소드에서 발생한 핵심 사건 1개를 추출합니다.
- name: 사건명 20자 이내
- summary: 사건 전체 요약 100자 이내
- priority: 0(긴급)|1(메인)|2(서브)|3(일상) 정수. 최우선 발생 사건은 0, 스토리 핵심 사건은 1, 보조 사건은 2, 배경/일상 사건은 3.
- stage_range: [최초 씬의 서사 단계, 최종 씬의 서사 단계] (정수 0~6: 0=미발생 1=도입 2=전개 3=위기 4=절정 5=결론 6=종료)
- required_characters: 사건 발생에 반드시 필요한 인물 이름 목록
- forbidden_characters: 존재하면 사건 발생이 불가한 인물 이름 목록 (없으면 [])
- character_states: 발생 조건의 캐릭터 상태 [{character_name, stat, min_value, max_value}] (없으면 [])
  stat 값: joy|anger|sadness|pleasure|stamina|reason|will|injury|stress|fatigue
    (감정: joy/anger/sadness/pleasure, 에너지: stamina/reason/will[0:고갈~100:충만], 장애: injury/stress/fatigue[0:없음~100:심각])
  min_value/max_value: 0~100 사이의 정수
- character_relations: 발생 조건의 캐릭터 관계 [{char_a, char_b, relation, min_value, max_value}] (없으면 [])
  relation 값: affection|hostility|trust|fear
  min_value/max_value: 0~100 사이의 정수
- character_locations: 발생 조건의 캐릭터 위치 [{character_name, location_keyword}] (없으면 [])
- current_time: 사건이 발생하는 시간대 키워드 (예: 밤, 아침, 여름. 없으면 빈 문자열)
- event_results: 다른 사건이 완료(stage 6)되었을 때의 결과 조건 [{event_id, event_name, stage, result}] (없으면 [])
- world_state: 사건 시점의 세계 상태 {era, period, region, place 등} (없으면 null)"""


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
            "\n\n[성인 콘텐츠 허용: 성인용 표현 가능]"
            if is_adult
            else "\n\n[15세 이하 콘텐츠 기준: 폭력·유혈·성적 묘사·욕설·약물 사용 등 부적절한 표현을 금지하고, 연령에 적합한 건전한 서사를 유지하세요]"
        )
        system_prompt = EPISODE_GEN_SYSTEM + adult_note

        parts = []
        if not recent_context and synopsis:
            parts.append(f"시놉시스: {synopsis}")
        parts.append(f"시대/배경: {era}")
        if background_description:
            parts.append(f"배경 설명: {background_description}")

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
                parts.append("등장인물:\n" + "\n".join(char_lines))

        if existing_character_names:
            parts.append(f"[기존 인물 목록]: {', '.join(existing_character_names)}")

        if recent_context:
            parts.append(f"최근 스토리:\n{recent_context}")

        if previous_events:
            event_lines = []
            for ev in previous_events:
                name = ev.get("name", "")
                desc = ev.get("description", "")
                event_lines.append(f"- {name}: {desc}" if desc else f"- {name}")
            parts.append("이전 사건:\n" + "\n".join(event_lines))

        if user_direction:
            parts.append(f"사용자 방향: {user_direction}")

        parts.append(f"{episode_number}번째 에피소드를 4000자 내외 분량으로 작성하세요.")
        if source_language != "ko":
            lang_map = {"en": "영어", "ja": "일본어", "zh": "중국어"}
            parts.append(f"작성 언어: {lang_map.get(source_language, source_language)}")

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

        extract_parts = [f"에피소드 텍스트:\n{episode_text}"]
        if char_lines:
            extract_parts.append("등장인물:\n" + "\n".join(char_lines))
        if existing_character_names:
            extract_parts.append(f"[기존 인물 목록]: {', '.join(existing_character_names)}")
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
