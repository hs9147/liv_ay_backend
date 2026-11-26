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
from app.shared.self_model import (
    SelfModelUnavailable, call_ollama, self_model_requested, stream_ollama,
    response_format as self_model_format,
)

logger = logging.getLogger(__name__)


class ContentSafetyError(Exception):
    """AI가 안전 정책으로 응답을 거부했을 때 발생."""
    def __init__(self, message: str, is_violation: bool = False):
        super().__init__(message)
        self.is_violation = is_violation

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

# 기존의 bool 플래그 대신, 실제 클라이언트 인스턴스들을 위치(location)별로 전역 관리합니다.
_genai_clients: dict[str, "genai.Client"] = {}

def _ensure_genai_init(location: Optional[str] = None) -> Optional["genai.Client"]:
    global _genai_clients
    
    try:
        settings = get_settings()
        loc = location or settings.gcp_region
        
        # 이미 해당 위치로 초기화되어 있다면 기존 클라이언트를 즉시 반환
        if loc in _genai_clients:
            return _genai_clients[loc]
            
        # 설정값이 주입된 Client 인스턴스를 생성하여 보관합니다.
        client = genai.Client(
            vertexai=True,
            project=settings.gcp_project_id,
            location=loc,
        )
        _genai_clients[loc] = client
        logger.info(f"Google GenAI Client (Vertex AI mode) initialized for location: {loc}")
        return client
        
    except ImportError:
        logger.warning("google-genai not installed — Vertex AI calls will fail")
        return None


async def _call_gpt_oss(
    system_prompt: str, user_message: str,
    max_output_tokens: int = 2048, is_adult: bool = False,
) -> tuple[str, float]:
    """Vertex AI Model Garden의 gpt-oss(MaaS, OpenAI 호환 Chat Completions 엔드포인트) 호출.

    Gemini 경로(_call_gemini/_call_ai)와 달리 카테고리별 SafetySetting이나 엄격한
    response_schema 강제가 없다 — JSON object 모드 + 프롬프트 자체의 형식 지시에만 의존한다
    (is_adult은 인터페이스 호환을 위해 받되 실제로 사용하지 않음).
    """
    import httpx
    import google.auth
    import google.auth.transport.requests
    from app.models.monitor import GPT_OSS_INPUT_KRW_PER_TOKEN, GPT_OSS_OUTPUT_KRW_PER_TOKEN

    settings = get_settings()
    creds, _ = google.auth.default()
    creds.refresh(google.auth.transport.requests.Request())

    url = (
        f"https://{settings.gcp_region}-aiplatform.googleapis.com/v1/projects/"
        f"{settings.gcp_project_id}/locations/{settings.gcp_region}/endpoints/openapi/chat/completions"
    )
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_message})

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"},
            json={
                "model": settings.gpt_oss_model,
                "messages": messages,
                "max_tokens": max_output_tokens,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
            },
        )
        resp.raise_for_status()
        data = resp.json()

    choice = (data.get("choices") or [{}])[0]
    text = ((choice.get("message") or {}).get("content") or "").strip()
    if not text:
        raise ContentSafetyError("AI response is empty.")

    usage = data.get("usage") or {}
    cost_krw = (
        (usage.get("prompt_tokens", 0) or 0) * GPT_OSS_INPUT_KRW_PER_TOKEN
        + (usage.get("completion_tokens", 0) or 0) * GPT_OSS_OUTPUT_KRW_PER_TOKEN
    )
    logger.info(
        f"gpt-oss tokens: max_output_tokens={max_output_tokens}, "
        f"input_tokens={usage.get('prompt_tokens', 0) or 0}, "
        f"output_tokens={usage.get('completion_tokens', 0) or 0}"
    )
    return text, cost_krw


# ── 구조화 출력(response_schema) 스키마 ─────────────────────────────
# Gemini structured output용. 동적 키를 피하기 위해 char_states/relationship_delta는 배열.
class _EmotionDelta(BaseModel):
    희: int = 0
    노: int = 0
    애: int = 0
    락: int = 0


class _EnergyDelta(BaseModel):
    체력: int = 0
    이성: int = 0
    의지: int = 0


class _ImpairmentDelta(BaseModel):
    부상: int = 0
    스트레스: int = 0
    피로: int = 0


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
    energy_delta: Optional[_EnergyDelta] = None
    impairment_delta: Optional[_ImpairmentDelta] = None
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
    age_group: Optional[str] = None
    name: Optional[str] = None
    title: Optional[str] = None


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

    async def generate_scene(self, system_prompt: str, user_message: str, num_players: int = 1, is_adult: bool = False) -> tuple[dict, float]:
        """게임 장면 생성 — 반환: (GameScene dict, cost_krw)"""
        max_tokens = min(8192 + 512 * max(num_players - 1, 0), 16384)
        raw, cost = await self._call_gemini(
            system_prompt, user_message,
            max_output_tokens=max_tokens, response_schema=SceneResponseSchema,
            is_adult=is_adult,
        )
        return self._parse_scene(raw), cost

    async def generate_hint(self, system_prompt: str, user_message: str, is_adult: bool = False) -> tuple[dict, float]:
        """선택지 힌트 생성 — 반환: ({hint: str}, cost_krw)"""
        raw, cost = await self._call_gemini(system_prompt, user_message, is_adult=is_adult)
        return self._parse_hint(raw), cost

    async def generate_json(
        self, system_prompt: str, user_message: str, max_output_tokens: int = 2048,
        is_adult: bool = False,
    ) -> tuple[str, float]:
        """**JSON을 받아야 하는 호출.** 반환: (원문, cost_krw)

        `generate_summary`와 두 가지가 다르다:
        - 지시가 **시스템 자리**로 간다. 사용자 메시지에 합쳐 넣으면 모델이 그것을
          자료의 일부로 읽고, 지시를 따르는 강도가 떨어진다.
        - `response_mime_type`이 JSON이다. 텍스트 모드에서는 설명이나 울타리가 섞여
          나오고, 그걸 벗기는 일이 부르는 쪽마다 생긴다.

        스키마는 넘기지 않는다 — 게임 정의처럼 중첩이 깊은 스키마는 Gemini의
        response_schema 부분집합에 들어가지 않는다. 형식 판정은 부르는 쪽이 한다.

        빈 스키마(`{"type": "object"}`)로 JSON 분기를 타려는 우회는 쓰지 않는다.
        모델이 그것을 **속성 없는 객체**로 강제해 `{}`만 돌려준다 — 실측에서 그랬다.
        """
        raw, cost = await self._call_gemini(
            system_prompt, user_message,
            max_output_tokens=max_output_tokens,
            json_mime=True, is_adult=is_adult,
        )
        return raw.strip(), cost

    async def generate_summary(self, prompt: str, max_output_tokens: int = 2048, max_chars: int = 600) -> tuple[str, float]:
        """단계 요약 등 자유형식 텍스트 생성 — 반환: (원문, cost_krw)"""
        raw, cost = await self._call_gemini("", prompt, max_output_tokens=max_output_tokens)
        text = raw.strip()[:max_chars] if max_chars else raw.strip()
        return text, cost

    # ── v4.0 LLM 응답 분할 생성기 ────────────────────────────────────

    async def stream_situation(
        self,
        system_prompt: str,
        user_message: str,
        is_adult: bool = False,
    ):
        """v4.0 Situation 스트리밍 생성기 — (chunk_text, None) yield 후 마지막에 (None, (full_text, cost_krw)) yield"""
        if self_model_requested():
            try:
                async for item in self._stream_self_model(system_prompt, user_message):
                    yield item
                return
            except SelfModelUnavailable as e:
                logger.warning(f"Self model unavailable, falling back: {e}")

        from google.genai import types
        from app.models.monitor import gemini_cost_krw

        settings = get_settings()
        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")

        _all_categories = [
            "HARM_CATEGORY_SEXUALLY_EXPLICIT",
            "HARM_CATEGORY_DANGEROUS_CONTENT",
            "HARM_CATEGORY_HARASSMENT",
            "HARM_CATEGORY_HATE_SPEECH",
        ]
        safety_settings = [
            types.SafetySetting(
                category=cat,
                threshold="BLOCK_NONE" if is_adult else "BLOCK_LOW_AND_ABOVE",
            )
            for cat in _all_categories
        ]

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.0,
            max_output_tokens=2048,
            response_mime_type="text/plain",
            safety_settings=safety_settings,
        )

        import inspect
        model = settings.ai_model_gameplay or settings.vertex_ai_model
        res_or_stream = client.aio.models.generate_content_stream(
            model=model,
            contents=user_message,
            config=config,
        )
        response_stream = await res_or_stream if inspect.isawaitable(res_or_stream) else res_or_stream

        accumulated_text = ""
        cost_krw = 0.0
        buffer = ""

        async for chunk in response_stream:
            if chunk.text:
                accumulated_text += chunk.text
                buffer += chunk.text

                # 띄어쓰기(' ')나 줄바꿈('\n') 단위로 버퍼링하여 전달
                while True:
                    space_idx = buffer.find(' ')
                    newline_idx = buffer.find('\n')

                    if space_idx == -1 and newline_idx == -1:
                        break

                    if space_idx != -1 and (newline_idx == -1 or space_idx < newline_idx):
                        cut_idx = space_idx + 1
                    else:
                        cut_idx = newline_idx + 1

                    to_send = buffer[:cut_idx]
                    buffer = buffer[cut_idx:]
                    yield to_send, None

            if hasattr(chunk, "usage_metadata") and chunk.usage_metadata:
                cost_krw = gemini_cost_krw(chunk.usage_metadata)

        if buffer:
            yield buffer, None

        yield None, (accumulated_text, cost_krw)

    async def _stream_self_model(self, system_prompt: str, user_message: str):
        """자체 모델 스트리밍. Gemini 경로처럼 띄어쓰기·줄바꿈 단위로 묶어 내보낸다."""
        accumulated_text = ""
        buffer = ""
        async for text in stream_ollama(system_prompt, user_message, max_output_tokens=2048):
            accumulated_text += text
            buffer += text
            cut = max(buffer.rfind(" "), buffer.rfind("\n"))
            if cut != -1:
                yield buffer[:cut + 1], None
                buffer = buffer[cut + 1:]
        if buffer:
            yield buffer, None
        yield None, (accumulated_text, 0.0)

    async def generate_split_mode(
        self,
        system_prompt: str,
        user_message: str,
        response_schema=None,
        is_adult: bool = False,
        max_output_tokens: int = 2048,
    ) -> tuple[str, float]:
        """v4.0 분할 모드(OUTCOME, DIALOG, CHOICE, STATUS) 비동기 생성"""
        return await self._call_gemini(
            system_prompt=system_prompt,
            user_message=user_message,
            max_output_tokens=max_output_tokens,
            response_schema=response_schema,
            is_adult=is_adult,
        )

    # ── Vertex AI 호출 ────────────────────────────────────────────

    async def _call_gemini(
        self, system_prompt: str, user_message: str,
        max_output_tokens: int = 2048, response_schema=None,
        is_adult: bool = False, json_mime: bool = False,
    ) -> tuple[str, float]:
        from app.models.monitor import gemini_cost_krw

        settings = get_settings()
        if self_model_requested():
            try:
                return await call_ollama(
                    system_prompt, user_message, max_output_tokens=max_output_tokens,
                    fmt=self_model_format(response_schema, json_mime),
                )
            except SelfModelUnavailable as e:
                logger.warning(f"Self model unavailable, falling back: {e}")
        if settings.ai_provider_gameplay == "gpt_oss":
            return await _call_gpt_oss(system_prompt, user_message, max_output_tokens=max_output_tokens, is_adult=is_adult)

        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")

        _all_categories = [
            "HARM_CATEGORY_SEXUALLY_EXPLICIT",
            "HARM_CATEGORY_DANGEROUS_CONTENT",
            "HARM_CATEGORY_HARASSMENT",
            "HARM_CATEGORY_HATE_SPEECH",
        ]
        safety_settings = [
            types.SafetySetting(
                category=cat,
                threshold="BLOCK_NONE" if is_adult else "BLOCK_LOW_AND_ABOVE",
            )
            for cat in _all_categories
        ]

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.0,
            max_output_tokens=max_output_tokens,
            # 스키마 **없이** JSON만 받고 싶을 때가 있다(json_mime). 빈 스키마를 넘겨
            # 그 분기를 타려 하면 모델이 그것을 "속성 없는 객체"로 강제해 `{}`만 낸다 —
            # 실측에서 실제로 그랬다.
            response_mime_type=(
                "application/json"
                if (response_schema is not None or json_mime) else "text/plain"
            ),
            response_schema=response_schema,
            safety_settings=safety_settings,
        )

        model = settings.ai_model_gameplay or settings.vertex_ai_model
        response = await client.aio.models.generate_content(
            model=model,
            contents=user_message,
            config=config,
        )

        if not response.candidates:
            logger.warning(
                f"AI response returned no candidates (is_adult={is_adult}, "
                f"prompt_feedback={response.prompt_feedback})"
            )
            raise ContentSafetyError("No AI response was returned.")
        finish_reason = response.candidates[0].finish_reason
        if finish_reason == types.FinishReason.SAFETY and not is_adult:
            raise ContentSafetyError(f"AI response was rejected by safety policy. (is_adult={is_adult})", is_violation=True)
        if finish_reason == types.FinishReason.SAFETY and is_adult:
            logger.warning(f"AI safety filter triggered but ignored (is_adult={is_adult})")
            if not response.text:
                raise ContentSafetyError(f"AI response was empty due to safety policy. (is_adult={is_adult})")
        if finish_reason == types.FinishReason.MAX_TOKENS:
            logger.warning(f"AI response truncated (MAX_TOKENS, max_output_tokens={max_output_tokens})")

        usage = getattr(response, "usage_metadata", None)
        cost_krw = gemini_cost_krw(usage)
        if usage:
            logger.info(
                f"Gemini tokens: max_output_tokens={max_output_tokens}, "
                f"input_tokens={getattr(usage, 'prompt_token_count', 0) or 0}, "
                f"output_tokens={getattr(usage, 'candidates_token_count', 0) or 0}"
            )

        return response.text, cost_krw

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