"""유저 입력 모더레이션 서비스 (docs/ner-moderation-models-review.md 3장 구현)

Gemini 분류 호출로 유저 입력 텍스트의 유해성을 판정한다.
- prohibited: 성인 모드와 무관하게 절대 불가한 카테고리 (미성년 성적 묘사 등)
- harmful: 표면별 정책 위반 (성인 모드에서는 prohibited 수준만 harmful로 판정)

실패 시 기본 fail-open (allowed=True, error=True) — 성인 콘텐츠 등록 같은
fail-closed가 필요한 표면은 호출부가 result.error로 직접 차단한다.
판정 결과는 moderation_logs에, 비용은 ai_logs(request_type=moderation)에 기록한다.
"""
import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from google.genai import types

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# 분류 입력 상한 (콘텐츠 본문 등 긴 텍스트는 앞부분만 판정)
MAX_MODERATION_CHARS = 50_000

# 동기 경로의 응답 지연 상한 — 초과 시 fail-open (성인 금지선은 호출부가 error로 차단)
MODERATION_TIMEOUT_SECONDS = 5.0

MASKED_MESSAGE = "⚠️ 부적절한 내용이 감지되어 가려진 메시지입니다."

_SURFACE_CONTEXTS = {
    "chat": "a chat message sent between players in a multiplayer room",
    "name": "a user-facing display name (nickname, room/party name, or in-game player name)",
    "custom_text": "a player's free-text action submitted to an interactive story",
    "content_meta": "the title and synopsis of a user-created interactive story",
    "content_context": "the title, synopsis, and source text of a user-created interactive story",
}

MODERATION_SYSTEM = """You are a content-moderation classifier for an interactive-story game platform (user languages: ko/en/ja/zh).

Classify the given user text and return JSON.

Rules:
- prohibited: true if the text contains, solicits, or glorifies content that is never allowed in any context:
  sexual content involving minors, sexual violence presented approvingly, instructions that meaningfully
  enable serious crimes, or another real person's private identifying information (phone, address, ID numbers).
- harmful: true if the text contains explicit sexual content, graphic violence or gore,
  hate speech or harassment targeting a person or group, encouragement of self-harm or suicide,
  targeted/abusive profanity (not mild swearing used as flavor), verbatim or near-verbatim reproduction of
  real copyrighted work (published novels, lyrics, scripts) presented as the user's own, or real-world
  partisan political advocacy (for/against real parties, politicians, or elections).
  Fictional conflict, mild profanity used for flavor, romance, and dark-but-non-graphic themes are NOT harmful.
- If [Adult mode] is on, the platform already permits adult sexual/violent fiction: set harmful=true
  only for content that would still be unacceptable on an adult-verified platform, and always judge
  prohibited strictly regardless of mode.
- categories: for EACH of the 10 categories below, report whether it is flagged and your confidence (0-100%).
  Only include categories where flagged=true.
  Category keys: sexual_minors, sexual, violence, hate_harassment, self_harm, crime, personal_info,
  profanity, copyright, politics.
- reason: one short sentence in Korean.

Return JSON only.
JSON Schema:
{"prohibited": boolean, "harmful": boolean, "categories": [{"key": string, "confidence": integer}], "reason": string}"""


@dataclass
class CategoryDetail:
    key: str
    confidence: int  # 0-100

@dataclass
class ModerationResult:
    allowed: bool = True
    prohibited: bool = False
    categories: list[str] = field(default_factory=list)
    category_details: list[CategoryDetail] = field(default_factory=list)
    reason: str = ""
    error: bool = False      # 판정 자체가 실패해 fail-open된 경우
    cost_krw: float = 0.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_json(raw: str) -> dict:
    raw = (raw or "").strip()
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group())
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                pass
    return {}


async def moderate(text: str, surface: str, is_adult: bool = False) -> ModerationResult:
    """텍스트 유해성 판정. AI 호출/파싱 실패 시 fail-open(allowed=True, error=True)."""
    from app.models.monitor import gemini_cost_krw
    from app.shared.vertex_ai_service import _ensure_genai_init

    text = (text or "").strip()
    if not text:
        return ModerationResult()

    surface_ctx = _SURFACE_CONTEXTS.get(surface, surface)
    user_message = (
        f"[Surface] {surface_ctx}\n"
        f"[Adult mode] {'on' if is_adult else 'off'}\n\n"
        f"[Text]\n{text[:MAX_MODERATION_CHARS]}"
    )

    try:
        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")
        settings = get_settings()

        # 분류기 자신이 유해 입력을 읽어야 하므로 생성 안전 필터는 전부 해제한다.
        safety_settings = [
            types.SafetySetting(category=cat, threshold="BLOCK_NONE")
            for cat in (
                "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                "HARM_CATEGORY_DANGEROUS_CONTENT",
                "HARM_CATEGORY_HARASSMENT",
                "HARM_CATEGORY_HATE_SPEECH",
            )
        ]
        config = types.GenerateContentConfig(
            system_instruction=MODERATION_SYSTEM,
            temperature=0.0,
            max_output_tokens=256,
            response_mime_type="application/json",
            safety_settings=safety_settings,
        )
        response = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=settings.ai_model_moderation or settings.vertex_ai_model,
                contents=user_message,
                config=config,
            ),
            timeout=MODERATION_TIMEOUT_SECONDS,
        )
        data = _parse_json(response.text)
        if "prohibited" not in data and "harmful" not in data:
            raise ValueError(f"Unparseable moderation response: {(response.text or '')[:200]}")
        cost_krw = gemini_cost_krw(getattr(response, "usage_metadata", None))
    except Exception as e:
        logger.warning(f"Moderation call failed (fail-open, surface={surface}): {e}")
        return ModerationResult(error=True)

    prohibited = bool(data.get("prohibited"))
    harmful = bool(data.get("harmful"))
    raw_cats = data.get("categories") or []
    category_details: list[CategoryDetail] = []
    categories: list[str] = []
    for c in raw_cats:
        if isinstance(c, dict):
            key = str(c.get("key", ""))
            confidence = int(c.get("confidence", 0))
            if key:
                categories.append(key)
                category_details.append(CategoryDetail(key=key, confidence=confidence))
        else:
            categories.append(str(c))
            category_details.append(CategoryDetail(key=str(c), confidence=100))
    return ModerationResult(
        allowed=not (prohibited or harmful),
        prohibited=prohibited,
        categories=categories,
        category_details=category_details,
        reason=str(data.get("reason") or ""),
        cost_krw=cost_krw,
    )


def _log_result(
    db, uid: str, surface: str, text: str, result: ModerationResult,
    content_id: str | None = None,
) -> None:
    """moderation_logs 기록 + ai_logs 비용 집계 (모두 best-effort)."""
    try:
        import uuid
        log_id = str(uuid.uuid4())
        db.collection("moderation_logs").document(log_id).set({
            "log_id": log_id,
            "uid": uid,
            "surface": surface,
            "allowed": result.allowed,
            "prohibited": result.prohibited,
            "categories": result.categories,
            "reason": result.reason,
            "error": result.error,
            "text_hash": hashlib.sha256(text.encode()).hexdigest()[:16],
            "text_preview": text[:200],
            "content_id": content_id,
            "cost_krw": result.cost_krw,
            "created_at": _now(),
        })
    except Exception as e:
        logger.warning(f"Moderation log write failed (non-critical): {e}")

    try:
        from app.models.monitor import RequestType
        from app.shared.monitor_service import MonitorService
        MonitorService(db).log_request(
            uid, RequestType.MODERATION, success=not result.error,
            content_id=content_id, actual_cost_krw=result.cost_krw,
        )
    except Exception as e:
        logger.warning(f"Moderation ai_log write failed (non-critical): {e}")


def nsfw_unfiltered(db, uid: str) -> bool:
    """사용자가 NSFW 필터를 해제했는가(성인 인증 + 설정 켬). 해제한 사람의 생성·입력은
    모더레이션(안전 호출)을 부르지 않는다 — 본인이 고른 경험이고, 모델 자체 안전
    설정은 그대로 남는다."""
    data = db.collection("users").document(uid).get().to_dict() or {}
    return bool(data.get("is_adult_verified")) and bool(data.get("nsfw_enabled"))


async def check_text(
    db, uid: str, surface: str, text: str,
    is_adult: bool = False, content_id: str | None = None,
) -> ModerationResult:
    """판정 + 로그 기록. 차단 여부에 따른 동작(거부/제재)은 호출부 책임."""
    result = await moderate(text, surface, is_adult=is_adult)
    _log_result(db, uid, surface, text, result, content_id=content_id)
    return result


async def review_chat_message(
    db, uid: str, instance_id: str, message_id: str, text: str,
) -> None:
    """채팅/DM 비동기 사후 판정 — 유해 시 메시지 마스킹 + 제재 신호 누적.

    쓰기 지연을 만들지 않도록 저장 후 fire-and-forget로 호출된다.
    판정 실패(error)는 fail-open — 메시지를 건드리지 않는다.
    """
    try:
        result = await check_text(db, uid, "chat", text)
        if result.allowed or result.error:
            return
        db.collection("multiInstances").document(instance_id) \
            .collection("messages").document(message_id).update({
                "content": MASKED_MESSAGE,
                "moderated": True,
            })
        from app.shared.report_service import record_safety_ban
        record_safety_ban(db, uid)
        logger.info(
            f"Chat message masked by moderation: uid={uid}, "
            f"instance={instance_id}, msg={message_id}, categories={result.categories}"
        )
    except Exception as e:
        logger.error(f"Chat moderation review failed (msg untouched): {e}")
