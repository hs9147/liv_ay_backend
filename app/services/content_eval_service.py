"""
콘텐츠 흥행 기대치 평가 서비스
- Vertex AI Gemini로 4개 항목 채점 (각 25점, 총 100점)
- 독창성 / 몰입도 / 캐릭터 매력 / 상호작용성
"""
import json
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

EVAL_PROMPT_TEMPLATE = """
당신은 비주얼 노벨 게임 콘텐츠를 심사하는 전문 편집자입니다.
아래 콘텐츠를 읽고 4개 항목을 각각 0~25점으로 채점하세요.

[콘텐츠 정보]
{content_info}

[채점 기준]
1. 독창성(25점): 흔한 클리셰를 벗어난 참신한 설정인가?
2. 몰입도(25점): 도입부가 독자의 궁금증을 유발하는가?
3. 캐릭터 매력(25점): 등장인물의 외모/성격 설정이 입체적인가?
4. 상호작용성(25점): 유저의 선택이나 입력이 개입할 여지가 충분한가?

반드시 아래 JSON 형식으로만 응답하세요. 다른 텍스트는 포함하지 마세요:
{{
  "originality": <0-25>,
  "immersion": <0-25>,
  "character_appeal": <0-25>,
  "interactivity": <0-25>,
  "reason": "<간략한 평가 이유 1~2줄>"
}}
"""


class ContentEvalService:

    async def evaluate(self, context: str, characters: list) -> dict:
        """
        Vertex AI Gemini로 흥행 기대치 채점
        반환: {originality, immersion, character_appeal, interactivity, total, reason}
        """
        content_info = self._build_content_info(context, characters)
        prompt = EVAL_PROMPT_TEMPLATE.format(content_info=content_info)

        try:
            raw = await self._call_vertex_ai(prompt)
            scores = self._parse_scores(raw)
        except Exception as e:
            logger.error(f"Eval AI call failed: {e}")
            # 평가 실패 시 0점 반환 (재평가 유도)
            return {
                "originality": 0, "immersion": 0,
                "character_appeal": 0, "interactivity": 0,
                "total": 0, "reason": "평가 오류",
            }

        scores["total"] = (
            scores["originality"] + scores["immersion"] +
            scores["character_appeal"] + scores["interactivity"]
        )
        return scores

    def _build_content_info(self, context: str, characters: list) -> str:
        """평가용 콘텐츠 요약 텍스트 생성"""
        char_lines = []
        for char in characters:
            static = char.get("static") or char.get("external", {})
            dynamic = char.get("dynamic") or char.get("internal", {})
            appearance = static.get("appearance") or dynamic.get("appearance", "")
            joy = dynamic.get("joy", 50)
            mood = dynamic.get("mood") or f"희={joy}"
            char_lines.append(
                f"- {static.get('name', '?')} ({static.get('gender', '?')}, {static.get('age', '?')}세): "
                f"{appearance} / {mood}"
            )

        return f"""세계관:\n{context[:2000]}\n\n등장인물:\n""" + "\n".join(char_lines)

    async def _call_vertex_ai(self, prompt: str) -> str:
        """Vertex AI Gemini 호출 (ADC 인증)"""
        try:
            import vertexai
            from vertexai.generative_models import GenerativeModel
            from app.core.config import get_settings

            settings = get_settings()
            vertexai.init(
                project=settings.gcp_project_id,
                location=settings.vertex_ai_location,
            )
            model = GenerativeModel(settings.vertex_ai_model)
            response = model.generate_content(prompt)
            return response.text

        except ImportError:
            logger.warning("vertexai not installed, using mock response")
            return self._mock_response()

    def _parse_scores(self, raw: str) -> dict:
        """AI 응답에서 JSON 파싱"""
        # JSON 블록 추출 (```json ... ``` 형식도 처리)
        raw = raw.strip()
        json_match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not json_match:
            raise ValueError(f"No JSON found in response: {raw[:200]}")

        data = json.loads(json_match.group())

        def clamp(val: Optional[int], max_val: int = 25) -> int:
            if val is None:
                return 0
            return int(val) # max(0, min(int(val), max_val)) # 점수 범위 클램프 (0~25)

        return {
            "originality":      clamp(data.get("originality")),
            "immersion":        clamp(data.get("immersion")),
            "character_appeal": clamp(data.get("character_appeal")),
            "interactivity":    clamp(data.get("interactivity")),
            "reason":           str(data.get("reason", ""))[:200],
        }

    def _mock_response(self) -> str:
        """개발 환경용 Mock 응답"""
        return '{"originality": 20, "immersion": 18, "character_appeal": 22, "interactivity": 19, "reason": "Mock 평가"}'
