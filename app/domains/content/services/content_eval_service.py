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

EVAL_PROMPT_TEMPLATE = """You are a professional editor who reviews interactive-story content built on a source novel.
Players enter the story world as a protagonist and play freely along the source timeline.
Based on the content information below, score four criteria from 0 to 25 each and determine content suitability.

[Story overview]
{overview}

[Story arcs]
{arcs_info}

[Main characters]
{characters_info}

[Scoring criteria]
1. Originality (25): Is the premise fresh and distinctive?
2. Immersion (25): Do the plot and world provoke the reader's curiosity and keep them engaged?
3. Character appeal (25): Are the characters distinct, memorable and three-dimensional?
4. Interactivity (25): Does the world and cast offer ample room for a player to act, choose and diverge?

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
        self, overview: str, arcs: list[dict], characters: list[dict], ui_language: str = "ko"
    ) -> tuple[dict, float]:
        """원작 도서관(줄거리·대목·주요 인물)으로 흥행 기대치 채점. (scores, cost_krw).
        AI 호출/파싱 실패 시 EvalFailedError."""
        target_language = _LANGUAGE_NAMES.get(ui_language, _LANGUAGE_NAMES["ko"])
        prompt = EVAL_PROMPT_TEMPLATE.format(target_language=target_language,
                                             **self._build_content_info(overview, arcs, characters))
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

    MAX_CHARACTERS = 30

    def _build_content_info(self, overview: str, arcs: list[dict], characters: list[dict]) -> dict:
        top = sorted(characters, key=lambda c: -c.get("appearances", 0))[:self.MAX_CHARACTERS]
        char_lines = [
            " · ".join(p for p in (
                c.get("name", "?") + (f" ({', '.join(c.get('aliases') or [])})" if c.get("aliases") else ""),
                c.get("faction", ""), c.get("description", ""),
                f"chapters {c.get('first_chapter')}-{c.get('last_chapter')}") if p)
            for c in top
        ]
        arc_lines = [f"[{a['chapter_from']}-{a['chapter_to']}] {a['summary']}"
                     for a in sorted(arcs, key=lambda a: a["arc_no"]) if a.get("summary")]
        return {
            "overview": overview or "(none)",
            "arcs_info": "\n".join(arc_lines) or "(none)",
            "characters_info": "\n".join(char_lines) or "(none)",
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

