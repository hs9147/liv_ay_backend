from pydantic import BaseModel, EmailStr, Field
from typing import Optional
from datetime import datetime
from enum import Enum


class SubscriptionPlan(str, Enum):
    FREE = "free"
    PRO = "pro"

class CreatorGrade(str, Enum):
    PLAYER = "player"
    CREATOR = "creator"
    PRO_CREATOR = "pro_creator"

class CreditWallet(BaseModel):
    """크레딧 지갑 - Firestore users/{uid}/credits"""
    coin: int = 0                    # 일반 코인 (유효기간 있음)
    gem: int = 0                     # 보석 (영구)
    ad_no_expiry: Optional[datetime] = None  # 광고 끄기 만료 시각

class Subscription(BaseModel):
    """구독 정보"""
    plan: SubscriptionPlan = SubscriptionPlan.FREE
    started_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    next_gem_grant: Optional[datetime] = None  # 다음 보석 충전일

class CreatorGradeInfo(BaseModel):
    """Creator 등급 정보"""
    grade: CreatorGrade = CreatorGrade.PLAYER
    updated_at: Optional[datetime] = None

class RewardFlags(BaseModel):
    """보상 수령 여부 플래그"""
    phone_verified: bool = False         # 전화번호 인증 50코인
    first_content_posted: bool = False   # 첫 콘텐츠 게시 100코인
    has_achieved_90_score: bool = False  # 흥행 기대치 90점 이상 200코인 수령 여부


class DailyStatus(BaseModel):
    """매일 초기화되는 상태"""
    last_daily_coin: Optional[datetime] = None   # 마지막 일일코인 수령
    ad_watch_count: int = 0                       # 오늘 광고 시청 횟수
    last_ad_watch_date: Optional[str] = None      # YYYY-MM-DD
    total_attendance_days: int = 0                # 누적 출석 일수
    play_turns: int = 0                           # 오늘 플레이한 턴 수 (플레이 미션 진행도)
    play_date: Optional[str] = None               # play_turns 기준 날짜 YYYY-MM-DD
    last_play_mission_date: Optional[str] = None  # 플레이 미션 보상 수령 날짜 YYYY-MM-DD


class UserProfile(BaseModel):
    """Firestore users/{uid} 문서 전체 스키마"""
    uid: str
    email: Optional[str] = None
    nickname: Optional[str] = None
    phone_number: Optional[str] = None
    device_id: Optional[str] = None

    credits: CreditWallet = Field(default_factory=CreditWallet)
    subscription: Subscription = Field(default_factory=Subscription)
    creator_grade: CreatorGradeInfo = Field(default_factory=CreatorGradeInfo)
    reward_flags: RewardFlags = Field(default_factory=RewardFlags)
    daily_status: DailyStatus = Field(default_factory=DailyStatus)
    # 튜토리얼(첫 사용) 미션 상태 — {mission_id}: 완료, {mission_id}_claimed: 수령
    tutorial_status: dict = Field(default_factory=dict)

    is_admin: bool = False
    is_adult_verified: bool = False      # 성인 인증 여부

    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    # 탈퇴 관련
    withdraw_requested_at: Optional[datetime] = None   # 탈퇴 요청 시각
    is_withdrawn: bool = False


class UserCreateRequest(BaseModel):
    """회원가입 시 클라이언트가 전달하는 추가 정보"""
    nickname: str = Field(..., min_length=2, max_length=20)
    device_id: Optional[str] = None


class UserPublic(BaseModel):
    """외부에 노출되는 유저 정보 (민감정보 제외)"""
    uid: str
    nickname: Optional[str]
    subscription_plan: SubscriptionPlan
    creator_grade: CreatorGradeInfo
    coin: int
    gem: int
    is_adult_verified: bool
    ad_no_expiry: Optional[datetime] = None
    last_attendance_at: Optional[datetime] = None
    has_achieved_90_score: bool = False
