from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from enum import Enum


# ── Enum ──────────────────────────────────────────────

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


# ── 캐릭터 ───────────────────────────────────────────

class CharacterStatic(BaseModel):
    """ 캐릭터 고정정보: 이름, 나이, 성격, 말투, 종족, 외모(얼굴, 체형, 피부톤, 분위기), 기본 이미지"""
    name: str
    gender: Gender
    age: Optional[int] = None
    height: Optional[int] = None
    weight: Optional[int] = None
    base_image_url: Optional[str] = None
    race: str = "human"
    personality: str = ""
    hidden: str = ""             # 비밀 (AI만 인지)
    forbidden: str = ""          # 절대금지 행동/발언 (AI 엄수)
    appearance: str = ""
    body_type: str = ""
    speech_style: str = ""       # 말투

class CharacterVariable(BaseModel):
    """ 캐릭터 변경정보: 위치(지역, 장소), 외관(의상, 헤어), 감정(희, 노, 애, 락) 0-100, 정신(스트레스-평온, 광기-이성, 무기력-의지) 0-100, 신체(체력, 피로, 부상) 상태"""
    # ── 고정 속성 ───────────────────────────────────
    purpose: str = ""            # 목적 (현재 상태 초기값)
    values: str = ""             # 가치관 (현재 상태 초기값)

    # ── 변경 가능 속성 ───────────────────────────────
    hair: str = ""
    outfit: str = ""
    mood: str = "neutral"
    physical_condition: str = "healthy"

class CharacterAction(BaseModel):
    """ - 캐릭터 행동정보: 배경, 목적, 계획, 할일, 가치관, 금지, 욕망, 트라우마"""


class Character(BaseModel):
    character_id: str
    static: CharacterStatic
    variable: CharacterVariable
    action : CharacterAction
    relationships: dict = Field(default_factory=dict)  # {캐릭터명: 관계설명}
    is_protagonist: bool = False


# ── 인물관계 ──────────────────────────────────────────────

class CharacterRelationship(BaseModel):
    char_a: str
    char_b: str
    favor: int = Field(default=50, ge=0, le=100)      # 호의 (0-100)
    hostility: int = Field(default=0, ge=0, le=100)   # 악의 (0-100)
    credity: int = Field(default=0, ge=0, le=100)     # 신뢰 (0-100)
    fear: int = Field(default=0, ge=0, le=100)        # 두려움 (0-100)


# ── 사건 ────────────────────────────────────────────────────

class Event(BaseModel):
    event_id: str
    name: str
    description: str
    trigger: state              # 사건 발생 조건, 콘텐츠 RAG의 Key
    progress_max: int = 3       # 진행 단계 수 (0 ~ progress_max)
    flag: bool = False          # 사건 발생 여부 (게임 진행 중 변경)
    result: str = ""            # 사건 결과 (게임 진행 중 변경)
    simularity: float = 0.0     # 원작 일치율


# ── 배경 ─────────────────────────────────────────────────────

class Background(BaseModel):
    era: Era
    time_of_day: TimeOfDay
    special: SpecialSetting = SpecialSetting.NONE
    description: str
    image_url: Optional[str] = None


# ── 흥행 기대치 평가 ──────────────────────────────────────────

class EvalScore(BaseModel):
    """AI 평가 결과 — contents_private에 저장"""
    total: int = 0
    originality: int = 0
    immersion: int = 0
    character_appeal: int = 0
    interactivity: int = 0
    evaluated_at: Optional[datetime] = None
    next_eval_allowed_at: Optional[datetime] = None


# ── Firestore 문서 스키마 ────────────────────────────────────────────

class ContentPublic(BaseModel):
    content_id: str
    author_uid: str
    title: str
    synopsis: str
    thumbnail_url: Optional[str] = None
    eval_score: int = 0
    avg_rating: float = 0.0
    rating_count: int = 0
    play_count: int = 0
    unique_user_count: int = 0
    is_published: bool = False
    is_adult: bool = False
    is_hidden: bool = False
    is_featured: bool = False
    featured_until: Optional[datetime] = None
    is_trending: bool = False
    trending_until: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ContentPrivate(BaseModel):
    content_id: str
    author_uid: str
    context: str
    characters_external: list[CharacterExternal] = Field(default_factory=list)
    characters_internal: list[CharacterInternal] = Field(default_factory=list)
    character_ids: list[str] = Field(default_factory=list)
    background: Optional[Background] = None
    character_relationships: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    eval_detail: Optional[EvalScore] = None
    revenue_rate: int = 5
    viral_reward_granted: bool = False
    total_coin_consumed: int = 0
    total_revenue_coin: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ── Request / Response ────────────────────────────────────────────────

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
    character_relationships: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)


class ContentStructureExtractRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=45)
    synopsis: Optional[str] = Field(default=None, max_length=200)
    context: str = Field(..., min_length=100, max_length=10000)
    max_characters: int = Field(default=5, ge=1, le=5)
    max_events: int = Field(default=8, ge=1, le=12)


class ContentStructureExtractResponse(BaseModel):
    characters: list[CharacterCreateRequest] = Field(default_factory=list)
    character_relationships: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ContentUpdateRequest(BaseModel):
    """퍼블리시 전에만 수정 가능"""
    title: Optional[str] = None
    synopsis: Optional[str] = None
    context: Optional[str] = None
    is_adult: Optional[bool] = None
    characters: Optional[list[CharacterCreateRequest]] = None
    background: Optional[BackgroundCreateRequest] = None
    character_relationships: Optional[list[CharacterRelationship]] = None
    events: Optional[list[Event]] = None


class ContentSummary(BaseModel):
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
    """게임 시작용 상세 응답"""
    content_id: str
    author_uid: str
    title: str
    synopsis: str
    context: str
    characters: list[Character]
    background: Optional[Background]
    character_relationships: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    is_adult: bool
    avg_rating: float
    rating_count: int


class EvalResponse(BaseModel):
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
