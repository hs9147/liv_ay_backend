"""
Vertex AI Gemini 서비스
- ADC(Application Default Credentials) 인증
- 게임 장면 생성 / 1:1 캐릭터 채팅 / 선택지 힌트
- 개발 환경: Mock 응답 자동 사용
"""
import asyncio
import json
import re
import logging
from functools import partial
from typing import Optional

logger = logging.getLogger(__name__)

_vertexai_initialized = False

# 선택지 타입별 값 범위 (스펙 1.3 기준)
_CHOICE_RANGES = {
    "conservative": {"estimated_change": (5, 10), "estimated_risk": (5, 10)},
    "progressive":  {"estimated_change": (15, 20), "estimated_risk": (15, 30)},
}


def _ensure_vertexai_init() -> None:
    global _vertexai_initialized
    if _vertexai_initialized:
        return
    try:
        import vertexai
        from app.core.config import get_settings
        settings = get_settings()
        vertexai.init(
            project=settings.gcp_project_id,
            location=settings.vertex_ai_location,
        )
        _vertexai_initialized = True
        logger.info("Vertex AI initialized")
    except ImportError:
        logger.warning("vertexai not installed — mock mode active")


class VertexAIService:

    async def generate_scene(self, system_prompt: str, user_message: str) -> dict:
        """게임 장면 생성 — 반환: GameScene 구조의 dict"""
        raw = await self._call_gemini(system_prompt, user_message)
        return self._parse_scene(raw)

    async def generate_chat_reply(self, system_prompt: str, message: str) -> dict:
        """1:1 캐릭터 채팅 응답 생성 — 반환: {reply, mood}"""
        raw = await self._call_gemini(system_prompt, message)
        return self._parse_chat(raw)

    async def generate_hint(self, system_prompt: str, user_message: str) -> dict:
        """선택지 힌트 생성 — 반환: {hint: str}"""
        raw = await self._call_gemini(system_prompt, user_message)
        return self._parse_hint(raw)

    # ── Vertex AI 호출 ────────────────────────────────────────────

    async def _call_gemini(self, system_prompt: str, user_message: str) -> str:
        try:
            from vertexai.generative_models import GenerativeModel
            from app.core.config import get_settings

            _ensure_vertexai_init()
            settings = get_settings()

            model = GenerativeModel(
                model_name=settings.vertex_ai_model,
                system_instruction=system_prompt,
            )

            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                partial(
                    model.generate_content,
                    user_message,
                    generation_config={
                        "temperature": 0.9,
                        "max_output_tokens": 2048,
                        "response_mime_type": "application/json",
                    },
                ),
            )
            return response.text

        except ImportError:
            logger.warning("vertexai not installed — using mock response")
            return json.dumps(self._mock_scene())

    # ── 파싱 ───────────────────────────────────────────────────

    def _parse_scene(self, raw: str) -> dict:
        raw = raw.strip()
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not match:
            raise ValueError(f"No JSON in response: {raw[:200]}")

        data = json.loads(match.group())

        if "choices" not in data or not data["choices"]:
            data["choices"] = [
                {"id": 1, "text": "계속 지켜본다", "is_custom": False, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
                {"id": 2, "text": "말을 건다", "is_custom": False, "choice_type": "progressive", "estimated_change": 15, "estimated_risk": 20},
                {"id": 3, "text": "직접 입력", "is_custom": True, "choice_type": "custom"},
            ]
        else:
            last = data["choices"][-1]
            if not last.get("is_custom"):
                data["choices"].append({
                    "id": len(data["choices"]) + 1,
                    "text": "직접 입력",
                    "is_custom": True,
                    "choice_type": "custom",
                })
            # Backfill choice_type if AI omitted it
            non_customs = [c for c in data["choices"] if not c.get("is_custom")]
            for i, choice in enumerate(non_customs):
                if not choice.get("choice_type"):
                    choice["choice_type"] = "conservative" if i == 0 else "progressive"
            for choice in data["choices"]:
                if choice.get("is_custom"):
                    choice["choice_type"] = "custom"

            # Clamp estimated_change / estimated_risk to spec ranges (스펙 1.3)
            for choice in data["choices"]:
                ranges = _CHOICE_RANGES.get(choice.get("choice_type"))
                if not ranges:
                    continue
                for field, (lo, hi) in ranges.items():
                    if field in choice:
                        try:
                            choice[field] = max(lo, min(hi, int(choice[field])))
                        except (TypeError, ValueError):
                            choice[field] = lo

        for i, char in enumerate(data.get("characters_on_scene", [])):
            if "index" not in char:
                char["index"] = i
            if "position_index" not in char.get("current_state", {}):
                char.setdefault("current_state", {})["position_index"] = i

        return data

    def _parse_chat(self, raw: str) -> dict:
        raw = raw.strip()
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not match:
            return {"reply": raw[:200], "mood": "neutral"}
        data = json.loads(match.group())
        return {"reply": data.get("reply", ""), "mood": data.get("mood", "neutral")}

    def _parse_hint(self, raw: str) -> dict:
        raw = raw.strip()
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not match:
            return {"hint": raw[:150]}
        try:
            data = json.loads(match.group())
            return {"hint": data.get("hint", raw[:150])}
        except json.JSONDecodeError:
            return {"hint": raw[:150]}

    # ── Mock (개발용) ────────────────────────────────────────────

    def _mock_scene(self) -> dict:
        return {
            "situation": "상대방이 당신을 날카롭게 바라보며 한 걸음 다가선다.",
            "characters_on_scene": [
                {
                    "character_id": "char_mock",
                    "index": 0,
                    "current_state": {
                        "mood": "suspicious",
                        "outfit": "기본 의상",
                        "position": "center",
                        "position_index": 0,
                    },
                    "image_url": None,
                }
            ],
            "dialogue": [
                {"character_id": "char_mock", "text": "어디서 왔다 하였느냐?"}
            ],
            "choices": [
                {"id": 1, "text": "당당하게 눈을 맞춘다", "is_custom": False, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
                {"id": 2, "text": "시선을 피하며 대답한다", "is_custom": False, "choice_type": "progressive", "estimated_change": 15, "estimated_risk": 20},
                {"id": 3, "text": "직접 입력", "is_custom": True, "choice_type": "custom"},
            ],
            "state_changes": {
                "char_states": {},
                "event_updates": {},
                "current_time": "",
            },
            "outcome_description": None,
            "ai_understood": None,
        }
