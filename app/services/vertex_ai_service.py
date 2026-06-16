"""
Vertex AI Gemini 서비스
- ADC(Application Default Credentials) 인증
- 게임 장면 생성 / 1:1 캐릭터 채팅 / 선택지 힌트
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


def _normalize_dialogue(raw) -> list[dict]:
    """dialogue를 {character_id, speech, action} 객체 배열로 정규화."""
    if not isinstance(raw, list):
        return []
    normalized = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        cid = (entry.get("character_id") or "").strip()
        speech = (entry.get("speech") or "").strip()
        action = (entry.get("action") or "").strip()
        if not cid or not (speech or action):
            continue
        normalized.append({"character_id": cid, "speech": speech, "action": action})
    return normalized

from typing import Optional
from pydantic import BaseModel
from google import genai
from google.genai import types
from app.core.config import get_settings

# 기존의 bool 플래그 대신, 실제 클라이언트 인스턴스를 전역으로 관리합니다.
_genai_client: Optional["genai.Client"] = None

def _ensure_genai_init() -> Optional["genai.Client"]:
    global _genai_client
    
    # 이미 초기화되어 있다면 기존 클라이언트를 즉시 반환
    if _genai_client is not None:
        return _genai_client
        
    try:
        settings = get_settings()
        
        # 전역 init 대신, 설정값이 주입된 Client 인스턴스를 생성하여 보관합니다.
        _genai_client = genai.Client(
            vertexai=True,
            project=settings.gcp_project_id,
            location=settings.gcp_region,
        )
        logger.info("Google GenAI Client (Vertex AI mode) initialized")
        return _genai_client
        
    except ImportError:
        logger.warning("google-genai not installed — mock mode active")
        return None


# ── 구조화 출력(response_schema) 스키마 ─────────────────────────────
# Gemini structured output용. 동적 키를 피하기 위해 char_states/relationship_delta는 배열.
class _EmotionDelta(BaseModel):
    희: int = 0
    노: int = 0
    애: int = 0
    락: int = 0


class _MentalDelta(BaseModel):
    평온: int = 0
    이성: int = 0
    의지: int = 0


class _PhysicalDelta(BaseModel):
    체력: int = 0
    피로: int = 0
    부상: int = 0


class _LocationDelta(BaseModel):
    region: str = ""
    place: str = ""


class _RelationshipDelta(BaseModel):
    character_id: str
    호의: int = 0
    악의: int = 0
    신뢰: int = 0
    두려움: int = 0
    호칭: Optional[str] = None


class _CharStateDelta(BaseModel):
    character_id: str
    emotion_delta: Optional[_EmotionDelta] = None
    mental_delta: Optional[_MentalDelta] = None
    physical_delta: Optional[_PhysicalDelta] = None
    location: Optional[_LocationDelta] = None
    relationship_delta: Optional[list[_RelationshipDelta]] = None
    reveal_secret: Optional[str] = None


class _CurrentTime(BaseModel):
    year: str = ""
    date: str = ""
    day_of_week: str = ""
    time_period: str = ""


class _StateChanges(BaseModel):
    char_states: list[_CharStateDelta] = []
    current_time: Optional[_CurrentTime] = None
    current_site: Optional[_LocationDelta] = None


class _CurrentState(BaseModel):
    mood: Optional[str] = None
    outfit: Optional[str] = None
    appearance: Optional[str] = None
    position: Optional[str] = None


class _TempRole(BaseModel):
    gender: Optional[str] = None
    role_hint: Optional[str] = None
    suffix: Optional[str] = None


class _CharOnScene(BaseModel):
    character_id: str
    current_state: Optional[_CurrentState] = None
    temp_role: Optional[_TempRole] = None
    image_url: Optional[str] = None


class _DialogueEntry(BaseModel):
    character_id: str
    speech: str = ""
    action: str = ""


class _Choice(BaseModel):
    id: int
    text: str
    is_custom: bool = False
    choice_type: str
    estimated_change: Optional[int] = None
    estimated_risk: Optional[int] = None
    character_id: Optional[str] = None


class _CharLink(BaseModel):
    temp_char_id: str
    real_char_id: str


class SceneResponseSchema(BaseModel):
    situation: str
    referenced_scene_id: Optional[str] = None
    referenced_scene_position: Optional[float] = None
    characters_on_scene: list[_CharOnScene] = []
    dialogue: list[_DialogueEntry] = []
    choices: list[_Choice] = []
    state_changes: Optional[_StateChanges] = None
    outcome_description: Optional[str] = None
    char_links: Optional[list[_CharLink]] = None
    history_reference_need: float = 0.0


class VertexAIService:

    async def generate_scene(self, system_prompt: str, user_message: str) -> dict:
        """게임 장면 생성 — 반환: GameScene 구조의 dict"""
        raw = await self._call_gemini(
            system_prompt, user_message,
            max_output_tokens=4096, response_schema=SceneResponseSchema,
        )
        return self._parse_scene(raw)

    async def generate_hint(self, system_prompt: str, user_message: str) -> dict:
        """선택지 힌트 생성 — 반환: {hint: str}"""
        raw = await self._call_gemini(system_prompt, user_message)
        return self._parse_hint(raw)

    async def generate_summary(self, prompt: str, max_output_tokens: int = 2048, max_chars: int = 600) -> str:
        """단계 요약 등 자유형식 텍스트 생성 — 반환: 원문"""
        raw = await self._call_gemini("", prompt, max_output_tokens=max_output_tokens)
        return raw.strip()[:max_chars] if max_chars else raw.strip()

    # ── Vertex AI 호출 ────────────────────────────────────────────

    async def _call_gemini(
        self, system_prompt: str, user_message: str,
        max_output_tokens: int = 2048, response_schema=None,
    ) -> str:
        try:
            # 1. 차세대 통합 SDK 타입 및 설정 임포트

            # 앞서 개편한 초기화 함수로부터 공유 클라이언트 인스턴스를 확보합니다.
            client = _ensure_genai_init()
            if client is None:
                raise ImportError("google-genai client not available")

            settings = get_settings()

            # 2. 시스템 프롬프트와 하이퍼파라미터를 Config 객체로 통합
            config = types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.9,
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                response_schema=response_schema,
            )

            # 3. 네이티브 비동기(.aio) 호출로 쓰레드 오버헤드 없이 실행
            response = await client.aio.models.generate_content(
                model=settings.vertex_ai_model,
                contents=user_message,
                config=config,
            )
            return response.text

        except ImportError:
            logger.warning("google-genai not installed — using mock response")
            return json.dumps(self._mock_scene())

    # ── 파싱 ───────────────────────────────────────────────────

    def _parse_scene(self, raw: str) -> dict:
        raw = raw.strip()
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not match:
            raise ValueError(f"No JSON in response: {raw[:200]}")

        data = json.loads(match.group())

        data["situation"] = data.get("situation") or ""
        data["dialogue"] = _normalize_dialogue(data.get("dialogue"))

        if "choices" not in data or not data["choices"]:
            data["choices"] = [
                {"id": 1, "text": "계속 지켜본다", "is_custom": False, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
                {"id": 2, "text": "말을 건다", "is_custom": False, "choice_type": "progressive", "estimated_change": 15, "estimated_risk": 20},
                {"id": 3, "text": "이동 한다", "is_custom": False, "choice_type": "move"},
            ]
        else:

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
            char["index"] = i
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