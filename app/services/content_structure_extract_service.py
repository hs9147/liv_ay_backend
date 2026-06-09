"""
삽작 Context 구조 추출 서비스
- 긴 설정문에서 캐릭터 / 인물관계 / 사건을 ContentCreateRequest 호환 구조로 추출
"""
import asyncio
import json
import logging
import re
from functools import partial
from typing import Any

logger = logging.getLogger(__name__)


def _find_anchor(text: str, anchor: str, start: int) -> int:
    """text[start:] 에서 anchor를 3단계로 검색해 절대 위치 반환.

    1. 정확 일치  → 해당 위치
    2. 슬라이딩 윈도우 유사 (문자 일치율 ≥ 50%)  → 가장 유사한 위치
    3. 미발견  → -1
    """
    if not anchor or not text:
        return -1
    alen = len(anchor)
    sub = text[start:]

    # 1. 정확
    idx = sub.find(anchor)
    if idx != -1:
        return start + idx

    # 2. 유사
    if len(sub) < alen:
        return -1
    best_pos, best_score = -1, 0
    for i in range(len(sub) - alen + 1):
        score = sum(a == b for a, b in zip(sub[i:i + alen], anchor))
        if score > best_score:
            best_score, best_pos = score, i
    if best_score >= alen * 0.5:
        return start + best_pos
    return -1


class ContentStructureExtractionError(RuntimeError):
    """Raised when Vertex AI returns no usable structure."""


SYSTEM_PROMPT = """
당신은 비주얼 노벨 삽작 보조 편집자입니다.
사용자가 작성한 Context를 읽고 게임 제작 폼에 들어갈 구조화 데이터를 추출하세요.

규칙:
- Context에 명시되거나 강하게 암시된 정보만 JSON Structure로 추가하고, 부족한 값은 제외합니다.
- characters는 최대 요청 개수만 반환합니다. 주인공이 있으면 is_protagonist=true로 표시합니다.
- gender는 male, female, unknown 중 하나만 사용합니다.
- job은 캐릭터의 직업 또는 역할을 나타냅니다. Context에서 명시된 경우에만 사용합니다.
- secret은 게임 중 드러날 수 있는 캐릭터의 비밀입니다. hidden과 달리 스토리에서 공개될 수 있습니다.
- voice_tone은 각 캐릭터의 성격/말투를 바탕으로 활발/냉정/다정/병약/차분/거침/고상/신비 중 하나를 선택합니다.
- voice_age_group은 캐릭터 나이를 기반으로 소년/청년/성인/고령 중 하나를 선택합니다.
- character_age_group은 캐릭터의 연령대로 불명/아동/청소년/청년/성인/중년/고령 중 하나를 선택합니다. 연령을 알 수 없으면 불명을 선택합니다.
- talent는 캐릭터의 재능이나 특기입니다. Context에 명시된 경우에만 사용합니다.
- abilities는 캐릭터의 능력이나 스킬입니다. Context에 명시된 경우에만 사용합니다.
- initial_relations는 캐릭터 간 초기 관계입니다.
- 관계의 char_a/char_b는 캐릭터 이름을 사용합니다.
- affection/hostility/trust/fear는 0~100 정수입니다. 중립은 0입니다.
- events는 실제 플레이 중 발생 가능한 사건 단위로 나누고 event_id는 evt_001 형식으로 부여합니다.
- start_anchor: 해당 사건이 Context에서 시작되는 위치의 원문 텍스트 앞 20자를 그대로 복사합니다. 첫 사건은 Context 첫 문자부터입니다.
- priority는 0(긴급),1(메인),2(서브),3(일상) 정수입니다. 최우선 발생 사건은 priority=0, 보조 사건은 priority=2로 표시합니다.
- onstage_characters는 해당 사건에 등장하거나 언급되는 캐릭터 이름 목록입니다.
- allow_repeat은 사건 완료 후 재발생 여부입니다. 반복 가능한 일상 이벤트에 true를 사용합니다.
- triggers.event_results: 다른 사건이 완료(stage 6)되었을 때의 결과 조건입니다.
- triggers.character_states: stat은 joy/anger/sadness/pleasure/stress/madness/lethargy/stamina/fatigue/injury 중 하나입니다.
- triggers.character_relations: 사건 발생조건용 입니다. 단순한 관계가 아니라 "관계로 인해서 발생"이 명확한 경우에만 사용됩니다.
- triggers.character_locations: 사건 발생에 필요한 캐릭터별 위치 키워드입니다.
- triggers.current_time: 사건이 발생하는 시간대 키워드 (예: 밤, 아침, 여름)입니다.
- 첫 번째 도입부 사건(evt_001)은 triggers를 빈 객체로 둡니다. 도입부에는 아무 조건도 넣지 마세요.
- triggers.required_characters/forbidden_characters는 발생조건용입니다. 단순 등장인물, 주연, 대화 참여자를 넣지 말고, "이 인물이 이미 무대/활성 사건에 있어야만 발생" 또는 "이 인물이 있으면 발생 불가"가 명확한 경우에만 넣습니다.
- 발생조건이 없는 사건은 triggers를 빈 객체로 두거나 해당 항목을 빈 배열로 둡니다.
- 반드시 JSON만 반환하세요.
"""

USER_PROMPT_TEMPLATE = """
[작품 정보]
제목: {title}
시노프시스: {synopsis}

[Context]
{context}

[JSON Structure]
{{
  "characters": [
    {{
      "static": {{
        "name": "인물 이름",
        "gender": "male|female|unknown",
        "age": null,
        "age_groups": "아동|청소년|청년|성인|중년|고령"
        "voice_tones": "활발|냉정|다정|병약|차분|거침|고상|신비"
        "race": "human",
        "personality": "성격",
        "job": "직업/역할",
        "secret": "게임 중 드러날 수 있는 비밀",
        "hidden": "비밀 (AI만 인지)",
        "forbidden": "절대금지 행동/발언",
        "appearance": "전체 외형",
        "face": "얼굴",
        "body_type": "체형",
        "skin_tone": "피부톤",
        "atmosphere": "전반적 분위기",
        "speech_style": "말투",
        "talent": "재능/특기"
      }},
      "behavioral": {{
        "background": "배경",
        "values": "가치관",
        "restrictions": "제한/금기",
        "desires": "욕망",
        "abilities": "능력/스킬",
        "trauma": "트라우마"
      }},
      "is_protagonist": false
    }}
  ],
  "events": [
    {{
      "event_id": "evt_001",
      "name": "사건명",
      "description": "사건 설명",
      "triggers": {{
        "event_results": [{{"event_id": "evt_000", "event_name": "선행사건명", "stage": 6, "result": "선행사건 완료 시 발생하는 결과"}}],
        "character_locations": [{{"character_name": "이름", "location_keyword": "도서관"}}],
        "character_relations": [{{"char_a": "이름", "char_b": "이름", "relation": "affection|hostility|trust|fear", "min_value": 0, "max_value": 100}}],
        "current_time": "밤"
      }},
      "priority": 1,
      "onstage_characters": ["사건 시작/현재 장면에 무대 위에 있는 캐릭터"],
      "start_anchor": "사건 시작 원문 앞 10자"
    }}
  ],
  "initial_relations": [{{"char_a": "이름", "char_b": "이름", "affection": 50, "hostility": 50, "trust": 50, "fear": 50 }}],
  "warnings": ["추출 과정에서 사용자 확인이 필요한 내용"]
}}

max_characters={max_characters}
max_events={max_events}
"""


class ContentStructureExtractService:
    async def extract(
        self,
        context: str,
        title: str | None = None,
        synopsis: str | None = None,
        max_characters: int = 3,
        max_events: int = 9,
        is_adult: bool = False,
    ) -> dict:
        truncated = context[:5000]
        prompt = USER_PROMPT_TEMPLATE.format(
            title=title or "",
            synopsis=synopsis or "",
            context=truncated,
            max_characters=max_characters,
            max_events=max_events,
        )

        raw = await self._call_ai_simple(prompt)
        data = self._parse_json(raw)
        result = self._normalize(data, max_characters=max_characters, max_events=max_events, context_text=truncated)

        if is_adult:
            result["is_appropriate"] = True
        else:
            result["is_appropriate"] = await self._check_suitability(truncated)

        return result

    async def _check_suitability(self, context: str) -> bool:
        """컨텍스트에 성인 전용 내용이 포함되는지 검사. True=적합, False=부적합."""
        system_prompt = "콘텐츠 적합성 판별기."
        user_prompt = (
            f"다음 텍스트에 성인 전용 내용(성적 묘사, 과도한 폭력, 성인물 주제)이 있으면 true, 없으면 false.\n"
            f'JSON만 답변: {{"is_adult_content": true/false}}\n\n텍스트:\n{context[:3000]}'
        )
        try:
            import json as _json
            raw = await self._call_ai_simple(user_prompt)
            data = self._parse_json(raw)
            return not bool(data.get("is_adult_content", False))
        except Exception:
            return True

    async def _call_ai_simple(self, prompt: str) -> str:
        try:
            import vertexai
            from vertexai.generative_models import GenerativeModel
            from app.core.config import get_settings

            settings = get_settings()
            vertexai.init(
                project=settings.gcp_project_id,
                location=settings.vertex_ai_location,
            )
            model = GenerativeModel(
                model_name=settings.vertex_ai_model,
                system_instruction=SYSTEM_PROMPT,
            )

            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                partial(
                    model.generate_content,
                    prompt,
                    generation_config={
                        "temperature": 0.0,
                        "max_output_tokens": 8192,
                        "response_mime_type": "application/json",
                    },
                ),
            )

            if response.candidates:
                finish_reason = getattr(response.candidates[0], "finish_reason", None)
                try:
                    from vertexai.generative_models import FinishReason
                    if finish_reason == FinishReason.MAX_TOKENS:
                        logger.warning(
                            f"AI output truncated (max_tokens=8192, "
                            f"response_len={len(response.text)}): {response.text[:80]}..."
                        )
                except (ImportError, AttributeError):
                    pass

            return response.text
        except ImportError:
            logger.warning("vertexai not available")
            return "{}"
        except Exception as e:
            logger.error(f"Vertex AI structure extraction call failed: {e}")
            raise

    def _parse_json(self, raw: str) -> dict:
        raw = raw.strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            raise ContentStructureExtractionError(f"No JSON found in response: {raw[:200]}")
        try:
            data = json.loads(match.group())
        except json.JSONDecodeError as e:
            raise ContentStructureExtractionError("AI 구조 추출 응답 JSON 파싱에 실패했습니다.") from e
        if not isinstance(data, dict):
            raise ContentStructureExtractionError("AI 구조 추출 응답이 객체 형식이 아닙니다.")
        return data

    def _normalize(self, data: dict, max_characters: int, max_events: int, context_text: str = "") -> dict:
        from app.models.content import (
            SceneInfo, SceneExtractedEvent, SceneExtractedCharacter,
            SceneEventFirstCondition, SceneEventSecondCondition,
        )

        # ── 캐릭터 ────────────────────────────────────────────────
        characters: list[SceneExtractedCharacter] = []
        seen_names: set[str] = set()
        raw_characters = self._as_list(data.get("characters"))
        _VALID_VOICE_TONES = {"활발", "냉정", "다정", "병약", "차분", "거침", "고상", "신비"}

        for item in raw_characters[:max_characters]:
            item = self._as_dict(item)
            static = self._as_dict(item.get("static"))
            behavioral = self._as_dict(item.get("behavioral"))
            name = str(static.get("name") or "").strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)

            characters.append(SceneExtractedCharacter(
                name=name,
                titles=[],
                is_protagonist=bool(item.get("is_protagonist")),
                static={
                    "gender": self._gender(static.get("gender")),
                    "age_group": str(static.get("age_group", "불명"))[:20],
                    "voice_tone": str(static.get("voice_tone") or "") if str(static.get("voice_tone") or "") in _VALID_VOICE_TONES else None,
                    "personality": str(static.get("personality") or "")[:500],
                    "job": str(static.get("job") or "")[:200],
                    "appearance": str(static.get("appearance") or "")[:500],
                    "face": str(static.get("face") or "")[:300],
                    "body_type": str(static.get("body_type") or "")[:120],
                    "skin_tone": str(static.get("skin_tone") or "")[:120],
                    "atmosphere": str(static.get("atmosphere") or "")[:300],
                    "speech_style": str(static.get("speech_style") or "")[:200],
                    "talent": str(static.get("talent") or "")[:300],
                    "secret": str(static.get("secret") or "")[:500],
                    "hidden": str(static.get("hidden") or "")[:500],
                    "forbidden": str(static.get("forbidden") or "")[:500],
                },
                behavioral={
                    "background": str(behavioral.get("background") or "")[:500],
                    "values": str(behavioral.get("values") or "")[:300],
                    "restrictions": str(behavioral.get("restrictions") or behavioral.get("forbidden") or "")[:300],
                    "desires": str(behavioral.get("desires") or "")[:300],
                    "abilities": str(behavioral.get("abilities") or "")[:300],
                    "trauma": str(behavioral.get("trauma") or "")[:300],
                },
            ))

        if characters and not any(c.is_protagonist for c in characters):
            characters[0].is_protagonist = True

        # ── 사건 ──────────────────────────────────────────────────
        events: list[SceneExtractedEvent] = []
        anchors: list[str] = []
        raw_events = self._as_list(data.get("events"))
        for i, item in enumerate(raw_events[:max_events], start=1):
            event = self._as_dict(item)
            name = str(event.get("name") or "").strip()
            description = str(event.get("description") or "").strip()
            if not name:
                continue
            event_id = str(event.get("event_id") or f"evt_{i:03d}").strip()
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", event_id):
                event_id = f"evt_{i:03d}"

            t = self._as_dict(event.get("triggers"))
            events.append(SceneExtractedEvent(
                event_id=event_id,
                name=name[:20],
                summary=description[:150],
                priority=self._clamp_int(event.get("priority"), 0, 3, 1),
                scene_ids=[f"scene_{i:03d}"],
                scene_stages={},
                stage_range=[],
                onstage_characters=event.get("onstage_characters"),
                first_occurrence_condition=SceneEventFirstCondition(
                    time=str(t.get("current_time") or "")[:40],
                    character_changes={},
                ),
                second_occurrence_condition=SceneEventSecondCondition(
                    event_stages=[
                        {
                            "event_id": None,
                            "event_name": None,
                            "min_stage": None,
                            "max_stage": None,
                        }
                    ],
                    event_results=[
                        {
                            "event_id": str(r.get("event_id") or ""),
                            "event_name": str(r.get("event_name") or "")[:60],
                            "stage": 6,
                            "result": "",
                        }
                        for r in self._as_list(t.get("event_results"))
                        if str(r.get("event_id") or "").strip()
                    ],
                ),
                required_characters=t.get("required_characters") or [],
                forbidden_characters=t.get("forbidden_characters") or [],
                character_locations=[
                    {"character_name": str(loc.get("character_name") or "")[:40], "location_keyword": str(loc.get("location_keyword") or "")[:60]}
                    for loc in self._as_list(t.get("character_locations"))
                    if str(loc.get("character_name") or "").strip()
                ],
                character_states=[
                    {"character_name": str(s.get("character_name") or "")[:40], "stat": str(s.get("stat") or ""), "min_value": self._clamp_int(s.get("min_value"), 0, 100, 0), "max_value": self._clamp_int(s.get("max_value"), 0, 100, 100)}
                    for s in self._as_list(t.get("character_states"))
                    if str(s.get("character_name") or "").strip()
                ],
                character_relations=[
                    {"char_a": str(r.get("char_a") or "")[:40], "char_b": str(r.get("char_b") or "")[:40], "relation": str(r.get("relation") or ""), "min_value": self._clamp_int(r.get("min_value"), 0, 100, 0), "max_value": self._clamp_int(r.get("max_value"), 0, 100, 100)}
                    for r in self._as_list(t.get("character_relations"))
                    if str(r.get("char_a") or "").strip()
                ],
                world_state={"era": "", "period": "", "date": "", "time_of_day": "", "region": "", "place": ""},
            ))
            anchors.append(str(event.get("start_anchor") or "")[:20])

        # ── 경고 ──────────────────────────────────────────────────
        raw_warnings = self._as_list(data.get("warnings"))
        warnings = [str(w)[:200] for w in raw_warnings if isinstance(w, (str, int, float)) and str(w).strip()][:5]
        if not characters:
            warnings.append("캐릭터를 추출하지 못했습니다. Context에 인물 이름과 역할을 조금 더 명확히 적어 주세요.")
        if not events:
            warnings.append("사건을 추출하지 못했습니다. 발생 가능한 사건이나 갈등을 조금 더 명확히 적어 주세요.")

        # ── 씬 (이벤트 당 1개, anchor 기반 offset) ───────────────
        char_names = [c.name for c in characters]
        n = len(events)
        scenes: list[SceneInfo] = []
        if n > 0 and context_text:
            ctx_len = len(context_text)
            slice_size = max(ctx_len // n, 1)

            offsets: list[int] = []
            prev = 0
            for i, anchor in enumerate(anchors):
                pos = _find_anchor(context_text, anchor, prev)
                off = pos if pos != -1 else max(i * slice_size, prev)
                offsets.append(off)
                prev = off + 1

            for i, ev in enumerate(events):
                off = offsets[i]
                sz = (offsets[i + 1] - off) if i < n - 1 else (ctx_len - off)
                sz = max(sz, 1)
                scenes.append(SceneInfo(
                    scene_id=f"scene_{i + 1:03d}",
                    text=context_text[off:off + sz],
                    summary=context_text[off:off + 100],
                    characters=char_names,
                    canonical_characters=char_names,
                    event_id=ev.event_id,
                    event_stage=1.0,
                    event_stage_labels=[],
                    offset=off,
                    size=sz,
                ))

        raw_relations = self._as_list(data.get("initial_relations"))

        relations = [
            {
                "char_a": str(r.get("char_a") or "")[:40],
                "char_b": str(r.get("char_b") or "")[:40],
                "affection": self._clamp_int(r.get("affection"), 0, 100, 0),
                "hostility": self._clamp_int(r.get("hostility"), 0, 100, 0),
                "trust": self._clamp_int(r.get("trust"), 0, 100, 0),
                "fear": self._clamp_int(r.get("fear"), 0, 100, 0)
            }
            for r in raw_relations
            if (
                str(r.get("char_a") or "").strip()
                and str(r.get("char_b") or "").strip()
            )
        ]

        return {
            "scenes": [s.model_dump() for s in scenes],
            "events": [e.model_dump() for e in events],
            "characters": [c.model_dump() for c in characters],
            "initial_relations": relations,
            "scene_count": len(scenes),
            "event_count": n,
            "warnings": warnings,
        }

    def _as_dict(self, value: Any) -> dict:
        return value if isinstance(value, dict) else {}

    def _as_list(self, value: Any) -> list:
        return value if isinstance(value, list) else []

    def _gender(self, value: Any) -> str:
        gender = str(value or "unknown").lower()
        return gender if gender in {"male", "female", "unknown"} else "unknown"

    def _optional_int(self, value: Any) -> int | None:
        try:
            if value is None or value == "":
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    def _clamp_int(self, value: Any, lo: int, hi: int, default: int) -> int:
        try:
            return max(lo, min(hi, int(value)))
        except (TypeError, ValueError):
            return default
