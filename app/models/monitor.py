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

# ── 유저별 일일 한도 ──────────────────────────────────────
USER_DAILY_LIMIT = {
    RequestType.GAME_NEXT:    1000,   # 하루 100회, 테스트 1000회
    RequestType.IMAGE_GEN:    200,    # 하루 20회
    RequestType.CONTENT_EVAL: 10,    # 하루 10회
    RequestType.CONTENT_EXTRACT: 30,  # 하루 30회
    RequestType.CHAT:         500,    # 하루 50회
}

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
