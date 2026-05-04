from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from enum import Enum


# ── Enum ─────────────────────────────────────────────────

class Era(str, Enum):
    ANCIENT = "ancient"
    MEDIEVAL = "medieval"
    MODERN = "modern"
    CONTEMPORARY = "contemporary"
    NEAR_FUTURE = "near_future"
    FUTURE = "future"
    ERA_80S = "80s"
    ERA_90S = "90s"
    CHINA_THREE_KINGDOMS = "china_three_kingdoms"
    KOREA_THREE_KINGDOMS = "korea_three_kingdoms"


class TimeOfDay(str, Enum):
    DAWN = "dawn"
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"
    MIDNIGHT = "midnight"


class SpecialSetting(str, Enum):
    MAGIC = "magic"
    FANTASY = "fantasy"
    APOCALYPSE = "apocalypse"
    REAL_HISTORY = "real_history"
    NONE = "none"


class Gender(str, Enum):
    MALE = "male"
    FEMALE = "female"
    OTHER = "other"


# ── 캐릭터 ───────────────────────────────────────────────

class CharacterExternal(BaseModel):
    """공개 정보 — contents_public에 저장"""
    name: str
    gender: Gender
    age: Optional[int] = None
    height: Optional[int] = None   # cm
    weight: Optional[int] = None   # kg


class CharacterInternal(BaseModel):
    """
    AI 컨텍스트용 — contents_private에만 저장
    유저에게 절대 노출되지 않음 (Firestore private 컬렉션, API 응답 제외)
    """
    # ── 고정 속성 (게임 내 불변) ─────────────────────────
    race: str = "human"              # 종족 (human/elf/dwarf/vampire 등 자유 입력)
    personality: str = ""            # 성격 (예: "냉정하지만 내면은 따뜻함, 자존심 강함")
    hidden: str = ""                 # 비밀 (예: "사실 왕의 서자이며 복수를 꿈꾼다")
    appearance: str = ""             # 외모 묘사
    body_type: str = ""              # 체형

    # ── 변경 가능 속성 (게임 진행 중 변화) ───────────────
    hair: str = ""                   # 헤어 스타일
    outfit: str = ""                 # 의상
    mood: str = "neutral"            # 현재 기분
    physical_condition: str = "healthy"  # 몸 상태

    # ── 관계 및 이미지 ────────────────────────────────────
    relationships: dict = Field(default_factory=dict)  # {캐릭터명: 관계설명}
    base_image_url: Optional[str] = None


class Character(BaseModel):
    character_id: str
    external: CharacterExternal
    internal: CharacterInternal
    is_protagonist: bool = False


# ── 배경 ─────────────────────────────────────────────────

class Background(BaseModel):
    era: Era
    time_of_day: TimeOfDay
    special: SpecialSetting = SpecialSetting.NONE
    description: str
    image_url: Optional[str] = None


# ── 흥행 기대치 평가 ──────────────────────────────────────

class EvalScore(BaseModel):
    """AI 평가 결과 — contents_private에 저장"""
    total: int = 0
    originality: int = 0       # 독창성 25점
    immersion: int = 0         # 몰입도 25점
    character_appeal: int = 0  # 캐릭터 매력 25점
    interactivity: int = 0     # 상호작용성 25점
    evaluated_at: Optional[datetime] = None
    next_eval_allowed_at: Optional[datetime] = None  # 재평가 가능 시각 (1시간 후)


# ── Firestore 문서 스키마 ─────────────────────────────────

class ContentPublic(BaseModel):
    """
    Firestore contents_public/{contentId}
    Flutter SDK 직접 읽기 허용 — 가벼운 목록용 필드만 포함
    """
    content_id: str
    author_uid: str
    title: str
    synopsis: str
    thumbnail_url: Optional[str] = None

    eval_score: int = 0            # total만 (상세 점수 제외)
    avg_rating: float = 0.0        # 별점 평균 (0.0~5.0)
    rating_count: int = 0          # 평가 건수
    play_count: int = 0
    unique_user_count: int = 0     # 고유 유저 플레이 수

    is_published: bool = False
    is_adult: bool = False
    is_hidden: bool = False

    # 홈화면 노출
    is_featured: bool = False          # 오늘의 기대작 (90점+, 24시간)
    featured_until: Optional[datetime] = None
    is_trending: bool = False          # 최신 인기작 (최대 7일)
    trending_until: Optional[datetime] = None

    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ContentPrivate(BaseModel):
    """
    Firestore contents_private/{contentId}
    백엔드 Admin SDK만 접근 — AI 프롬프트, 내부 설정 포함
    """
    content_id: str
    author_uid: str

    context: str                   # 세계관 전체 (AI Layer1 프롬프트)
    characters_external: list[CharacterExternal] = Field(default_factory=list)
    characters_internal: list[CharacterInternal] = Field(default_factory=list)
    character_ids: list[str] = Field(default_factory=list)
    background: Optional[Background] = None

    eval_detail: Optional[EvalScore] = None    # 상세 평가 점수
    revenue_rate: int = 5                      # 기본 5%, 순위에 따라 자동 변경
    viral_reward_granted: bool = False         # 200코인 지급 여부

    # 정산 관련
    total_coin_consumed: int = 0
    total_revenue_coin: int = 0

    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ── Request / Response ────────────────────────────────────

class CharacterCreateRequest(BaseModel):
    external: CharacterExternal
    internal: CharacterInternal
    is_protagonist: bool = False


class BackgroundCreateRequest(BaseModel):
    era: Era
    time_of_day: TimeOfDay
    special: SpecialSetting = SpecialSetting.NONE
    description: str


class ContentCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)
    synopsis: str = Field(..., min_length=10, max_length=500)
    context: str = Field(..., min_length=50)
    characters: list[CharacterCreateRequest] = Field(..., min_length=1)
    background: BackgroundCreateRequest
    is_adult: bool = False


class ContentUpdateRequest(BaseModel):
    """퍼블리시 전에만 수정 가능"""
    title: Optional[str] = None
    synopsis: Optional[str] = None
    context: Optional[str] = None
    is_adult: Optional[bool] = None


class ContentSummary(BaseModel):
    """목록 API 응답용"""
    content_id: str
    author_uid: str
    title: str
    synopsis: str
    thumbnail_url: Optional[str]
    eval_score: int
    avg_rating: float
    rating_count: int
    is_adult: bool
    is_featured: bool
    is_trending: bool
    play_count: int
    created_at: Optional[datetime]


class ContentDetail(BaseModel):
    """게임 시작용 상세 응답 (private 데이터 포함, API 경유)"""
    content_id: str
    author_uid: str
    title: str
    synopsis: str
    context: str
    characters: list[Character]
    background: Optional[Background]
    is_adult: bool
    avg_rating: float
    rating_count: int


class EvalResponse(BaseModel):
    """흥행 기대치 평가 결과 응답"""
    total: int
    originality: int
    immersion: int
    character_appeal: int
    interactivity: int
    is_published: bool
    is_featured: bool
    next_eval_allowed_at: Optional[datetime]
    message: str


class RatingRequest(BaseModel):
    content_id: str
    score: int = Field(..., ge=1, le=5)


class ReportRequest(BaseModel):
    reason: str = Field(..., description="copyright / inappropriate / spam")
    description: str = Field(..., min_length=10, max_length=500)
