"""
창작 Context 구조 추출 서비스
- 긴 설정문에서 캐릭터 / 인물관계 / 사건을 ContentCreateRequest 호환 구조로 추출
"""
import asyncio
import json
import logging
import re
from functools import partial
from typing import Any

logger = logging.getLogger(__name__)


class ContentStructureExtractionError(RuntimeError):
    """Raised when Vertex AI returns no usable structure."""


SYSTEM_PROMPT = """
당신은 비주얼 노벨 창작 보조 편집자입니다.
사용자가 작성한 Context를 읽고 게임 제작 폼에 들어갈 구조화 데이터를 추출하세요.

규칙:
- Context에 명시되거나 강하게 암시된 정보만 사용하고, 부족한 값은 빈 문자열이나 안전한 기본값으로 둡니다.
- characters는 최대 요청 개수만 반환합니다. 주인공이 있으면 is_protagonist=true로 표시합니다.
- gender는 male, female, unknown 중 하나만 사용합니다.
- 관계의 char_a/char_b는 캐릭터 이름을 사용합니다.
- affection/hostility/trust/fear는 0~100 정수입니다. 중립은 affection=50, 나머지=0입니다.
- events는 실제 플레이 중 발생 가능한 사건 단위로 나누고 event_id는 evt_001 형식으로 부여합니다.
- priority는 0(선택)~3(핵심) 정수입니다. 핵심 사건은 priority=3, 중요 사건은 priority=2로 표시합니다.
- required_characters는 해당 사건에 반드시 등장해야 하는 캐릭터 이름 목록입니다.
- required_chars_condition은 "and"(필수인물 전원 등장 시 발생) 또는 "or"(1명 이상 등장 시 발생)입니다.
- allow_repeat은 사건 완료 후 재발생 여부입니다. 반복 가능한 일상 이벤트에 true를 사용합니다.
- triggers.event_stages: 다른 사건이 특정 단계(stage 0-6)에 있어야 발생하는 조건입니다.
- triggers.event_results: 다른 사건이 완료(stage 6)되었을 때의 결과 조건입니다. trigger_hint 역할을 대체합니다.
- triggers.character_states: stat은 joy/anger/sadness/pleasure/stress/madness/lethargy/stamina/fatigue/injury 중 하나입니다.
- triggers.character_relations: relation은 "호의" 또는 "악의"입니다.
- triggers.character_locations: 사건 발생에 필요한 캐릭터별 위치 키워드입니다.
- triggers.current_time: 사건이 발생하는 시간대 키워드 (예: 밤, 아침, 여름)입니다.
- triggers.required_characters/forbidden_characters: 발생조건용 캐릭터 목록 (씬 등장용 required_characters와 별개)입니다.
- 발생조건이 없는 사건은 triggers를 빈 객체로 두거나 해당 항목을 빈 배열로 둡니다.
- job은 캐릭터의 직업 또는 역할을 나타냅니다. Context에서 명시된 경우에만 채웁니다.
- secret은 게임 중 드러날 수 있는 캐릭터의 비밀입니다. hidden과 달리 스토리에서 공개될 수 있습니다.
- voice_tone은 각 캐릭터의 성격/말투를 바탕으로 활발/냉정/다정/병약/차분/거침/고상/신비 중 하나를 선택합니다.
- voice_age_group은 캐릭터 나이를 기반으로 소년/청년/성인/고령 중 하나를 선택합니다.
- mood_keywords는 작품 장르·분위기를 나타내는 한국어 키워드 3개 이내입니다 (예: 로맨스, 학교, 판타지, 어둠, 스릴러).
- 반드시 JSON만 반환하세요.
"""


USER_PROMPT_TEMPLATE = """
[작품 정보]
제목: {title}
시놉시스: {synopsis}

[Context]
{context}

[출력 JSON]
{{
  "characters": [
    {{
      "static": {{
        "name": "인물 이름",
        "gender": "male|female|unknown",
        "age": null,
        "height": null,
        "weight": null,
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
        "base_image_url": null
      }},
      "behavioral": {{
        "background": "배경",
        "goals": "목표/목적",
        "plans": "계획",
        "tasks": "할일",
        "values": "가치관",
        "restrictions": "제한/금기",
        "desires": "욕망",
        "trauma": "트라우마"
      }},
      "dynamic": {{
        "region": "",
        "place": "",
        "outfit": "의상",
        "hair": "헤어",
        "joy": 50, "anger": 0, "sadness": 0, "pleasure": 50,
        "stress": 0, "madness": 0, "lethargy": 0,
        "stamina": 100, "fatigue": 0, "injury": 0
      }},
      "relationships": {{}},
      "is_protagonist": false
    }}
  ],
  "character_relationships": [
    {{"char_a": "인물A", "char_b": "인물B", "affection": 50, "hostility": 0, "trust": 0, "fear": 0}}
  ],
  "events": [
    {{
      "event_id": "evt_001",
      "name": "사건명",
      "description": "사건 설명",
      "triggers": {{
        "event_stages": [{{"event_id": "evt_000", "event_name": "선행사건명", "stage": 3}}],
        "event_results": [{{"event_id": "evt_000", "event_name": "선행사건명", "stage": 6, "result": "결과 단문"}}],
        "character_states": [{{"character_name": "이름", "stat": "joy", "min_value": 70, "max_value": 100}}],
        "character_relations": [{{"char_a": "A", "char_b": "B", "relation": "호의", "min_value": 80}}],
        "character_locations": [{{"character_name": "이름", "location_keyword": "도서관"}}],
        "current_time": "밤",
        "required_characters": ["발생조건: 이 캐릭터가 언락된 경우에만"],
        "forbidden_characters": ["발생조건: 이 캐릭터가 없어야 함"]
      }},
      "priority": 1,
      "required_characters": ["씬에 반드시 등장해야 하는 캐릭터"],
      "required_chars_condition": "and",
      "allow_repeat": false
    }}
  ],
  "character_voice_tones": {{
    "캐릭터이름": "활발|냉정|다정|병약|차분|거침|고상|신비"
  }},
  "character_voice_age_groups": {{
    "캐릭터이름": "소년|청년|성인|고령"
  }},
  "mood_keywords": ["로맨스", "학교"],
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
        shop_items: list[dict] | None = None,
    ) -> dict:
        prompt = USER_PROMPT_TEMPLATE.format(
            title=title or "",
            synopsis=synopsis or "",
            context=context[:100000],
            max_characters=max_characters,
            max_events=max_events,
        )

        raw = await self._call_vertex_ai(prompt)
        data = self._parse_json(raw)

        result = self._normalize(data, max_characters=max_characters, max_events=max_events)
        result["audio_recommendations"] = self._build_audio_recommendations(
            data, result["characters"], shop_items or []
        )
        return result

    async def _call_vertex_ai(self, prompt: str) -> str:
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
                        "temperature": 0.35,
                        "max_output_tokens": 4096,
                        "response_mime_type": "application/json",
                    },
                ),
            )
            return response.text
        except ImportError:
            logger.warning("vertexai not installed, using mock structure extraction")
            return json.dumps(self._mock_extract(prompt), ensure_ascii=False)
        except Exception as e:
            logger.error(f"Vertex AI structure extraction call failed: {e}")
            raise ContentStructureExtractionError("AI 구조 추출 호출에 실패했습니다.") from e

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

    def _normalize(self, data: dict, max_characters: int, max_events: int) -> dict:
        characters = []
        seen_names: set[str] = set()
        raw_characters = self._as_list(data.get("characters"))
        valid_ages = {"소년", "청년", "성인", "고령"}
        raw_ages = self._as_dict(data.get("character_voice_age_groups"))
        for item in raw_characters[:max_characters]:
            item = self._as_dict(item)
            static = self._as_dict(item.get("static") or item.get("external"))
            behavioral = self._as_dict(item.get("behavioral") or item.get("internal"))
            dynamic = self._as_dict(item.get("dynamic") or item.get("internal"))
            name = str(static.get("name") or "").strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)

            age = self._optional_int(static.get("age"))
            age_group = str(raw_ages.get(name, "성인"))
            if age_group not in valid_ages:
                age_group = "성인"
            characters.append({
                "static": {
                    "name": name[:40],
                    "gender": self._gender(static.get("gender")),
                    "age": age if age and age > 0 else None,
                    "height": self._optional_int(static.get("height")),
                    "weight": self._optional_int(static.get("weight")),
                    "race": str(static.get("race") or "human")[:40],
                    "personality": str(static.get("personality") or "")[:500],
                    "job": str(static.get("job") or "")[:200],
                    "secret": str(static.get("secret") or "")[:500],
                    "hidden": str(static.get("hidden") or "")[:500],
                    "forbidden": str(static.get("forbidden") or "")[:500],
                    "appearance": str(static.get("appearance") or "")[:500],
                    "face": str(static.get("face") or "")[:300],
                    "body_type": str(static.get("body_type") or "")[:120],
                    "skin_tone": str(static.get("skin_tone") or "")[:120],
                    "atmosphere": str(static.get("atmosphere") or "")[:300],
                    "speech_style": str(static.get("speech_style") or "")[:200],
                    "age_group": age_group,
                    "base_image_url": None,
                },
                "behavioral": {
                    "background": str(behavioral.get("background") or "")[:500],
                    "goals": str(behavioral.get("goals") or behavioral.get("purpose") or "")[:300],
                    "plans": str(behavioral.get("plans") or "")[:300],
                    "tasks": str(behavioral.get("tasks") or "")[:300],
                    "values": str(behavioral.get("values") or "")[:300],
                    "restrictions": str(behavioral.get("restrictions") or behavioral.get("forbidden") or "")[:300],
                    "desires": str(behavioral.get("desires") or "")[:300],
                    "trauma": str(behavioral.get("trauma") or "")[:300],
                },
                "dynamic": {
                    "region": str(dynamic.get("region") or "")[:120],
                    "place": str(dynamic.get("place") or "")[:120],
                    "outfit": str(dynamic.get("outfit") or "")[:200],
                    "hair": str(dynamic.get("hair") or "")[:120],
                    "joy": self._clamp_int(dynamic.get("joy"), 0, 100, 50),
                    "anger": self._clamp_int(dynamic.get("anger"), 0, 100, 0),
                    "sadness": self._clamp_int(dynamic.get("sadness"), 0, 100, 0),
                    "pleasure": self._clamp_int(dynamic.get("pleasure"), 0, 100, 50),
                    "stress": self._clamp_int(dynamic.get("stress"), 0, 100, 0),
                    "madness": self._clamp_int(dynamic.get("madness"), 0, 100, 0),
                    "lethargy": self._clamp_int(dynamic.get("lethargy"), 0, 100, 0),
                    "stamina": self._clamp_int(dynamic.get("stamina"), 0, 100, 100),
                    "fatigue": self._clamp_int(dynamic.get("fatigue"), 0, 100, 0),
                    "injury": self._clamp_int(dynamic.get("injury"), 0, 100, 0),
                },
                "relationships": self._as_dict(item.get("relationships")),
                "is_protagonist": bool(item.get("is_protagonist")),
            })

        valid_names = {c["static"]["name"] for c in characters}
        relationships = []
        seen_pairs: set[tuple[str, str]] = set()
        raw_relationships = self._as_list(data.get("character_relationships"))
        for item in raw_relationships:
            rel = self._as_dict(item)
            char_a = str(rel.get("char_a") or "").strip()
            char_b = str(rel.get("char_b") or "").strip()
            if char_a not in valid_names or char_b not in valid_names or char_a == char_b:
                continue
            pair = tuple(sorted([char_a, char_b]))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            relationships.append({
                "char_a": char_a,
                "char_b": char_b,
                "affection": self._clamp_int(rel.get("affection", rel.get("favor")), 0, 100, 50),
                "hostility": self._clamp_int(rel.get("hostility"), 0, 100, 0),
                "trust": self._clamp_int(rel.get("trust", rel.get("credity")), 0, 100, 0),
                "fear": self._clamp_int(rel.get("fear"), 0, 100, 0),
            })

        events = []
        raw_events = self._as_list(data.get("events"))
        for i, item in enumerate(raw_events[:max_events], start=1):
            event = self._as_dict(item)
            name = str(event.get("name") or "").strip()
            description = str(event.get("description") or "").strip()
            if not name or not description:
                continue
            event_id = str(event.get("event_id") or f"evt_{i:03d}").strip()
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", event_id):
                event_id = f"evt_{i:03d}"
            # backward compat: is_key_event → priority 2
            raw_priority = event.get("priority")
            if raw_priority is None and event.get("is_key_event"):
                raw_priority = 2
            raw_condition = event.get("required_chars_condition", "and")
            triggers = self._normalize_triggers(event.get("triggers"), event.get("trigger_hint"))
            events.append({
                "event_id": event_id,
                "name": name[:80],
                "description": description[:700],
                "triggers": triggers,
                "priority": self._clamp_int(raw_priority, 0, 3, 1),
                "required_characters": [
                    str(c)[:40] for c in self._as_list(event.get("required_characters"))
                ][:10],
                "required_chars_condition": "and" if raw_condition != "or" else "or",
                "allow_repeat": bool(event.get("allow_repeat", False)),
            })

        raw_warnings = self._as_list(data.get("warnings"))
        warnings = [
            str(w)[:200] for w in raw_warnings
            if isinstance(w, (str, int, float)) and str(w).strip()
        ][:5]

        if not characters:
            warnings.append("캐릭터를 추출하지 못했습니다. Context에 인물 이름과 역할을 조금 더 명확히 적어 주세요.")
        if not events:
            warnings.append("사건을 추출하지 못했습니다. 발생 가능한 사건이나 갈등을 조금 더 명확히 적어 주세요.")

        return {
            "characters": characters,
            "character_relationships": relationships,
            "events": events,
            "warnings": warnings,
        }

    def _build_audio_recommendations(
        self, raw_data: dict, characters: list[dict], shop_items: list[dict]
    ) -> dict:
        """AI 추출 결과와 상점 아이템으로 오디오/UI 추천 생성."""
        mood_keywords: list[str] = [
            str(k)[:30] for k in self._as_list(raw_data.get("mood_keywords"))
        ][:3]
        valid_tones = {"활발", "냉정", "다정", "병약", "차분", "거침", "고상", "신비"}
        raw_tones = self._as_dict(raw_data.get("character_voice_tones"))
        char_voice_tones: dict[str, dict[str, str]] = {}
        for char in characters:
            name = char.get("static", {}).get("name", "")
            tone = str(raw_tones.get(name, "활발"))
            char_voice_tones[name] = {
                "tone": tone if tone in valid_tones else "활발",
            }

        def _match(category: str) -> str | None:
            """mood_keywords를 이용해 상점 아이템 이름/설명에서 최적 매칭."""
            candidates = [i for i in shop_items if i.get("category") == category]
            if not candidates:
                return None
            if not mood_keywords:
                return candidates[0].get("item_id")
            for item in candidates:
                haystack = (
                    (item.get("name") or "") + " " + (item.get("description") or "")
                ).lower()
                if any(kw.lower() in haystack for kw in mood_keywords):
                    return item.get("item_id")
            return candidates[0].get("item_id")

        return {
            "theme_bgm_item_id": _match("bgm_set"),
            "sfx_set_item_id": _match("sfx_set"),
            "ui_set_item_id": _match("ui_set"),
            "character_voices": char_voice_tones,  # {name: {tone}}
            "mood_keywords": mood_keywords,
        }

    def _normalize_triggers(self, raw_triggers: Any, legacy_hint: Any = None) -> dict:
        """triggers 딕셔너리를 EventTriggers 스키마로 정규화.
        legacy_hint(trigger_hint)가 있으면 event_results[0]으로 변환."""
        t = self._as_dict(raw_triggers)
        _valid_stats = {
            "joy", "anger", "sadness", "pleasure",
            "stress", "madness", "lethargy", "stamina", "fatigue", "injury",
        }
        _valid_relations = {"호의", "악의"}

        event_stages = []
        for s in self._as_list(t.get("event_stages")):
            s = self._as_dict(s)
            eid = str(s.get("event_id") or "").strip()
            if not eid:
                continue
            event_stages.append({
                "event_id": eid,
                "event_name": str(s.get("event_name") or "")[:60],
                "stage": self._clamp_int(s.get("stage"), 0, 6, 0),
            })

        event_results = []
        for r in self._as_list(t.get("event_results")):
            r = self._as_dict(r)
            eid = str(r.get("event_id") or "").strip()
            if not eid:
                continue
            event_results.append({
                "event_id": eid,
                "event_name": str(r.get("event_name") or "")[:60],
                "stage": self._clamp_int(r.get("stage"), 0, 6, 6),
                "result": str(r.get("result") or "")[:200],
            })
        # 구버전 trigger_hint → event_results로 마이그레이션
        if not event_results and legacy_hint:
            hint = str(legacy_hint).strip()
            if hint:
                event_results.append({
                    "event_id": "",
                    "event_name": "",
                    "stage": 0,
                    "result": hint[:200],
                })

        character_states = []
        for s in self._as_list(t.get("character_states")):
            s = self._as_dict(s)
            name = str(s.get("character_name") or "").strip()
            stat = str(s.get("stat") or "").lower().strip()
            if not name or stat not in _valid_stats:
                continue
            character_states.append({
                "character_name": name[:40],
                "stat": stat,
                "min_value": self._optional_int(s.get("min_value")),
                "max_value": self._optional_int(s.get("max_value")),
            })

        character_relations = []
        for r in self._as_list(t.get("character_relations")):
            r = self._as_dict(r)
            char_a = str(r.get("char_a") or "").strip()
            char_b = str(r.get("char_b") or "").strip()
            relation = str(r.get("relation") or "").strip()
            if not char_a or not char_b or relation not in _valid_relations:
                continue
            character_relations.append({
                "char_a": char_a[:40],
                "char_b": char_b[:40],
                "relation": relation,
                "min_value": self._optional_int(r.get("min_value")),
                "max_value": self._optional_int(r.get("max_value")),
            })

        character_locations = []
        for loc in self._as_list(t.get("character_locations")):
            loc = self._as_dict(loc)
            name = str(loc.get("character_name") or "").strip()
            kw = str(loc.get("location_keyword") or "").strip()
            if not name or not kw:
                continue
            character_locations.append({
                "character_name": name[:40],
                "location_keyword": kw[:60],
            })

        current_time = str(t.get("current_time") or "").strip()[:40]
        required_characters = [
            str(c)[:40] for c in self._as_list(t.get("required_characters"))
        ][:10]
        forbidden_characters = [
            str(c)[:40] for c in self._as_list(t.get("forbidden_characters"))
        ][:10]

        return {
            "event_stages": event_stages,
            "event_results": event_results,
            "character_states": character_states,
            "character_relations": character_relations,
            "character_locations": character_locations,
            "current_time": current_time,
            "required_characters": required_characters,
            "forbidden_characters": forbidden_characters,
        }

    def _mock_extract(self, context: str) -> dict:
        sample = context.strip().splitlines()[0][:80] if context.strip() else "Context 기반 사건"
        return {
            "characters": [
                {
                    "static": {
                        "name": "주인공", "gender": "unknown", "age": None,
                        "height": None, "weight": None, "race": "human",
                        "personality": "", "job": "", "secret": "",
                        "hidden": "", "forbidden": "",
                        "appearance": "", "face": "", "body_type": "",
                        "skin_tone": "", "atmosphere": "", "speech_style": "",
                        "base_image_url": None,
                    },
                    "behavioral": {
                        "background": "", "goals": "", "plans": "", "tasks": "",
                        "values": "", "restrictions": "", "desires": "", "trauma": "",
                    },
                    "dynamic": {
                        "region": "", "place": "", "outfit": "", "hair": "",
                        "joy": 50, "anger": 0, "sadness": 0, "pleasure": 50,
                        "stress": 0, "madness": 0, "lethargy": 0,
                        "stamina": 100, "fatigue": 0, "injury": 0,
                    },
                    "relationships": {},
                    "is_protagonist": True,
                }
            ],
            "character_relationships": [],
            "events": [
                {
                    "event_id": "evt_001",
                    "name": "도입 사건",
                    "description": sample,
                    "triggers": {
                        "event_stages": [], "event_results": [],
                        "character_states": [], "character_relations": [],
                        "character_locations": [], "current_time": "",
                        "required_characters": [], "forbidden_characters": [],
                    },
                    "priority": 3,
                    "required_characters": [],
                    "required_chars_condition": "and",
                    "allow_repeat": False,
                }
            ],
            "warnings": ["개발 Mock 응답입니다. Vertex AI 설정 후 실제 추출 결과가 반환됩니다."],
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
