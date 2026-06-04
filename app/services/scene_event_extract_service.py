"""
v2.5 씬 기반 사건 추출 서비스

파이프라인:
  1. context → 씬(scene) 분할 (600-1200자)
  2. 씬별 AI 요약 병렬 추출
  3. 씬 순차 처리 → 동일 사건 판단 → 사건 완성
  4. 전체 사건 2차 분석 (사건 관계, 캐릭터 행동정보)
"""
import asyncio
import hashlib
import json
import logging
import re
from collections import OrderedDict
from functools import partial
from typing import Callable

logger = logging.getLogger(__name__)

# 동일 (system, user, max_tokens) 입력에 대한 AI 응답 캐시 (프로세스 수명 동안 유지)
_AI_CACHE: OrderedDict[str, str] = OrderedDict()
_AI_CACHE_MAX = 500

MIN_SCENE = 600
MAX_SCENE = 1200

_STAGE_INT = {"미발생": 0, "도입": 1, "전개": 2, "위기": 3, "절정": 4, "결론": 5, "종료": 6}

# 캐릭터 추출 결과에서 제외할 일반 명사

def _calc_event_stage(scene_idx: int, total: int, stage_range: list[str]) -> float:
    """씬의 사건 내 순서를 stage_range 사이에서 선형 보간한 float (0.0~6.0)."""
    s_min = float(_STAGE_INT.get(stage_range[0], 1) if stage_range else 1)
    s_max = float(_STAGE_INT.get(stage_range[-1], 5) if stage_range else 5)
    if total <= 1:
        return s_min
    return round(s_min + (scene_idx / (total - 1)) * (s_max - s_min), 2)
MAX_ACCUMULATED = 1500
COMPRESSED_LEN = 500
SAME_EVENT_THRESHOLD = 0.6
MAX_PARALLEL = 3  # 동시 AI 호출 제한

# ── 프롬프트 ────────────────────────────────────────────────────

SCENE_SUMMARY_SYSTEM = """당신은 소설/시나리오 편집 보조 AI입니다.
주어진 씬(장면) 텍스트를 분석하여 JSON을 반환합니다.

규칙:
- summary: 씬의 핵심 내용 100자 이내 요약 (한국어)
- characters: 씬에 등장하거나 언급되는 인물의 고유 이름(proper name)만 포함한다. 고유 이름이란 특정 인물을 식별하는 이름이다. 다음은 포함하지 않는다: ① 대명사 (그, 그녀, 나, 너, 저, 자기, 이분, 저분 등), ② 성별·연령 일반 지칭 (남자, 여자, 노인, 소년, 아이 등), ③ 역할·직함·직업만으로 지칭되는 불특정 인물 (병사, 상인, 경비, 기사, 하인, 마법사 등), ④ 집단 지칭 (무리, 군중, 백성, 주민 등). 같은 씬에 동일한 이름을 가진 서로 다른 인물이 여럿 등장하는 경우, 이름 뒤에 A, B, C를 붙여 구분한다. (예: 장군A, 장군B)
- character_titles: 각 인물에 대해 사용된 호칭 목록 (예: "그", "선생님", "오빠", "그녀"). characters의 이름(suffix 포함)을 key로 사용한다.
- character_static: 씬에서 명시되거나 강하게 암시된 인물별 고정 정보. null·빈 문자열 필드는 키 자체를 생략한다.
  - gender: "male" | "female" | "unknown"
  - age: 정수 (연령대만 언급된 경우 생략)
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령"
  - voice_tone: 성격/말투 기반 "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비"
  - personality, job, appearance, face, body_type, skin_tone, atmosphere, speech_style, talent: 문자열
  - initial_outfit, initial_hair, initial_region, initial_place: 첫 등장 씬에서만 포함
- character_behavioral: 씬에서 명시되거나 강하게 암시된 인물별 행동·심리 정보. null·빈 문자열 필드는 키 자체를 생략한다.
  - background, values, restrictions, desires, abilities, trauma: 문자열
  - secret: 게임 중 드러날 수 있는 비밀
  - hidden: AI만 인지하는 내부 정보
  - forbidden: 절대 금지 행동

반드시 JSON만 반환합니다.
JSON Schema:
{"summary": string, "characters": [string], "character_titles": {string: [string]}, "character_static": {string: object}, "character_behavioral": {string: object}}"""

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

sameEventScore는 0.0~1.0 사이의 값이다.

출력은 반드시 JSON만 반환한다.
JSON Schema:
{"sameEventScore": number, "sameEvent": boolean}"""

EVENT_FINALIZE_SYSTEM = """당신은 소설/시나리오의 사건(Event) 정보를 구조화하는 분석가입니다.

주어진 씬 요약 목록을 분석하여 하나의 사건 정보를 JSON으로 추출합니다.

규칙:
- name: 사건명 20자 이내
- summary: 사건 전체 요약 100자 이내 (최대 150자)
- first_occurrence_condition.time: 사건 시작 시점의 시간/계절 정보 (없으면 빈 문자열)
- first_occurrence_condition.character_changes: 사건 시작 시점의 주요 캐릭터 상태 변화 {이름: 변화내용}
- stage_range: [최초 씬의 서사 단계명, 최종 씬의 서사 단계명]
- scene_stages: 각 씬의 서사 단계 목록 {scene_id: [단계명, ...]}
  서사 단계명 예시: 발단 갈등 고조 위기 절정 반전 해소 결말
- required_characters: 사건 발생에 반드시 필요한 인물 이름 목록 (없으면 [])
- forbidden_characters: 존재하면 사건 발생이 불가한 인물 이름 목록 (없으면 [])
- character_locations: 발생 조건의 캐릭터 위치 [{character_name, location_keyword}] (없으면 [])
- character_states: 발생 조건의 캐릭터 상태 [{character_name, stat, min_value, max_value}]
  stat 값: joy|anger|sadness|pleasure|stress|madness|lethargy|stamina|fatigue|injury
- character_relations: 발생 조건의 캐릭터 관계 [{char_a, char_b, relation, min_value, max_value}]
  relation 값: affection|hostility|trust|fear
- world_state: 사건 시작 시점의 세계 상태 (없으면 빈 문자열)
  - era: 시대 (예: 중세, 근대, 현대, 미래 / 없으면 빈 문자열)
  - period: 연대/세기 (예: 14세기, 1900년대 / 없으면 빈 문자열)
  - date: 일자/계절 (예: 봄, 3월 15일 / 없으면 빈 문자열)
  - time_of_day: 시간대 (새벽/아침/오후/저녁/밤 / 없으면 빈 문자열)
  - region: 주요 지역 (없으면 빈 문자열)
  - place: 주요 장소 (없으면 빈 문자열)

반드시 JSON만 반환합니다.
JSON Schema:
{"name": string, "summary": string, "first_occurrence_condition": {"time": string, "character_changes": {string: string}}, "stage_range": [string, string], "scene_stages": {string: [string]}, "required_characters": [string], "forbidden_characters": [string], "character_locations": [{"character_name": string, "location_keyword": string}], "character_states": [{"character_name": string, "stat": string, "min_value": number|null, "max_value": number|null}], "character_relations": [{"char_a": string, "char_b": string, "relation": string, "min_value": number|null, "max_value": number|null}], "world_state": {"era": string, "period": string, "date": string, "time_of_day": string, "region": string, "place": string}}"""

EVENT_COMPRESS_SYSTEM = EVENT_FINALIZE_SYSTEM + """

추가 필드:
- compressed_summary: 이 사건의 핵심 내용을 500자 이내로 압축 (scene ID 생략, 사건 흐름 중심)"""


SECOND_PASS_SYSTEM = """당신은 소설/시나리오의 사건 관계와 캐릭터 행동을 분석하는 AI입니다.

주어진 사건 목록 전체를 분석합니다.

규칙:
- event_dependencies: 각 사건의 2차 발생조건
  - event_stages: 다른 사건이 특정 진행단계 범위에 있어야 발생 [{event_id, event_name, min_stage, max_stage}] (예: min_stage=2, max_stage=5 → 전개~절정 사이)
  - event_results: 다른 사건이 완료(6)되었을 때의 결과 조건 [{event_id, event_name, stage, result}]
  - 독립 발생 사건은 빈 객체 {}
- character_actions: 캐릭터 행동정보 및 비밀 (목적·계획·할일 제외)
  - 행동정보: background, values, restrictions, desires, abilities, trauma
  - secret: 게임 중 드러날 수 있는 비밀 (없으면 빈 문자열)
  - hidden: AI만 인지하는 내부 정보 (없으면 빈 문자열)
  - forbidden: 절대 금지 행동 (없으면 빈 문자열)
- character_static: 전체 사건 분석에서 확인된 캐릭터 고정 정보. 명시되거나 강하게 암시된 정보만 포함하고 null·빈 문자열 필드는 키 자체를 생략한다.
  - gender: "male" | "female" | "unknown"
  - age_group: "아동" | "청소년" | "청년" | "성인" | "중년" | "고령"
  - voice_tone: "활발" | "냉정" | "다정" | "병약" | "차분" | "거침" | "고상" | "신비"
  - personality, job, appearance, atmosphere, speech_style, talent: 문자열

반드시 JSON만 반환합니다.
JSON Schema:
{"event_dependencies": {string: {"event_stages": [...], "event_results": [...]}}, "character_actions": {string: {"background": string, "values": string, "restrictions": string, "desires": string, "abilities": string, "trauma": string, "secret": string, "hidden": string, "forbidden": string}}, "character_static": {string: object}}"""


# ── 헬퍼 함수 ───────────────────────────────────────────────────

# static 필드 중 열거형/단일값 — 선착순 유지 (텍스트 병합 제외)
_FIXED_STATIC_FIELDS = {
    "gender", "age", "age_group", "voice_tone",
    "initial_outfit", "initial_hair", "initial_region", "initial_place",
}


def _merge_text(existing: str, new_val: str) -> str:
    """기존 텍스트에 신규 정보 추가. 중복이면 그대로 반환."""
    if not existing:
        return new_val
    if new_val in existing:
        return existing
    return existing + "; " + new_val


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


async def _call_ai(system: str, user: str, max_tokens: int = 1024, retries: int = 2) -> str:
    # 동일 입력은 캐시에서 반환 (재시도/재추출 시 AI 호출 절감)
    cache_key = hashlib.sha256(
        f"{system}\x00{user}\x00{max_tokens}".encode()
    ).hexdigest()
    if cache_key in _AI_CACHE:
        logger.debug(f"AI cache hit (key={cache_key[:8]})")
        return _AI_CACHE[cache_key]

    try:
        import vertexai
        from vertexai.generative_models import GenerativeModel
        from app.core.config import get_settings

        settings = get_settings()
        vertexai.init(project=settings.gcp_project_id, location=settings.vertex_ai_location)
        model = GenerativeModel(
            model_name=settings.vertex_ai_model,
            system_instruction=system,
        )
        loop = asyncio.get_event_loop()
    except ImportError:
        logger.warning("vertexai not available")
        return "{}"

    last_exc: Exception = RuntimeError("AI call did not execute")
    for attempt in range(retries + 1):
        try:
            response = await loop.run_in_executor(
                None,
                partial(
                    model.generate_content,
                    user,
                    generation_config={
                        "temperature": 0.0,
                        "max_output_tokens": max_tokens,
                        "response_mime_type": "application/json",
                    },
                ),
            )
            # 토큰 초과로 응답이 잘렸는지 감지
            if response.candidates:
                finish_reason = getattr(response.candidates[0], 'finish_reason', None)
                try:
                    from vertexai.generative_models import FinishReason
                    if finish_reason == FinishReason.MAX_TOKENS:
                        logger.warning(
                            f"AI output truncated (max_tokens={max_tokens}, "
                            f"response_len={len(response.text)}): {response.text[:80]}..."
                        )
                except (ImportError, AttributeError):
                    pass

            text = response.text
            # 성공 시 캐시 저장 (FIFO, 최대 500개)
            if len(_AI_CACHE) >= _AI_CACHE_MAX:
                _AI_CACHE.popitem(last=False)
            _AI_CACHE[cache_key] = text
            return text

        except Exception as e:
            last_exc = e
            if attempt < retries:
                wait = 2 ** attempt  # 1s, 2s
                logger.warning(
                    f"AI call failed (attempt {attempt + 1}/{retries + 1}), "
                    f"retry in {wait}s: {e}"
                )
                await asyncio.sleep(wait)

    logger.error(f"AI call failed after {retries + 1} attempts: {last_exc}")
    raise last_exc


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
    ) -> dict:
        total_chars = len(context)

        async def _push(data: dict) -> None:
            if progress_queue is not None:
                await progress_queue.put(data)

        # Phase 1: 씬 분할
        scene_dicts = _split_into_scenes(context)
        scenes = [
            {"scene_id": f"scene_{i + 1:03d}", "text": d["text"], "offset": d["offset"], "size": d["size"]}
            for i, d in enumerate(scene_dicts)
        ]
        total_scenes = len(scenes)
        logger.info(f"Split context ({total_chars}chars) into {total_scenes} scenes")

        # Phase 2: 병렬 씬 요약
        await _push({
            "type": "progress",
            "stage": "scene_extraction",
            "accumulated_chars": 0,
            "total_chars": total_chars,
        })
        summarized = await self._extract_all_summaries(scenes, total_chars, _push)

        # Phase 3: 순차 사건 결정
        events_raw, scene_event_map = await self._determine_events(
            summarized, total_scenes, _push
        )

        # Phase 4: 2차 분석
        await _push({"type": "progress", "stage": "event_relationship"})
        events, characters, scene_canonical_map = await self._second_pass(events_raw, summarized)

        # max 제한 적용 (우선도 낮은 사건부터 제거)
        events = sorted(events, key=lambda e: e.priority)[:max_events]
        characters = characters[:max_characters]

        # 씬에 event_id / stage_labels / canonical_characters 부여
        final_scenes = self._build_final_scenes(summarized, scene_event_map, events, scene_canonical_map)

        return {
            "scenes": [s.model_dump() for s in final_scenes],
            "events": [e.model_dump() for e in events],
            "characters": [c.model_dump() for c in characters],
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
    ) -> list[dict]:
        # # 병렬 처리 (동시 MAX_PARALLEL=3개)
        # semaphore = asyncio.Semaphore(MAX_PARALLEL)
        # async def _one(scene): ...
        # results = await asyncio.gather(*[_one(s) for s in scenes])

        accumulated_chars = 0
        results = []
        for scene in scenes:
            try:
                raw = await _call_ai(
                    SCENE_SUMMARY_SYSTEM,
                    _truncate_at_sentence(scene["text"], 3000),
                    max_tokens=1024,
                )
                data = _parse_json(raw)
            except Exception as e:
                logger.warning(f"Scene summary failed for {scene['scene_id']}: {e}")
                data = {}

            accumulated_chars += len(scene["text"])
            await push({
                "type": "progress",
                "stage": "scene_extraction",
                "accumulated_chars": min(accumulated_chars, total_chars),
                "total_chars": total_chars,
            })
            results.append({
                "scene_id": scene["scene_id"],
                "text": scene["text"],
                "offset": scene.get("offset", 0),
                "size": scene.get("size", 0),
                "summary": str(data.get("summary") or scene["text"][:100]),
                "characters": [str(c) for c in data.get("characters") or []],
                "character_titles": data.get("character_titles") or {},
                "character_static": data.get("character_static") or {},
            })
        return results

    # ── Phase 3 ───────────────────────────────────────────────

    async def _determine_events(
        self,
        scenes: list[dict],
        total_scenes: int,
        push: Callable,
    ) -> tuple[list[dict], dict[str, str]]:
        """씬을 순차 처리해 사건 경계를 결정하고 사건 목록을 반환.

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
                # 첫 씬 = 도입부, AI 호출 없이 현재 사건에 포함
                accumulated_summary = summary
                accumulated_scene_ids = [sid]
                scene_event_map[sid] = current_event_id
            else:
                # 동일 사건 판단
                prev_event_summary = finished_events[-1]["summary"] if finished_events else ""
                is_same = await self._judge_same_event(accumulated_summary, summary, prev_event_summary)

                if is_same:
                    accumulated_summary += "\n" + summary
                    accumulated_scene_ids.append(sid)
                    scene_event_map[sid] = current_event_id

                    # 누적 1500자 이상이면 중간 압축
                    if len(accumulated_summary) >= MAX_ACCUMULATED:
                        new_meta, compressed = await self._compress_event(
                            accumulated_summary, accumulated_scene_ids, current_event_id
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
            )
            finished_events.append(event_data)

        await push({
            "type": "progress",
            "stage": "event_determination",
            "processed_scenes": total_scenes,
            "total_scenes": total_scenes,
        })

        return finished_events, scene_event_map

    async def _judge_same_event(self, accumulated: str, new_summary: str, prev_event_summary: str = "") -> bool:
        """누적 요약과 새 씬 요약을 비교해 동일 사건 여부를 반환."""
        if not accumulated:
            return False
        prev_section = f"[직전 완성 사건 요약]\n{prev_event_summary}\n\n" if prev_event_summary else ""
        user = (
            f"{prev_section}"
            f"[현재 누적 사건 요약]\n{accumulated}\n\n"
            f"[새 Scene 요약]\n{new_summary}"
        )
        try:
            raw = await _call_ai(SAME_EVENT_SYSTEM, user, max_tokens=256)
            data = _parse_json(raw)
            score = float(data.get("sameEventScore", 0.0))
            same = bool(data.get("sameEvent", False))
            return score >= SAME_EVENT_THRESHOLD and same
        except Exception as e:
            logger.warning(f"Same event judgment failed: {e}")
            return True  # 오류 시 보수적으로 같은 사건으로 처리

    async def _finalize_event(
        self,
        accumulated_summary: str,
        scene_ids: list[str],
        event_id: str,
        priority: int,
        partial_meta: dict,
    ) -> dict:
        """사건 완성: AI로 메타데이터 추출."""
        scenes_text = "\n".join(
            f"[{sid}] {s}" for sid, s in zip(scene_ids, accumulated_summary.split('\n'))
            if s.strip()
        )
        user = (
            f"event_id: {event_id}\n"
            f"씬 목록: {scene_ids}\n\n"
            f"씬 요약:\n{scenes_text}"
        )
        try:
            raw = await _call_ai(EVENT_FINALIZE_SYSTEM, user, max_tokens=1536)
            data = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Event finalization failed for {event_id}: {e}")
            data = {}

        # partial_meta에서 이미 추출된 scene_stages 병합
        scene_stages = dict(partial_meta.get("scene_stages") or {})
        new_stages = data.get("scene_stages") or {}
        if isinstance(new_stages, dict):
            scene_stages.update(new_stages)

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
            "stage_range": list(data.get("stage_range") or []),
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
            "character_actions": {},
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
    ) -> tuple[dict, str]:
        """누적 요약 1500자↑ 시 중간 메타 추출 + 500자로 압축."""
        user = (
            f"event_id: {event_id}\n"
            f"씬 목록: {scene_ids}\n\n"
            f"씬 요약:\n{accumulated_summary}"
        )
        try:
            raw = await _call_ai(EVENT_COMPRESS_SYSTEM, user, max_tokens=1536)
            data = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Event compression failed for {event_id}: {e}")
            data = {}

        compressed = str(data.get("compressed_summary") or accumulated_summary[-COMPRESSED_LEN:])[:COMPRESSED_LEN]
        partial = {
            "scene_stages": data.get("scene_stages") or {},
        }
        return partial, compressed

    # ── Phase 4 ───────────────────────────────────────────────

    async def _second_pass(
        self,
        events_raw: list[dict],
        scenes: list[dict],
    ) -> tuple[list, list, dict]:
        """2차 분석: 사건 관계 + 캐릭터 행동정보 + 캐릭터 고정정보 추출."""
        from app.models.content import (
            SceneExtractedEvent, SceneExtractedCharacter,
            SceneEventFirstCondition, SceneEventSecondCondition,
        )

        if not events_raw:
            return [], [], {}

        events_summary = "\n".join(
            f"[{e['event_id']}] {e['name']}: {e['summary']}"
            for e in events_raw
        )
        user = f"사건 목록:\n{events_summary}"

        try:
            raw = await _call_ai(SECOND_PASS_SYSTEM, user, max_tokens=3072)
            data = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Second pass analysis failed: {e}")
            data = {}

        deps = data.get("event_dependencies") or {}
        char_actions_map: dict[str, dict] = data.get("character_actions") or {}
        second_pass_static_map: dict[str, dict] = data.get("character_static") or {}

        _BEHAVIORAL_KEYS = {"background", "values", "restrictions", "desires", "abilities", "trauma"}
        _SECRET_KEYS = {"secret", "hidden", "forbidden"}

        # ── 캐릭터별 등장 씬 수집 (사건 모델 구성 전에 먼저 실행)
        char_scenes: dict[str, list[dict]] = {}
        char_titles: dict[str, set[str]] = {}
        for scene in scenes:
            for name in (scene.get("characters") or []):
                char_scenes.setdefault(name, []).append(scene)
            for name, titles in (scene.get("character_titles") or {}).items():
                char_titles.setdefault(name, set()).update(titles or [])

        # 씬별 추출 결과 디버그
        for scene in scenes:
            sid = scene["scene_id"]
            names = scene.get("characters") or []
            titles = scene.get("character_titles") or {}
            logger.debug(
                "[extract] scene=%s | characters=%s | titles=%s",
                sid, names, {k: list(v) for k, v in titles.items()},
            )

        # full name 흡수: 성+이름이 이름(given name)을 호칭으로 귀속
        # (예: "김민준" → "민준" 흡수 O, "박민준" → "김민준" 흡수 X)
        # short_name이 long_name 없이 독립 등장하는 씬이 있으면 실명으로 간주, 흡수 안 함
        raw_names = sorted([n for n in char_scenes if n], key=len, reverse=True)
        for i, long_name in enumerate(raw_names):
            long_scene_ids = {s["scene_id"] for s in char_scenes.get(long_name, [])}
            for short_name in raw_names[i + 1:]:
                if len(short_name) >= 2 and long_name.endswith(short_name):
                    short_scene_ids = {s["scene_id"] for s in char_scenes.get(short_name, [])}
                    if short_scene_ids - long_scene_ids:
                        # short_name만 등장하는 씬 존재 → 독립 실명, 흡수 안 함
                        logger.debug(
                            "[extract] absorb SKIP: '%s' has independent scenes not in '%s'",
                            short_name, long_name,
                        )
                        continue
                    char_titles.setdefault(long_name, set()).add(short_name)
                    logger.debug("[extract] absorb: '%s' → '%s'", short_name, long_name)
                    break

        # 호칭 역추적: 실명 미등장 씬을 호칭 매핑으로 복원
        for name, titles in char_titles.items():
            seen = {s["scene_id"] for s in char_scenes.get(name, [])}
            for title in titles:
                for s in char_scenes.get(title, []):
                    if s["scene_id"] not in seen:
                        char_scenes.setdefault(name, []).append(s)
                        seen.add(s["scene_id"])

        # 호칭 전용 항목 제거 (실명으로 흡수된 것)
        all_titles = {t for ts in char_titles.values() for t in ts}
        char_scenes = {n: v for n, v in char_scenes.items() if n not in all_titles}

        # 병합 결과 디버그
        logger.debug("[extract] merge result:")
        for name, scene_list in char_scenes.items():
            titles_for = sorted(char_titles.get(name) or [])
            scene_ids = [s["scene_id"] for s in scene_list]
            logger.debug("  name='%s' | titles=%s | scenes=%s", name, titles_for, scene_ids)

        # 호칭 → 실명 역인덱스 구성 후 char_actions_map 정규화
        # (AI가 "그", "선생님" 등 호칭으로 character_actions 반환할 경우 실명으로 변환)
        title_to_canonical: dict[str, str] = {}
        for name, titles in char_titles.items():
            for t in titles:
                title_to_canonical.setdefault(t, name)

        normalized_actions: dict[str, dict] = {}
        for key, val in char_actions_map.items():
            canonical = title_to_canonical.get(key, key)
            existing = normalized_actions.get(canonical) or {}
            # 두 dict 병합: 어느 쪽이든 비어있지 않은 값을 우선 (실명 > 호칭)
            merged = {**val}
            for k, v in existing.items():
                if v:
                    merged[k] = v
            normalized_actions[canonical] = merged
        char_actions_map = normalized_actions

        # scene_id → 정규화된 실명 목록 역인덱스
        scene_canonical_map: dict[str, list[str]] = {}
        for canonical_name, scene_list in char_scenes.items():
            for s in scene_list:
                scene_canonical_map.setdefault(s["scene_id"], []).append(canonical_name)

        # 사건 모델 구성 (정규화된 char_actions_map 사용)
        events: list[SceneExtractedEvent] = []
        for e in events_raw:
            eid = e["event_id"]
            dep = deps.get(eid) or {}
            focc_raw = e.get("first_occurrence_condition") or {}
            socc = SceneEventSecondCondition(
                event_stages=[
                    {**s, "min_stage": _clamp_opt(s.get("min_stage"), 0, 6), "max_stage": _clamp_opt(s.get("max_stage"), 0, 6)}
                    for s in (dep.get("event_stages") or [])
                    if isinstance(s, dict)
                ],
                event_results=dep.get("event_results") or [],
            )
            events.append(SceneExtractedEvent(
                event_id=eid,
                name=e["name"],
                summary=e["summary"],
                priority=max(0, min(3, int(e.get("priority") or 1))),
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
                character_actions={
                    name: {k: v for k, v in acts.items() if k in _BEHAVIORAL_KEYS}
                    for name in _collect_characters_for_event(e, scenes)
                    if (acts := char_actions_map.get(name))
                },
                world_state=e.get("world_state") or {},
            ))

        # 씬별 character_static / character_behavioral 취합
        _VALID_VOICE_TONES = {"활발", "냉정", "다정", "병약", "차분", "거침", "고상", "신비"}
        _VALID_AGE_GROUPS = {"아동", "청소년", "청년", "성인", "중년", "고령", "불명"}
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
                        existing[k] = _merge_text(existing.get(k, ""), str(v))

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

        all_names = sorted(
            (n for n in char_scenes if n),
            key=lambda n: len(char_scenes[n]),
            reverse=True,
        )

        # 씬 추출 behavioral과 SECOND_PASS behavioral 병합 (씬 원문값 우선, SECOND_PASS로 빈 필드 보완)
        for name, scene_beh in char_behavioral_scene_map.items():
            pass_beh = char_actions_map.get(name, {})
            merged: dict[str, str] = {}
            for k in set(scene_beh) | set(pass_beh):
                sv, pv = scene_beh.get(k, ""), pass_beh.get(k, "")
                merged[k] = _merge_text(sv, pv) if sv else pv
            char_actions_map[name] = merged

        # SECOND_PASS static → char_static_map 보완 병합 (scene 값 우선, 빈 필드만 보완)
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
                else:
                    existing[k] = _merge_text(existing.get(k, ""), str(v))

        # secret/hidden/forbidden → char_static_map 병합
        for name in all_names:
            acts = char_actions_map.get(name) or {}
            secrets = {k: v for k, v in acts.items() if k in _SECRET_KEYS and v}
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
                    for k, v in (char_actions_map.get(name) or {}).items()
                    if k in _BEHAVIORAL_KEYS
                },
                is_protagonist=(name == protagonist),
            ))

        return events, characters, scene_canonical_map

    # ── 씬 최종 조립 ──────────────────────────────────────────

    def _build_final_scenes(
        self,
        scenes: list[dict],
        scene_event_map: dict[str, str],
        events: list,
        scene_canonical_map: dict[str, list[str]] | None = None,
    ) -> list:
        from app.models.content import SceneInfo

        event_stage_map: dict[str, dict[str, list[str]]] = {}
        event_scene_ids: dict[str, list[str]] = {}
        event_stage_range: dict[str, list[str]] = {}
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
                character_titles=s.get("character_titles") or {},
                event_id=eid,
                event_stage=event_stage,
                event_stage_labels=stage_labels,
                offset=s.get("offset", 0),
                size=s.get("size", 0),
            ))
        return result


def _collect_characters_for_event(event: dict, scenes: list[dict]) -> list[str]:
    """사건에 속한 씬에 등장하는 캐릭터 이름 수집."""
    scene_ids = set(event.get("scene_ids") or [])
    names: set[str] = set()
    for s in scenes:
        if s["scene_id"] in scene_ids:
            names.update(s.get("characters") or [])
    return list(names)
