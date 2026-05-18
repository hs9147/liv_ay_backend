from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from enum import Enum, IntEnum


# ── Enum ──────────────────────────────────────────────

class EventPriority(IntEnum):
    긴급 = 0   # 스토리 핵심 사건
    메인 = 1   # 주요 사건
    서브 = 2   # 보조 사건
    일상 = 3   # 배경/일상 사건


class EventStage(IntEnum):
    미발생 = 0
    도입 = 1
    전개 = 2
    위기 = 3
    절정 = 4
    결론 = 5
    종료 = 6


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
    UNKNOWN = "unknown"


# ── 오디오 ───────────────────────────────────────────

class VoiceTone(str, Enum):
    활발 = "활발"
    냉정 = "냉정"
    다정 = "다정"
    병약 = "병약"
    차분 = "차분"
    거침 = "거침"
    고상 = "고상"
    신비 = "신비"


class AgeGroup(str, Enum):
    소년 = "소년"
    청년 = "청년"
    성인 = "성인"
    노인 = "노인"


class EmotionVoice(BaseModel):
    """감정별 음성 변주 (희/노/애/락)."""
    pitch_offset: float = Field(default=0.0, ge=-3.0, le=3.0)
    speed:        float = Field(default=1.0,  ge=0.85, le=1.15)


class VoiceProfile(BaseModel):
    tone:             VoiceTone   = VoiceTone.활발
    age_group:        AgeGroup    = AgeGroup.성인
    pitch:            float       = Field(default=0.0, ge=-3.0, le=3.0)
    speed:            float       = Field(default=1.0, ge=0.85, le=1.15)
    emotion_variants: dict[str, EmotionVoice] = Field(default_factory=dict)
    # keys: 희 | 노 | 애 | 락


class AudioTrack(BaseModel):
    url:             str
    catalog_item_id: Optional[str] = None


class AudioSettings(BaseModel):
    theme_bgm:     Optional[AudioTrack] = None
    situation_bgm: dict[str, AudioTrack] = Field(default_factory=dict)  # opening|develop|crisis|ending
    event_bgm:     dict[str, AudioTrack] = Field(default_factory=dict)  # event_id → track
    character_bgm: dict[str, dict[str, AudioTrack]] = Field(default_factory=dict)  # char_id → emotion → track
    sfx_overrides: dict[str, AudioTrack] = Field(default_factory=dict)  # sfx_event → override


# ── 캐릭터 ───────────────────────────────────────────

class CharacterStatic(BaseModel):
    """캐릭터 고정정보: 이름, 나이, 성격, 말투, 종족, 외모(얼굴, 체형, 피부톤, 분위기), 기본 이미지"""
    name: str
    gender: Gender
    age: Optional[int] = None
    height: Optional[int] = None
    weight: Optional[int] = None
    base_image_url: Optional[str] = None
    race: str = "human"
    personality: str = ""
    hidden: str = ""
    forbidden: str = ""
    appearance: str = ""
    face: str = ""
    body_type: str = ""
    skin_tone: str = ""
    atmosphere: str = ""
    speech_style: str = ""
    voice_profile: Optional["VoiceProfile"] = None


class CharacterBehavioral(BaseModel):
    """캐릭터 행동정보: 배경, 목표, 계획, 할일, 가치관, 제한, 욕망, 트라우마"""
    background: str = ""
    goals: str = ""
    plans: str = ""
    tasks: str = ""
    values: str = ""
    restrictions: str = ""
    desires: str = ""
    trauma: str = ""


class CharacterDynamic(BaseModel):
    """캐릭터 변경정보: 위치, 외관, 감정(희노애락 0-100), 정신(스트레스·광기·무기력 0-100), 신체(체력·피로·부상)"""
    region: str = ""
    place: str = ""
    outfit: str = ""
    hair: str = ""
    joy: int = Field(default=50, ge=0, le=100)
    anger: int = Field(default=0, ge=0, le=100)
    sadness: int = Field(default=0, ge=0, le=100)
    pleasure: int = Field(default=50, ge=0, le=100)
    stress: int = Field(default=0, ge=0, le=100)
    madness: int = Field(default=0, ge=0, le=100)
    lethargy: int = Field(default=0, ge=0, le=100)
    stamina: int = Field(default=100, ge=0, le=100)
    fatigue: int = Field(default=0, ge=0, le=100)
    injury: int = Field(default=0, ge=0, le=100)


class Character(BaseModel):
    character_id: str
    static: CharacterStatic
    behavioral: CharacterBehavioral
    dynamic: CharacterDynamic
    relationships: dict = Field(default_factory=dict)
    is_protagonist: bool = False


# ── 인물관계 ──────────────────────────────────────────────

class CharacterRelationship(BaseModel):
    char_a: str
    char_b: str
    affection: int = Field(default=50, ge=0, le=100)   # 호의 (0-100)
    hostility: int = Field(default=0, ge=0, le=100)    # 악의 (0-100)
    trust: int = Field(default=0, ge=0, le=100)        # 신뢰 (0-100)
    fear: int = Field(default=0, ge=0, le=100)         # 두려움 (0-100)


# ── 사건 ────────────────────────────────────────────────────

class Event(BaseModel):
    event_id: str
    name: str
    description: str
    trigger_hint: str = ""
    priority: EventPriority = Field(default=EventPriority.메인)  # 0=긴급, 1=메인, 2=서브, 3=일상
    required_characters: list[str] = Field(default_factory=list)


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
    characters: list[Character] = Field(default_factory=list)
    character_ids: list[str] = Field(default_factory=list)
    background: Optional[Background] = None
    character_relationships: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    eval_detail: Optional[EvalScore] = None
    revenue_rate: int = 5
    viral_reward_granted: bool = False
    total_coin_consumed: int = 0
    total_revenue_coin: int = 0
    audio_settings: "AudioSettings" = Field(default_factory=lambda: AudioSettings())
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ── Request / Response ────────────────────────────────────────────────

class CharacterCreateRequest(BaseModel):
    static: CharacterStatic
    behavioral: CharacterBehavioral = Field(default_factory=CharacterBehavioral)
    dynamic: CharacterDynamic = Field(default_factory=CharacterDynamic)
    relationships: dict = Field(default_factory=dict)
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
    context: str = Field(..., min_length=100, max_length=100_000)
    max_characters: int = Field(default=3, ge=1, le=10)
    max_events: int = Field(default=9, ge=1, le=100)


class AudioRecommendation(BaseModel):
    """AI 추출 시 추천된 오디오/UI 상점 아이템."""
    theme_bgm_item_id: Optional[str] = None     # BGM 세트 shop item_id
    sfx_set_item_id: Optional[str] = None        # 효과음 세트
    ui_set_item_id: Optional[str] = None         # UI 세트
    character_voices: dict[str, str] = {}        # char_name → tone (energetic|cold|frail)
    mood_keywords: list[str] = []                # 장르/분위기 키워드


class ContentStructureExtractResponse(BaseModel):
    characters: list[CharacterCreateRequest] = Field(default_factory=list)
    character_relationships: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    audio_recommendations: AudioRecommendation = Field(default_factory=AudioRecommendation)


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
