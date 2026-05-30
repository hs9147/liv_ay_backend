from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from enum import Enum


class RequestType(str, Enum):
    GAME_NEXT    = "game_next"     # AI 대화 생성
    IMAGE_GEN    = "image_gen"     # 이미지 생성
    CONTENT_EVAL = "content_eval"  # 흥행 기대치 평가
    CONTENT_EXTRACT = "content_extract"  # 창작 구조 추출
    CHAT         = "chat"          # 1:1 캐릭터 채팅


# ── 비용 추정 (운영 시 조정) ──────────────────────────────
# Vertex AI Gemini 1.5 Pro: 입력 $0.00125/1K tokens, 출력 $0.005/1K tokens
# 장면 생성 평균 토큰: 입력 2000 + 출력 500 ≈ $0.005/회 ≈ 7원
# 이미지 생성 Replicate: $0.0023/run ≈ 3.3원
COST_KRW = {
    RequestType.GAME_NEXT:    7.0,
    RequestType.IMAGE_GEN:    3.3,
    RequestType.CONTENT_EVAL: 5.0,
    RequestType.CONTENT_EXTRACT: 5.0,
    RequestType.CHAT:         4.0,
}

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
        RequestType.CONTENT_EVAL:     20,
        RequestType.CONTENT_EXTRACT:  20,
        RequestType.CHAT:            100,
    },
    "creator": {
        RequestType.GAME_NEXT:       200,
        RequestType.IMAGE_GEN:        50,
        RequestType.CONTENT_EVAL:     50,
        RequestType.CONTENT_EXTRACT:  50,
        RequestType.CHAT:            200,
    },
    "pro_user": {
        RequestType.GAME_NEXT:      1000,
        RequestType.IMAGE_GEN:       200,
        RequestType.CONTENT_EVAL:     20,
        RequestType.CONTENT_EXTRACT:  20,
        RequestType.CHAT:           1000,
    },
    "pro_creator": {
        RequestType.GAME_NEXT:      1000,
        RequestType.IMAGE_GEN:       200,
        RequestType.CONTENT_EVAL:    200,
        RequestType.CONTENT_EXTRACT: 200,
        RequestType.CHAT:           1000,
    },
}


def get_user_tier(subscription_plan: str, creator_grade: str) -> str:
    """creator_grade와 subscription_plan은 독립적.
    pro_creator: creator_grade=pro_creator (plan 무관)
    creator: creator_grade=creator (plan 무관, 기본 free)
    pro_user: plan=pro + creator_grade=player
    user: 그 외
    """
    if creator_grade == "pro_creator":
        return "pro_creator"
    if creator_grade == "creator":
        return "creator"
    if subscription_plan == "pro":
        return "pro_user"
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
    content_eval_count: int = 0
    content_extract_count: int = 0
    chat_count: int = 0


class ServerBudget(BaseModel):
    """Firestore server_budget/{date}"""
    date: str
    total_cost_krw: float = 0.0
    is_blocked: bool = False     # 예산 초과 시 True → AI 요청 차단
