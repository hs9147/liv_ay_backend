"""
Vertex AI Gemini 서비스
- ADC(Application Default Credentials) 인증
- 게임 장면 생성 / 1:1 캐릭터 채팅
- 개발 환경: Mock 응답 자동 사용
"""
import json
import re
import uuid
import logging
from typing import Optional

logger = logging.getLogger(__name__)


class VertexAIService:

    async def generate_scene(
        self,
        system_prompt: str,
        user_message: str,
    ) -> dict:
        """
        게임 장면 생성
        반환: GameScene 구조의 dict
        """
        try:
            raw = await self._call_gemini(system_prompt, user_message)
            return self._parse_scene(raw)
        except Exception as e:
            logger.error(f"Scene generation failed: {e}")
            return self._mock_scene()

    async def generate_chat_reply(
        self,
        system_prompt: str,
        message: str,
    ) -> dict:
        """
        1:1 캐릭터 채팅 응답 생성
        반환: {reply, mood}
        """
        try:
            raw = await self._call_gemini(system_prompt, message)
            return self._parse_chat(raw)
        except Exception as e:
            logger.error(f"Chat generation failed: {e}")
            return {"reply": "...", "mood": "neutral"}

    # ── Vertex AI 호출 ────────────────────────────────────

    async def _call_gemini(self, system_prompt: str, user_message: str) -> str:
        try:
            import vertexai
            from vertexai.generative_models import GenerativeModel, Content, Part
            from app.core.config import get_settings

            settings = get_settings()
            vertexai.init(
                project=settings.gcp_project_id,
                location=settings.vertex_ai_location,
            )

            model = GenerativeModel(
                model_name=settings.vertex_ai_model,
                system_instruction=system_prompt,
            )

            response = model.generate_content(
                user_message,
                generation_config={
                    "temperature": 0.9,
                    "max_output_tokens": 1024,
                    "response_mime_type": "application/json",
                },
            )
            return response.text

        except ImportError:
            logger.warning("vertexai not installed — using mock response")
            return json.dumps(self._mock_scene())

    # ── 파싱 ─────────────────────────────────────────────

    def _parse_scene(self, raw: str) -> dict:
        raw = raw.strip()
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not match:
            raise ValueError(f"No JSON in response: {raw[:200]}")

        data = json.loads(match.group())

        # 필수 필드 보정
        if "choices" not in data or not data["choices"]:
            data["choices"] = [
                {"id": 1, "text": "계속 지켜본다", "is_custom": False},
                {"id": 2, "text": "말을 건다", "is_custom": False},
                {"id": 3, "text": "직접 입력", "is_custom": True},
            ]
        else:
            # 마지막 선택지가 직접 입력이 아니면 추가
            last = data["choices"][-1]
            if not last.get("is_custom"):
                data["choices"].append({
                    "id": len(data["choices"]) + 1,
                    "text": "직접 입력",
                    "is_custom": True,
                })

        # characters_on_scene index 보정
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
        return {
            "reply": data.get("reply", ""),
            "mood": data.get("mood", "neutral"),
        }

    # ── Mock (개발용) ─────────────────────────────────────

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
                {"id": 1, "text": "당당하게 눈을 마주친다", "is_custom": False},
                {"id": 2, "text": "시선을 피하며 대답한다", "is_custom": False},
                {"id": 3, "text": "직접 입력", "is_custom": True},
            ],
            "ai_understood": None,
        }
