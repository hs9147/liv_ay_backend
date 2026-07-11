"""
삽작 Context 구조 추출 서비스
- 긴 설정문에서 캐릭터 / 인물관계 / 사건을 ContentCreateRequest 호환 구조로 추출
"""
import json
import logging
import re
from typing import Any

from google.genai import types
from app.core.config import get_settings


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


_LANG_NAMES = {"ko": "한국어", "en": "English", "ja": "日本語", "zh": "中文"}


def _lang_directive(source_language: str) -> str:
    """AI 응답의 자연어 텍스트 필드가 UI 언어(source_language)를 따르도록 하는 지시문.
    프롬프트 본문이 영어이므로 ko를 포함한 모든 언어에 대해 항상 명시한다."""
    name = _LANG_NAMES.get(source_language, "한국어")
    return (
        f"\n\n[Output language] Write every natural-language text field in {name}, "
        "except fields with fixed token values."
    )


SYSTEM_PROMPT = """
You are an assistant editor for visual-novel creation.
Read the Context the user wrote and extract structured data for the game creation form.

Rules:
- Add to the JSON Structure only information stated or strongly implied in the Context; leave out anything insufficient.
- Return at most the requested number of characters. If there is a protagonist, mark is_protagonist=true.
- gender must be one of male, female, unknown.
- job is the character's occupation or role. Use it only when stated in the Context.
- secret is a character secret that may be revealed during play. Unlike hidden, it can become public in the story.
- voice_tone: based on each character's personality/speech style, choose one of 활발/냉정/다정/병약/차분/거침/고상/신비 (lively/cold/affectionate/frail/calm/rough/refined/mysterious — always output the exact Korean token).
- voice_age_group: based on the character's age, choose one of 소년/청년/성인/고령 (boy/young adult/adult/elderly — always output the exact Korean token).
- character_age_group: the character's age bracket, one of 불명/아동/청소년/청년/성인/중년/고령 (unknown/child/teen/young adult/adult/middle-aged/elderly — always output the exact Korean token). Use 불명 when the age is unknown.
- talent is the character's talent or specialty. Use it only when stated in the Context.
- abilities are the character's abilities or skills. Use them only when stated in the Context.
- initial_relations are the initial relationships between characters.
- char_a/char_b in relations use character names.
- affection/hostility/trust/fear are integers between 0 and 100. Neutral is 0.
- Split events into units that can actually occur during play, and assign event_id in the form evt_001.
- start_anchor: copy verbatim the first 20 characters of the original text where the event begins in the Context. The first event starts at the first character of the Context.
- priority is an integer: 0(urgent), 1(main), 2(sub), 3(daily). Mark must-fire-first events priority=0 and supporting events priority=2.
- allow_repeat indicates whether the event can reoccur after completion. Use true for repeatable daily events.
- triggers.event_results: outcome conditions triggered when another event completes (stage 6).
- triggers.character_states: stat is one of joy/anger/sadness/pleasure/stamina/reason/will/injury/stress/fatigue.
  (emotions: joy/anger/sadness/pleasure · energy: stamina/reason/will [0:depleted - 100:full] · impairments: injury/stress/fatigue [0:none - 100:severe])
- triggers.character_relations: occurrence conditions only. Use only when "occurs because of the relationship" is explicit, not for mere relationships.
- triggers.character_locations: per-character location keywords required for the event to occur.
- triggers.current_time: time keyword for when the event occurs (e.g., night, morning, summer).
- Leave triggers as an empty object for the first introductory event (evt_001). Put no conditions on the introduction.
- triggers.required_characters/forbidden_characters are occurrence conditions. Do not list mere cast members, leads, or conversation participants — use them only when "occurs only if this character is already on stage / in an active event" or "cannot occur if this character is present" is explicit.
- For events with no occurrence conditions, leave triggers as an empty object or the relevant items as empty arrays.

Additional task — metadata translation:
- If the input contains a "Translation source" section, translate the title, synopsis, genre, and era into the other three languages of ko/en/ja/zh (excluding source_language) and include them in title_i18n, synopsis_i18n, genre_i18n, and era_i18n.
- For each character, translate their name into ko/en/ja/zh and include it as "name_i18n": {"ko": string, "en": string, "ja": string, "zh": string} inside the character's static object.
- Also include the original source_language text unchanged.
- Translate naturally, matching the tone of a game/novel.

- Return JSON only.
"""

USER_PROMPT_TEMPLATE = """
[Work info]
Title: {title}
Synopsis: {synopsis}

[Translation source (source_language={source_language})]
title: {title}
synopsis: {synopsis}
genre: {genre}
era: {era}

[Context]
{context}

[JSON Structure]
{{
  "characters": [
    {{
      "static": {{
        "name": "character name",
        "name_i18n": {{"ko": "string", "en": "string", "ja": "string", "zh": "string"}},
        "intro": "one-sentence character introduction within 100 characters (hint at abilities/secrets rather than stating them; never spoil the plot or twists)",
        "gender": "male|female|unknown",
        "age": null,
        "age_groups": "아동|청소년|청년|성인|중년|고령"
        "voice_tones": "활발|냉정|다정|병약|차분|거침|고상|신비"
        "race": "species (e.g., human, elf, demon, dwarf, vampire, beastfolk)",
        "personality": "personality",
        "job": "occupation/role",
        "secret": "secret that may be revealed during play",
        "hidden": "secret known only to the AI",
        "forbidden": "absolutely prohibited actions/statements",
        "appearance": "overall appearance",
        "face": "face",
        "body_type": "body type",
        "skin_tone": "skin tone",
        "atmosphere": "overall vibe",
        "speech_style": "speech style",
        "talent": "talent/specialty"
      }},
      "behavioral": {{
        "background": "personal history from before the story begins",
        "values": "values",
        "restrictions": "restrictions/taboos",
        "desires": "desires",
        "abilities": "abilities/skills",
        "trauma": "trauma"
      }},
      "is_protagonist": false
    }}
  ],
  "events": [
    {{
      "event_id": "evt_001",
      "name": "event name",
      "description": "event description",
      "triggers": {{
        "event_results": [{{"event_id": "evt_000", "event_name": "prerequisite event name", "stage": 6, "result": "outcome produced when the prerequisite event completes"}}],
        "character_locations": [{{"character_name": "name", "location_keyword": "library"}}],
        "character_relations": [{{"char_a": "name", "char_b": "name", "relation": "affection|hostility|trust|fear", "min_value": 0, "max_value": 100}}],
        "current_time": "night"
      }},
      "priority": 1,
      "start_anchor": "first characters of the original text where the event begins"
    }}
  ],
  "initial_relations": [{{"char_a": "name", "char_b": "name", "affection": 50, "hostility": 50, "trust": 50, "fear": 50 }}],
  "warnings": ["anything that needs user confirmation from the extraction"],
  "title_i18n": {{"ko": "string", "en": "string", "ja": "string", "zh": "string"}},
  "synopsis_i18n": {{"ko": "string", "en": "string", "ja": "string", "zh": "string"}},
  "genre_i18n": {{"ko": "string", "en": "string", "ja": "string", "zh": "string"}},
  "era_i18n": {{"ko": "string", "en": "string", "ja": "string", "zh": "string"}}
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
        genre: str | None = None,
        era: str | None = None,
        max_characters: int = 3,
        max_events: int = 9,
        source_language: str = "ko",
    ) -> dict:
        truncated = context[:5000]
        prompt = USER_PROMPT_TEMPLATE.format(
            title=title or "",
            synopsis=synopsis or "",
            genre=genre or "",
            era=era or "",
            source_language=source_language,
            context=truncated,
            max_characters=max_characters,
            max_events=max_events,
        )

        raw = await self._call_ai_simple(prompt, source_language=source_language)
        data = self._parse_json(raw)
        return self._normalize(data, max_characters=max_characters, max_events=max_events, context_text=truncated)

    async def _call_ai_simple(self, prompt: str, source_language: str = "ko") -> str:
        try:
            from app.services.vertex_ai_service import _ensure_genai_init

            settings = get_settings()

            # Vertex AI 모드 공유 클라이언트
            client = _ensure_genai_init()
            if client is None:
                raise ImportError("google-genai client not available")

            # 시스템 프롬프트 및 생성 옵션을 단일 설정 객체로 통합
            config = types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT + _lang_directive(source_language),
                temperature=0.0,
                max_output_tokens=8192,
                response_mime_type="application/json",
            )

            # 4. 네이티브 비동기(.aio) 호출로 블로킹 없이 실행
            response = await client.aio.models.generate_content(
                model=settings.vertex_ai_model,
                contents=prompt,
                config=config,
            )

            # 5. 응답 잘림(Truncated) 상태 체크 로직
            if response.candidates:
                finish_reason = response.candidates[0].finish_reason
                
                # 새 SDK에서는 types.FinishReason 이넘(Enum)으로 직관적으로 비교합니다.
                if finish_reason == types.FinishReason.MAX_TOKENS:
                    logger.warning(
                        f"AI output truncated (max_tokens=8192, "
                        f"response_len={len(response.text)}): {response.text[:80]}..."
                    )

            return response.text
            
        except ImportError:
            logger.warning("google-genai not available")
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
            raise ContentStructureExtractionError("Failed to parse AI structure extraction response as JSON.") from e
        if not isinstance(data, dict):
            raise ContentStructureExtractionError("AI structure extraction response is not an object.")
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
                    "name_i18n": self._lang_map(static.get("name_i18n")),
                    "intro": str(static.get("intro") or ""),
                    "gender": self._gender(static.get("gender")),
                    "race": self._race(static.get("race")),
                    "age": self._optional_int(static.get("age")),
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
            "title_i18n": self._lang_map(data.get("title_i18n")),
            "synopsis_i18n": self._lang_map(data.get("synopsis_i18n")),
            "genre_i18n": self._lang_map(data.get("genre_i18n")),
            "era_i18n": self._lang_map(data.get("era_i18n")),
        }

    def _lang_map(self, value: Any) -> dict[str, str]:
        """{"ko"|"en"|"ja"|"zh": string} 형태로 정규화, 그 외 값은 무시."""
        d = self._as_dict(value)
        return {
            lang: str(d[lang])[:200]
            for lang in ("ko", "en", "ja", "zh")
            if d.get(lang)
        }

    def _as_dict(self, value: Any) -> dict:
        return value if isinstance(value, dict) else {}

    def _as_list(self, value: Any) -> list:
        return value if isinstance(value, list) else []

    def _gender(self, value: Any) -> str:
        gender = str(value or "unknown").lower()
        return gender if gender in {"male", "female", "unknown"} else "unknown"

    def _race(self, value: Any) -> str:
        """인간(기본값)은 비워 두고, 인간이 아닌 종족만 반영."""
        race = str(value or "").strip()
        if race.lower() in {"인간", "human", ""}:
            return ""
        return race[:60]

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
