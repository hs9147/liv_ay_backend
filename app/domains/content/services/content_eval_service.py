"""
콘텐츠 흥행 기대치 평가 서비스
- Vertex AI Gemini로 4개 항목 채점 (각 25점, 총 100점)
- 독창성 / 몰입도 / 캐릭터 매력 / 상호작용성
"""
import logging
import re
import json
from typing import Optional

logger = logging.getLogger(__name__)

EVAL_PROMPT_TEMPLATE = """You are a professional editor who reviews visual-novel game content.
Based on the structured content information below, score four criteria from 0 to 25 each and determine content suitability.

[Characters]
{characters_info}

[Relationships]
{relationships_info}

[Event list]
{events_info}

[Scoring criteria]
1. Originality (25): Does the premise and event structure break away from common cliches?
2. Immersion (25): Do the event progression and character backgrounds provoke the reader's curiosity?
3. Character appeal (25): Are the characters' looks, personalities, backgrounds, and relationships three-dimensional?
4. Interactivity (25): Does the event structure offer ample room for player choice and intervention?

[Suitability check]
If the content includes adult-only material (sexual description, excessive violence, adult themes), set is_adult_content to true.

[Copyright check]
If the characters, settings, or plot appear to be substantially taken from an existing copyrighted work (a published novel, comic/manga, game, film, TV series, etc.) rather than an original creation, set copyright_flagged to true and name the suspected source work in copyright_note. Generic genre tropes, common archetypes, parody-level similarity, or historical/public-domain material do NOT count — flag only clear, substantial borrowing of protected expression.

Respond only in the JSON format below.
Write "reason" and "copyright_note" in {target_language}:
{{"originality": <0-25>, "immersion": <0-25>, "character_appeal": <0-25>, "interactivity": <0-25>, "is_adult_content": <true/false>, "copyright_flagged": <true/false>, "copyright_note": "<suspected source work and grounds, or empty string>", "reason": "<1-2 lines explaining the evaluation>"}}"""

_LANGUAGE_NAMES = {
    "ko": "Korean",
    "en": "English",
    "ja": "Japanese",
    "zh": "Chinese",
}


class EvalFailedError(Exception):
    """AI 평가 호출/파싱 실패. '0점'과 달리 점수 자체가 없는 상태 —
    이전에는 all-zeros를 반환해 실패가 낮은 점수로 위장됐다."""


class ContentEvalService:

    async def evaluate(
        self, characters: list, relationships: list, events: list, ui_language: str = "ko"
    ) -> tuple[dict, float]:
        """Vertex AI Gemini로 흥행 기대치 채점. (scores, cost_krw) 반환.
        AI 호출/파싱 실패 시 EvalFailedError."""
        content_info = self._build_content_info(characters, relationships, events)
        target_language = _LANGUAGE_NAMES.get(ui_language, _LANGUAGE_NAMES["ko"])
        prompt = EVAL_PROMPT_TEMPLATE.format(target_language=target_language, **content_info)

        try:
            raw, cost_krw = await self._call_vertex_ai(prompt)
            scores = self._parse_scores(raw)
        except Exception as e:
            logger.error(f"Eval AI call failed: {e}")
            raise EvalFailedError(str(e)) from e

        scores["total"] = (
            scores["originality"] + scores["immersion"] +
            scores["character_appeal"] + scores["interactivity"]
        )
        return scores, cost_krw

    def _build_content_info(self, characters: list, relationships: list, events: list) -> dict:
        char_lines = []
        for char in characters:
            s = char.get("static") or {}
            b = char.get("behavioral") or {}
            parts = [
                f"{s.get('name', '?')} ({s.get('gender', '?')}, {s.get('age_group') or s.get('age', '?')})",
            ]
            for field in ("personality", "job", "appearance", "face", "atmosphere", "speech_style", "talent"):
                val = s.get(field, "")
                if val:
                    parts.append(f"  {field}: {val}")
            for field in ("background", "values", "desires", "restrictions", "abilities", "trauma"):
                val = b.get(field, "")
                if val:
                    parts.append(f"  {field}: {val}")
            if s.get("secret"):
                parts.append(f"  secret: {s['secret']}")
            char_lines.append("\n".join(parts))

        rel_lines = []
        for r in relationships:
            a = r.get("char_a", "?")
            b_name = r.get("char_b", "?")
            dims = [f"{k}={r[k]}" for k in ("affection", "hostility", "trust", "fear") if r.get(k)]
            rel_lines.append(f"{a} → {b_name}: {', '.join(dims) or 'neutral'}")

        event_lines = []
        for ev in events:
            name = ev.get("name", "")
            summary = ev.get("summary", "")
            priority_label = {0: "urgent", 1: "main", 2: "sub", 3: "daily"}.get(ev.get("priority", 1), "main")
            event_lines.append(f"[{priority_label}] {name}: {summary}")

        return {
            "characters_info": "\n\n".join(char_lines) or "(none)",
            "relationships_info": "\n".join(rel_lines) or "(none)",
            "events_info": "\n".join(event_lines) or "(none)",
        }

    async def _call_vertex_ai(self, prompt: str) -> tuple[str, float]:
        try:
            from app.core.config import get_settings
            from app.models.monitor import gemini_cost_krw
            from app.shared.vertex_ai_service import _ensure_genai_init

            settings = get_settings()

            # Vertex AI 호환 공유 클라이언트
            client = _ensure_genai_init()
            if client is None:
                raise ImportError("google-genai client not available")

            # 네이티브 비동기(.aio) 텍스트 생성 호출
            response = await client.aio.models.generate_content(
                model=settings.vertex_ai_model,  # 예: 'gemini-2.5-flash' 등
                contents=prompt
            )

            cost_krw = gemini_cost_krw(getattr(response, "usage_metadata", None))
            return response.text, cost_krw

        except Exception as e:
            logger.error(f"Vertex AI call failed: {e}")
            raise e

    def _parse_scores(self, raw: str) -> dict:
        raw = raw.strip()
        json_match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not json_match:
            raise ValueError(f"No JSON found in response: {raw[:200]}")
        data = json.loads(json_match.group())

        def clamp(val: Optional[int]) -> int:
            if val is None:
                return 0
            return max(0, min(int(val), 25))

        return {
            "originality":      clamp(data.get("originality")),
            "immersion":        clamp(data.get("immersion")),
            "character_appeal": clamp(data.get("character_appeal")),
            "interactivity":    clamp(data.get("interactivity")),
            "is_nsfw":          bool(data.get("is_adult_content", False)),
            "copyright_flagged": bool(data.get("copyright_flagged", False)),
            "copyright_note":   str(data.get("copyright_note", ""))[:200],
            "reason":           str(data.get("reason", ""))[:200],
        }

