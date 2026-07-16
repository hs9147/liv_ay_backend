from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from enum import Enum


class RequestType(str, Enum):
    GAME_NEXT    = "game_next"     # AI 대화 생성
    IMAGE_GEN    = "image_gen"     # 이미지 생성 (캐릭터/클로즈업/표지/장면)
    SCENE_VIDEO_GEN = "scene_video_gen"  # 장면 비디오 생성 (img2vid)
    BGM_GEN      = "bgm_gen"       # BGM 생성 (lyria)
    CONTENT_EVAL = "content_eval"  # 흥행 기대치 평가
    CONTENT_EXTRACT = "content_extract"  # 창작 구조 추출
    EPISODE_GENERATE = "episode_generate"  # 에피소드 생성
    WHATIF = "whatif"              # What if / 속편 작성
    CHAT         = "chat"          # 1:1 캐릭터 채팅
    TTS          = "tts"           # TTS 합성
    MODERATION   = "moderation"    # 유저 입력 유해성 판정


# ── 비용 추정 (실비용 없을 때 fallback) ──────────────────────
# 이미지($0.05)·비디오($0.5)·BGM($0.08)은 토큰 기반이 아니라 공급자 단가 실측값이며
# is_estimated=True로 로깅된다(요금 변동 시 갱신).
COST_KRW = {
    RequestType.GAME_NEXT:    7.0,
    RequestType.IMAGE_GEN:    75.0,      # 실측 $0.05 x 1500원/$
    RequestType.SCENE_VIDEO_GEN: 750.0,  # 실측 $0.5 x 1500원/$ (Kling/veo 등)
    RequestType.BGM_GEN:      120.0,     # lyria — 실측 $0.08 x 1500원/$
    RequestType.CONTENT_EVAL: 5.0,
    RequestType.CONTENT_EXTRACT: 5.0,
    RequestType.EPISODE_GENERATE: 5.0,
    RequestType.WHATIF: 5.0,
    RequestType.CHAT:         4.0,
    RequestType.TTS:         15.0,
    RequestType.MODERATION:   0.1,       # 짧은 분류 호출 — 실비용은 usage 기반으로 대체됨
}

# ── Gemini 토큰 단가 (USD → KRW, 환율 1500원 기준) ─────────
# Gemini 2.5 Flash: 입력 $0.15/1M, 출력 $0.60/1M (thinking $3.50/1M)
GEMINI_INPUT_KRW_PER_TOKEN  = 0.15 / 1_000_000 * 1500   # ≈ 0.000225
GEMINI_OUTPUT_KRW_PER_TOKEN = 0.60 / 1_000_000 * 1500   # ≈ 0.0009

# ── gpt-oss (Vertex AI MaaS) 토큰 단가 — gpt-oss-120b-maas 기준, 공급자별 표기 편차 있어 참고용 ──
GPT_OSS_INPUT_KRW_PER_TOKEN  = 0.15 / 1_000_000 * 1500   # ≈ 0.000225
GPT_OSS_OUTPUT_KRW_PER_TOKEN = 0.60 / 1_000_000 * 1500   # ≈ 0.0009

# ── TTS 단가 ────────────────────────────────────────────────
# $0.1 / 1000자, 환율 1500원
TTS_KRW_PER_CHAR = 0.1 / 1000 * 1500   # ≈ 0.15


def gemini_cost_krw(usage_metadata) -> float:
    """google-genai 응답의 usage_metadata → KRW 실비용. 없으면 0."""
    if not usage_metadata:
        return 0.0
    input_tokens = getattr(usage_metadata, "prompt_token_count", 0) or 0
    output_tokens = getattr(usage_metadata, "candidates_token_count", 0) or 0
    return (
        input_tokens * GEMINI_INPUT_KRW_PER_TOKEN
        + output_tokens * GEMINI_OUTPUT_KRW_PER_TOKEN
    )

# ── 등급별 일일 한도 ──────────────────────────────────────
# 등급 결정: subscription.plan + creator_grade.grade
#   user        : plan=free,  grade=player
#   creator     : plan=free,  grade=creator
#   pro_user    : plan=pro,   grade=player|creator
#   pro_creator : plan=pro,   grade=pro_creator
TIER_DAILY_LIMITS: dict[str, dict] = {
    "user": {
        RequestType.GAME_NEXT:       100,
        RequestType.IMAGE_GEN:        20,
        RequestType.SCENE_VIDEO_GEN:  20,
        RequestType.BGM_GEN:          20,
        RequestType.CONTENT_EVAL:     20,
        RequestType.CONTENT_EXTRACT:  20,
        RequestType.EPISODE_GENERATE: 20,
        RequestType.WHATIF:           20,
        RequestType.CHAT:            100,
        RequestType.TTS:             100,
        RequestType.MODERATION:     2000,
    },
    "creator": {
        RequestType.GAME_NEXT:       200,
        RequestType.IMAGE_GEN:        50,
        RequestType.SCENE_VIDEO_GEN:  50,
        RequestType.BGM_GEN:          50,
        RequestType.CONTENT_EVAL:     50,
        RequestType.CONTENT_EXTRACT:  50,
        RequestType.EPISODE_GENERATE: 50,
        RequestType.WHATIF:           50,
        RequestType.CHAT:            200,
        RequestType.TTS:             200,
        RequestType.MODERATION:     2000,
    },
    "pro_user": {
        RequestType.GAME_NEXT:      1000,
        RequestType.IMAGE_GEN:       200,
        RequestType.SCENE_VIDEO_GEN: 100,
        RequestType.BGM_GEN:         100,
        RequestType.CONTENT_EVAL:     20,
        RequestType.CONTENT_EXTRACT:  20,
        RequestType.EPISODE_GENERATE: 20,
        RequestType.WHATIF:           20,
        RequestType.CHAT:           1000,
        RequestType.TTS:            1000,
        RequestType.MODERATION:     5000,
    },
    "pro_creator": {
        RequestType.GAME_NEXT:      1000,
        RequestType.IMAGE_GEN:       200,
        RequestType.SCENE_VIDEO_GEN: 100,
        RequestType.BGM_GEN:         100,
        RequestType.CONTENT_EVAL:    200,
        RequestType.CONTENT_EXTRACT: 200,
        RequestType.EPISODE_GENERATE: 200,
        RequestType.WHATIF:          200,
        RequestType.CHAT:           1000,
        RequestType.TTS:            1000,
        RequestType.MODERATION:     5000,
    },
}


def get_user_tier(subscription_plan: str, creator_grade: str) -> str:
    """
    pro_creator: grade=pro_creator (plan 무관)
    pro_user: plan=pro (grade가 pro_creator가 아닌 경우, creator 포함)
    creator: grade=creator + plan=free
    user: 그 외
    """
    if creator_grade == "pro_creator":
        return "pro_creator"
    if subscription_plan == "pro":
        return "pro_user"
    if creator_grade == "creator":
        return "creator"
    return "user"


def get_tier_limits(subscription_plan: str, creator_grade: str) -> dict:
    tier = get_user_tier(subscription_plan, creator_grade)
    return TIER_DAILY_LIMITS[tier]


# ── 서버 전체 일일 예산 캡 ────────────────────────────────
SERVER_DAILY_BUDGET_KRW = 50_000   # 5만원


class AiRequestLog(BaseModel):
    """Firestore ai_logs/{logId} — 간단 로그"""
    log_id: str
    uid: str
    request_type: RequestType
    cost_krw: float
    content_id: Optional[str] = None
    success: bool = True
    created_at: datetime


class DailyUsage(BaseModel):
    """Firestore daily_usage/{date}/users/{uid}"""
    uid: str
    date: str                    # YYYY-MM-DD
    game_next_count: int = 0
    image_gen_count: int = 0
    scene_video_gen_count: int = 0
    bgm_gen_count: int = 0
    content_eval_count: int = 0
    content_extract_count: int = 0
    episode_generate_count: int = 0
    whatif_count: int = 0
    chat_count: int = 0
    tts_count: int = 0
    moderation_count: int = 0


class ServerBudget(BaseModel):
    """Firestore server_budget/{date}"""
    date: str
    total_cost_krw: float = 0.0
    is_blocked: bool = False     # 예산 초과 시 True → AI 요청 차단
