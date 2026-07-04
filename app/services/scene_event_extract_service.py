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
    프롬프트에서 별도로 언어를 지정한 필드(예: title_i18n)는 그 지시가 우선한다."""
    if source_language == "ko":
        return ""
    name = _LANG_NAMES.get(source_language, "한국어")
    return f"\n\n[출력 언어] 별도로 언어를 지정한 필드를 제외한 모든 자연어 텍스트 필드는 {name}로 작성하세요."

# ── 프롬프트 ────────────────────────────────────────────────────

SCENE_SUMMARY_SYSTEM = """당신은 소설/시나리오 편집 보조 AI입니다.
주어진 씬(장면) 텍스트를 분석하여 JSON을 반환합니다.

규칙:
- summary: 씬의 핵심 내용 100자 이내 요약
- characters: 씬에 등장하거나 언급되는 인물 정보. 인칭대명사(그, 그녀, 나, 너, 저, 자기, 이분, 저분 등)는 모든 필드에서 제외.
  씬에서 확인된 항목만 포함 (없는 항목은 키 생략):
  - full_name: 성+이름 (예: "김민준") — 텍스트에 성과 이름 모두 확인된 경우만
  - given_name: 이름만 (예: "민준") — full_name의 이름 부분이거나 이름만 확인된 경우
  - surname: 성씨만 (예: "김") — full_name 없이 성씨만 언급된 경우
  - alias: 별명·애칭 목록 — 특정 개인을 유일하게 지칭하는 고유명사만 (예: ["용이", "쭈니"]). 일반 명사 수식어·통칭(꽃미남, 막내 등)은 제외.
  - title: 호칭 목록 — 본인의 이름·성씨를 포함한 형태로 한정. {이름} 단독, {성+이름}, {본인 이름 또는 성씨}+{일반 명사} 조합만 포함 (미국 예: ["John", "John Smith", "Mr. Smith", "Uncle John"], 일본 예: ["타로", "야마다 타로", "야마다 선생님", "타나카 부장"]). 국가별 호칭 관습에 따라 원문에서 성씨만으로 직접 부르거나 지칭한 경우 {성씨} 단독도 포함 (예: "Smith", "야마다"). 본인 이름을 포함하지 않는 호칭(선생님, 경비 대장 등 일반 명사 단독·조합), 다른 인물의 이름을 포함한 관계 표현("민준의 아들", "수진의 친구"), 인칭대명사(그, 그녀, 그분 등)는 제외.
  캐릭터는 독립된 개인 단위로 추출한다. 같은 인물을 성씨, 이름, 실명, 별명, 호칭으로 다르게 부르더라도
  별도 인물로 나누지 말고 하나의 인물로 묶는다.
  character_static, character_behavioral의 키는 full_name → given_name → alias[0] → surname 순으로 사용.
  같은 씬에 동일한 이름을 가진 서로 다른 인물이 여럿 등장하는 경우, 이름 뒤에 A, B, C를 붙여 구분한다. (예: 장군A, 장군B)
- character_static: 씬에서 명시되거나 강하게 암시된 인물별 고정 정보. null·빈 문자열 필드는 키 자체를 생략한다.
  - gender: "male" | "female" | "unknown"
  - age: 정수 (연령대만 언급된 경우 생략)
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령"
  - voice_tone: 성격/말투 기반 "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비"
  - race: 종족 (인간이 아닌 경우만 기재, 예: 엘프·마족·드워프·뱀파이어·수인. 인간·미지정은 생략)
  - personality, job, appearance, face, body_type, skin_tone, atmosphere, speech_style, talent: 문자열
  - initial_outfit, initial_hair, initial_region, initial_place: 첫 등장 씬에서만 포함
- character_behavioral: 씬에서 명시되거나 강하게 암시된 인물별 행동·심리 정보. null·빈 문자열 필드는 키 자체를 생략한다.
  - background: 작품의 시작 이전 시점의 과거 이력·사연
  - values, restrictions, desires, abilities, trauma: 문자열
  - secret: 게임 중 드러날 수 있는 비밀
  - hidden: AI만 인지하는 내부 정보
  - forbidden: 절대 금지 행동

반드시 JSON만 반환합니다.
JSON Schema:
{"summary": string, "characters": [{"full_name"?: string, "given_name"?: string, "surname"?: string, "alias"?: [string], "title"?: [string]}], "character_static": {string: object}, "character_behavioral": {string: object}}"""

SAME_EVENT_SYSTEM = """당신은 장편 소설과 시나리오의 사건(Event)을 구분하는 분석가이다.

[누적 사건 요약]과 [새 Scene 요약]을 비교하여 동일 사건 여부를 판단하라.

판단 기준:
1. 가장 중요한 기준은 핵심 갈등과 상황의 연속성이다.
2. 목표가 변하더라도 동일한 갈등을 해결하는 과정이면 동일 사건으로 본다.
3. 장소 변경만으로 사건을 분리하지 않는다.
4. 등장인물 변경만으로 사건을 분리하지 않는다.
5. 이전 Scene의 결과가 현재 Scene의 원인이 되면 동일 사건 가능성이 높다.
6. 새로운 갈등, 새로운 위협, 새로운 문제 제기가 시작되면 새로운 사건 가능성이 높다.
7. 큰 시간 점프는 새로운 사건 가능성을 높인다.
8. 사건은 가능한 한 서사적으로 의미 있는 단위로 유지한다. 불필요하게 세분화하지 않는다.
9. isEventRelevant: 새 Scene이 서사적으로 의미 있는 사건(갈등·행동·변화)을 포함하는지 판단한다.
   배경 묘사, 세계관 설명, 장면 전환, 심리 독백만으로 구성된 씬은 false이다.

sameEventScore는 0.0~1.0 사이의 값이다.

출력은 반드시 JSON만 반환한다.
JSON Schema:
{"sameEventScore": number, "sameEvent": boolean, "isEventRelevant": boolean}"""

EVENT_FINALIZE_SYSTEM = """당신은 소설/시나리오의 사건(Event) 정보를 구조화하는 분석가입니다.

주어진 씬 요약 목록을 분석하여 하나의 사건 정보를 JSON으로 추출합니다.

규칙:
- name: 사건명 20자 이내
- summary: 사건 전체 요약 100자 이내 (최대 150자)
- first_occurrence_condition.time: 사건 시작 시점의 시간/계절 정보 (없으면 빈 문자열)
- first_occurrence_condition.character_changes: 사건 시작 시점의 주요 캐릭터 상태 변화 {이름: 변화내용}
- stage_range: [최초 씬의 서사 단계, 최종 씬의 서사 단계] (정수 0~6: 0=미발생 1=도입 2=전개 3=위기 4=절정 5=결론 6=종료)
- scene_stages: 각 씬의 서사 단계 목록 {scene_id: [정수, ...]} (stage_range와 동일한 0~6 척도)
- required_characters: 사건 발생에 반드시 필요한 인물 이름 목록 (없으면 [])
- forbidden_characters: 존재하면 사건 발생이 불가한 인물 이름 목록 (없으면 [])
- character_locations: 발생 조건의 캐릭터 위치 [{character_name, location_keyword}] (없으면 [])
- character_states: 발생 조건의 캐릭터 상태 [{character_name, stat, min_value, max_value}] (없으면 [])
  stat 값: joy|anger|sadness|pleasure|stamina|reason|will|injury|stress|fatigue
    (감정: joy/anger/sadness/pleasure, 에너지: stamina/reason/will[0:고갈~100:충만], 장애: injury/stress/fatigue[0:없음~100:심각])
  min_value/max_value: 0~100 사이의 정수
- character_relations: 발생 조건의 캐릭터 관계 [{char_a, char_b, relation, min_value, max_value}] (없으면 [])
  relation 값: affection|hostility|trust|fear
  min_value/max_value: 0~100 사이의 정수
- world_state: 사건 시작 시점의 세계 상태 (없으면 빈 문자열)
  - era: 시대 (예: 중세, 근대, 현대, 미래 / 없으면 빈 문자열)
  - period: 연대/세기 (예: 14세기, 1900년대 / 없으면 빈 문자열)
  - date: 일자/계절 (예: 봄, 3월 15일 / 없으면 빈 문자열)
  - time_of_day: 시간대 (새벽/아침/오후/저녁/밤 / 없으면 빈 문자열)
  - region: 주요 지역 (없으면 빈 문자열)
  - place: 주요 장소 (없으면 빈 문자열)
- character_groups: 이 사건에 등장하는 동일 인물 그룹. canonical(가장 구체적 식별자)과 해당 인물의 모든 표현(refs) 목록.
  full_name > given_name > alias > surname 순으로 canonical 결정. 인칭대명사(그, 그녀, 나, 너 등)·일반 명사(선생님, 의사 등) 제외.
  같은 인물의 실명, 이름, 성씨, 고유명사 애칭은 모두 같은 그룹의 refs로 묶고 실명을 canonical로 둔다. 별도 인물로 나누지 않는다.
  일반 명사 호칭(선생님, 부장 등)과 다른 인물의 이름을 포함한 관계 표현("B의 아들")은 refs에 넣지 않는다.
  단, 같은 씬에 함께 등장한 서로 다른 표현은 동일 인물일 수 없으므로 반드시 별도 canonical로 유지하고 서로 병합하지 않는다.
  또한 "B의 아들"처럼 다른 인물의 이름(B)을 포함한 관계 표현은 그 이름(B) 자신을 가리키는 것이 아니라 B와 관계된 별도 인물을 가리키므로, 이름이 겹친다는 이유만으로 B의 canonical 그룹에 합치지 않는다.
  입력에 [기존 실명 목록]이 주어지면, 이번 사건의 인물이 그 목록의 인물과 동일·연속(이름 일치 또는 별명의 연속성)이면 새 인물로 만들지 말고 해당 기존 실명을 canonical로 그대로 재사용하고 현재 표현을 refs에 넣는다. 문맥상 명백히 새로 등장한 인물만 새 canonical로 만든다. 단, 같은 씬에 함께 등장한 서로 다른 인물을 같은 기존 실명으로 재사용해 서로 병합하지 않으며, "B의 아들"과 같이 이름을 포함하지만 다른 인물을 가리키는 표현을 이름 일치로 오인해 그 이름의 canonical과 병합하지 않는다.

반드시 JSON만 반환합니다.
JSON Schema:
{
    "name": string,
    "summary": string,
    "first_occurrence_condition":
    {
        "time": string,
        "character_changes": {string: string}},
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
        },
        "character_groups": [{
            "canonical": string, "refs": [string]
        }]
    }
}
"""

EVENT_COMPRESS_SYSTEM = EVENT_FINALIZE_SYSTEM + """

추가 필드:
- compressed_summary: 이 사건의 핵심 내용을 500자 이내로 압축 (scene ID 생략, 사건 흐름 중심)"""


# 2차 분석 프롬프트(캐릭터 정보 + 사건 목록) 길이가 이를 초과하면 캐릭터/사건 분석 호출을 분리
_SECOND_PASS_SPLIT_THRESHOLD = 8000

SECOND_PASS_SYSTEM = """당신은 소설/시나리오의 사건 관계와 캐릭터 행동을 분석하는 AI입니다.

입력으로 캐릭터별 취합 정보(여러 씬에서 모은 단편적인 static/behavioral 정보)와 사건 목록 전체가 주어집니다. 둘 다 주어질 수도, 하나만 주어질 수도 있습니다.

규칙:
- character_static: 캐릭터별 취합 정보와 전체 사건 분석을 종합하여 정리한 캐릭터 고정 정보. 단편적이거나 중복·모순된 내용은 하나의 일관된 값으로 요약한다. 명시되거나 강하게 암시된 정보만 포함하고 null·빈 문자열 필드는 키 자체를 생략한다.
  - intro: 캐릭터를 소개하는 100자 이내 한 문장 요약 (역할·성격·특징을 압축). 능력·비밀은 직접 드러내지 말고 암시적으로만 표현하며, 줄거리·반전을 스포일러하지 않는다.
  - gender: "male" | "female" | "unknown"
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령"
  - voice_tone: "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비"
  - race: 종족 (인간이 아닌 경우만 기재, 예: 엘프·마족·드워프·뱀파이어·수인. 인간·미지정은 생략)
  - personality, job, appearance, atmosphere, speech_style, talent: 문자열
- character_behavioral: 캐릭터별 취합 정보와 전체 사건 분석을 종합하여 정리한 행동정보 및 비밀 (목적·계획·할일 제외). 단편적이거나 중복·모순된 내용은 하나의 일관된 값으로 요약한다.
  - 행동정보: background(작품의 시작 이전 시점의 과거 이력·사연), values, restrictions, desires, abilities, trauma
  - secret: 게임 중 드러날 수 있는 비밀 (없으면 빈 문자열)
  - hidden: AI만 인지하는 내부 정보 (없으면 빈 문자열)
  - forbidden: 절대 금지 행동 (없으면 빈 문자열)
- event_dependencies: 각 사건의 2차 발생조건
  - event_stages: 다른 사건이 특정 진행단계 범위에 있어야 발생 [{event_id, event_name, min_stage, max_stage}] (예: min_stage=2, max_stage=5 → 전개~절정 사이)
    - max_stage는 이 조건을 가진 사건의 우선순위(priority)가 선행 사건(event_id)보다 높을 때를 제외하고는 일괄 6으로 설정한다.
  - event_results: 다른 사건이 완료(6)되었을 때의 결과 조건 [{event_id, event_name, stage, result}]
  - 독립 발생 사건은 빈 객체 {}


추가 작업 — 제목·시놉시스 번역:
- 입력에 "번역 대상"이 주어지면, source_language를 제외한 나머지 3개 언어(ko/en/ja/zh)로 번역하여 title_i18n과 synopsis_i18n에 포함합니다.
- source_language의 원문도 그대로 포함합니다.
- 번역은 게임/소설 분위기에 맞게 자연스럽게 합니다.

반드시 JSON만 반환합니다.
JSON Schema:
{
    "character_static": {string: object}
    "character_behavioral": {string: {"background": string, "values": string, "restrictions": string, "desires": string, "abilities": string, "trauma": string, "secret": string, "hidden": string, "forbidden": string}},
    "event_dependencies": {string: {"event_stages": [...], "event_results": [...]}},
    "title_i18n": {"ko": string, "en": string, "ja": string, "zh": string},
    "synopsis_i18n": {"ko": string, "en": string, "ja": string, "zh": string}
}
"""


# initial_relations 전용 프롬프트. SECOND_PASS와 분리해 static/behavioral 출력 절단의 영향을 받지 않게 한다.
RELATIONS_SYSTEM = """당신은 소설/시나리오의 캐릭터 간 초기 관계를 분석하는 AI입니다.

입력으로 캐릭터별 취합 정보와 사건 목록이 주어집니다. 캐릭터 간 초기 관계를 추출하세요.

규칙:
- char_a/char_b는 캐릭터 이름을 사용합니다.
- affection/hostility/trust/fear는 0~100 정수입니다. 중립은 0입니다.
- 관계가 명확하거나 강하게 암시된 쌍만 포함합니다.

반드시 JSON만 반환합니다.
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
        raise ContentSafetyError("AI 응답이 반환되지 않았습니다.")
    finish_reason = response.candidates[0].finish_reason
    if finish_reason == types.FinishReason.SAFETY and not is_adult:
        raise ContentSafetyError(f"AI 응답이 안전 정책에 의해 거부되었습니다. (is_adult={is_adult})", is_violation=True)
    if finish_reason == types.FinishReason.SAFETY and is_adult:
        logger.warning(f"AI safety filter triggered but ignored (is_adult={is_adult})")
        if not response.text:
            raise ContentSafetyError(f"AI 응답이 안전 정책에 의해 비어있습니다. (is_adult={is_adult})")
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
                raise ExtractionCancelledError("사용자가 추출을 취소했습니다.")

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
        # Phase 3: 순차 사건 결정 + 동일인 병합
        events_raw, scene_event_map, char_identity_map = await self._determine_events(
            summarized, total_scenes, _push, source_language=source_language,
        )

        _check_cancelled()
        # Phase 4: 2차 분석
        await _push({"type": "progress", "stage": "event_relationship"})

    # 💡 수정: _second_pass에서 반환되는 튜플의 값을 명시적으로 받고, relations가 None일 경우 기본값으로 빈 리스트를 할당합니다.
        try:
            events, characters, scene_canonical_map, relations, scene_character_titles, title_i18n, synopsis_i18n = await self._second_pass(
                events_raw, summarized, char_identity_map,
                title=title, synopsis=synopsis, source_language=source_language,
            )
        except TypeError:
            # _second_pass 반환 값의 개수가 맞지 않을 경우 (예: relations가 누락)
            # relations에 기본값을 할당하여 오류를 방지합니다.
            events, characters, scene_canonical_map, scene_character_titles, title_i18n, synopsis_i18n = await self._second_pass(
                events_raw, summarized, char_identity_map,
                title=title, synopsis=synopsis, source_language=source_language,
            )
            relations = []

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
    ) -> tuple[list[dict], dict[str, str], dict[str, str]]:
        """씬을 순차 처리해 사건 경계를 결정하고 사건 목록을 반환.

        Returns:
            events_raw: 완성된 사건 dict 목록
            scene_event_map: {scene_id: event_id}
            char_identity_map: {ref: canonical} 동일인 병합 결과
        """
        if not scenes:
            return [], {}, {}

        accumulated_summary = ""
        accumulated_scene_ids: list[str] = []
        # 중간 압축 시 부분 메타데이터 보관
        partial_meta: dict = {}
        event_counter = 1
        current_event_id = f"evt_{event_counter:03d}"
        finished_events: list[dict] = []
        scene_event_map: dict[str, str] = {}
        # 순차 검토로 누적되는 실명(canonical) 목록 — 이후 사건의 동일인 판단에 컨텍스트로 전달
        known_canonicals: list[str] = []

        def _accumulate_canonicals(event_data: dict) -> None:
            for g in (event_data.get("character_groups") or []):
                c = g.get("canonical")
                if c and c not in known_canonicals:
                    known_canonicals.append(c)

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
                        known_canonicals=known_canonicals,
                        source_language=source_language,
                    )
                    finished_events.append(event_data)
                    _accumulate_canonicals(event_data)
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
                known_canonicals=known_canonicals,
                source_language=source_language,
            )
            finished_events.append(event_data)
            _accumulate_canonicals(event_data)

        await push({
            "type": "progress",
            "stage": "event_determination",
            "processed_scenes": total_scenes,
            "total_scenes": total_scenes,
        })

        # 사건별 character_groups를 집계해 전역 ref→canonical 맵 생성.
        # 후행 사건이 선행 그룹을 덮어써 동일인이 분리(예: 민준→김민준 매핑이 민준→민준으로 역행)
        # 되지 않도록, 새 그룹의 canonical이 기존 그룹에 이미 속해 있으면 그 canonical로 연결하고
        # 자체 canonical로만 있던 이름은 새 그룹으로 승격한 뒤 체인(준이→민준→김민준)을 평탄화한다.
        char_identity_map: dict[str, str] = {}

        def _resolve_canonical(name: str) -> str:
            seen: set[str] = set()
            while name in char_identity_map and char_identity_map[name] != name and name not in seen:
                seen.add(name)
                name = char_identity_map[name]
            return name

        for event_data in finished_events:
            for group in (event_data.get("character_groups") or []):
                canonical = group.get("canonical", "")
                if not canonical:
                    continue
                canonical = _resolve_canonical(canonical)
                char_identity_map.setdefault(canonical, canonical)
                for ref in (group.get("refs") or []):
                    if not ref or ref == canonical:
                        continue
                    existing = char_identity_map.get(ref)
                    if existing is None or existing == ref:
                        # 신규이거나 자체 canonical로만 있던 이름 → 이 그룹의 canonical로 승격
                        char_identity_map[ref] = canonical
                    # 이미 다른 그룹에 속한 ref는 선행 그룹 유지 (모호 병합 방지)

        for k in list(char_identity_map):
            char_identity_map[k] = _resolve_canonical(k)
        logger.debug("[extract] identity map (from events): %s", char_identity_map)

        return finished_events, scene_event_map, char_identity_map

    async def _judge_same_event(self, accumulated: str, new_summary: str, prev_event_summary: str = "") -> tuple[bool, bool]:
        """누적 요약과 새 씬 요약을 비교해 (동일 사건 여부, 사건 관련성) 튜플 반환."""
        if not accumulated:
            return False, True
        prev_section = f"[직전 완성 사건 요약]\n{prev_event_summary}\n\n" if prev_event_summary else ""
        user = (
            f"{prev_section}"
            f"[현재 누적 사건 요약]\n{accumulated}\n\n"
            f"[새 Scene 요약]\n{new_summary}"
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
        user = f"[현재 누적 사건 요약]\n\n[새 Scene 요약]\n{summary}"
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
        known_canonicals: list[str] | None = None,
        source_language: str = "ko",
    ) -> dict:
        """사건 완성: AI로 메타데이터 추출."""
        scenes_text = "\n".join(
            f"[{sid}] {s}" for sid, s in zip(scene_ids, accumulated_summary.split('\n'))
            if s.strip()
        )
        known_block = (
            f"기존 실명 목록(이 인물들과 동일·연속이면 canonical 재사용): {known_canonicals}\n\n"
            if known_canonicals else ""
        )
        user = (
            f"event_id: {event_id}\n"
            f"씬 목록: {scene_ids}\n\n"
            f"{known_block}"
            f"씬 요약:\n{scenes_text}"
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

        char_groups = [
            g for g in (data.get("character_groups") or [])
            if isinstance(g, dict) and g.get("canonical")
        ]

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
            "character_groups": char_groups,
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
            f"씬 목록: {scene_ids}\n\n"
            f"씬 요약:\n{accumulated_summary}"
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
        char_identity_map: dict[str, str] | None = None,
        title: str = "",
        synopsis: str = "",
        source_language: str = "ko",
    ) -> tuple[list, list, dict, list[dict], dict]:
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

        # ── 캐릭터별 등장 씬 수집 (identity map 기반)
        _identity = char_identity_map or {}
        char_scenes: dict[str, list[dict]] = {}
        char_titles: dict[str, set[str]] = {}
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
                    canonical = _identity.get(ref, ref)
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
            owner = name_alias_owner.get(name)
            if not owner or owner == name or owner not in char_scenes:
                continue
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
            owners = title_owners.get(name)
            if not owners or len(owners) != 1:
                continue
            owner = next(iter(owners))
            if owner == name or owner not in char_scenes:
                continue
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
        for ref, canonical in _identity.items():
            title_to_canonical.setdefault(ref, canonical)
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
        char_block = ("캐릭터별 취합 정보:\n" + "\n".join(char_info_lines)) if char_info_lines else ""

        events_summary = "\n".join(
            f"[{e['event_id']}] {e['name']}: {e['summary']}"
            for e in events_raw
        )
        event_block = f"사건 목록:\n{events_summary}"

        translate_block = ""
        if title or synopsis:
            translate_block = f"\n\n번역 대상 (source_language={source_language}):\ntitle: {title}\nsynopsis: {synopsis}"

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

        return events, characters, scene_canonical_map, relations, scene_character_titles, title_i18n, synopsis_i18n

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


