from pydantic import BaseModel, Field, model_validator
from typing import Optional
from datetime import datetime
from enum import Enum, IntEnum


# ── Enum ─────────────────────────────────────────────────────

class EventPriority(IntEnum):
    긴급 = 0   # 최우선 발생 사건
    메인 = 1   # 스토리 핵심 사건
    서브 = 2   # 보조 사건
    일상 = 3   # 배경/일상 사건


class EventStage(IntEnum):
    미발생 = 0
    도입 = 1
    전개 = 2
    위기 = 3
    절정 = 4
    결말 = 5
    종료 = 6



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


class RequiredCharsCondition(str, Enum):
    AND = "and"   # 필수 캐릭터 전원 등장 시 발생
    OR = "or"     # 필수 캐릭터 중 1명 이상 등장 시 발생


# ── 사건 발생조건 ────────────────────────────────────────────────

class TriggerEventStage(BaseModel):
    """다른 사건이 특정 단계 범위에 있어야 하는 조건 (서버 사이드 판단)"""
    event_id: str
    event_name: str = ""
    min_stage: int = 0
    max_stage: int = 6


class TriggerEventResult(BaseModel):
    """다른 사건의 진행결과 조건 (AI RAG 가중치용, trigger_hint 대체)"""
    event_id: str
    event_name: str = ""
    stage: int = 0
    result: str = ""


class TriggerCharacterState(BaseModel):
    """캐릭터 감정/에너지/장애 상태 조건 (서버 사이드 판단)"""
    character_name: str  # character_id (비어있으면 anyone 조건)
    stat: str  # joy|anger|sadness|pleasure|stamina|reason|will|injury|stress|fatigue
    min_value: Optional[int] = None
    max_value: Optional[int] = None


class TriggerCharacterRelation(BaseModel):
    """캐릭터 간 관계 조건 (서버 사이드 판단)"""
    char_a: str  # character_id (비어있으면 anyone 조건)
    char_b: str  # character_id (비어있으면 anyone 조건)
    relation: str  # 호의|악의|신뢰|두려움
    min_value: Optional[int] = None
    max_value: Optional[int] = None


class TriggerCharacterLocation(BaseModel):
    """캐릭터 위치 조건 (AI RAG 가중치용)"""
    character_name: str
    location_keyword: str


class EventTriggers(BaseModel):
    """사건 발생조건 구조체"""
    event_stages: list[TriggerEventStage] = Field(default_factory=list)       # 서버 판단
    event_results: list[TriggerEventResult] = Field(default_factory=list)     # AI 가중치
    character_states: list[TriggerCharacterState] = Field(default_factory=list)  # 서버 판단
    character_relations: list[TriggerCharacterRelation] = Field(default_factory=list)  # 서버 판단
    character_locations: list[TriggerCharacterLocation] = Field(default_factory=list)  # AI 가중치
    current_time: str = ""                                                     # AI 가중치
    required_characters: list[str] = Field(default_factory=list)              # 서버 판단, character_id
    forbidden_characters: list[str] = Field(default_factory=list)             # 서버 판단, character_id


class GameMode(str, Enum):
    SYNC = "sync"    # 동기식/턴제: 전원 입력 후 AI 일괄 처리
    ASYNC = "async"  # 비동기식/실시간: 제출 순서대로 즉시 처리


class ConflictResolution(str, Enum):
    HOST = "host"          # 호스트 결정: 호스트 제출 시 즉시 진행
    MAJORITY = "majority"  # 다수결: 전원 제출 후 최다 득표 선택 (동점 시 호스트 우선)
    FIRST = "first"        # 선착순: 첫 번째 제출이 즉시 확정


class TimeoutChange(str, Enum):
    NONE = "none"          # 없음: 턴 초과 시 변화 없음
    MINOR = "minor"        # 경미: 소폭 상태 변화
    MODERATE = "moderate"  # 일반: 중간 수준 상태 변화
    DRASTIC = "drastic"    # 급격: 큰 상태 변화


class CharacterSelection(str, Enum):
    PLAYER = "player"  # 플레이어가 선택
    RANDOM = "random"  # 랜덤 배정


class ContentStatus(str, Enum):
    DRAFT = "draft"          # 임시저장: 미완성 데이터 허용
    SAVED = "saved"          # 저장: 정식 콘텐츠 데이터 저장 완료
    REGISTERED = "registered"  # 작품등록: 비공개, 공개 전 상태
    PUBLISHED = "published"  # 작품공개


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
    고령 = "고령"


class CharacterAgeGroup(str, Enum):
    불명 = "불명"
    아동 = "아동"
    청소년 = "청소년"
    청년 = "청년"
    성인 = "성인"
    중년 = "중년"
    고령 = "고령"


class VoiceProfile(BaseModel):
    tone:  VoiceTone = VoiceTone.활발
    pitch: float     = Field(default=0.0, ge=-3.0, le=3.0)
    speed: float     = Field(default=1.0, ge=0.85, le=1.15)


class CharacterVoice(BaseModel):
    """AI 추출 시 생성되는 간략 음성 프로필 (pitch/speed 제외)."""
    tone: VoiceTone = VoiceTone.활발


class AudioTrack(BaseModel):
    url:             str
    catalog_item_id: Optional[str] = None


class AudioSettings(BaseModel):
    theme_bgm:     Optional[AudioTrack] = None
    event_bgm:     dict[str, AudioTrack] = Field(default_factory=dict)  # event_id → track
    character_bgm: dict[str, dict[str, AudioTrack]] = Field(default_factory=dict)  # char_id → 희|노|애|락 → track
    sfx_overrides: dict[str, AudioTrack] = Field(default_factory=dict)  # sfx_event → override


# ── 캐릭터 ───────────────────────────────────────────

class CharacterStatic(BaseModel):
    """캐릭터 고정정보: 이름, 나이, 성격, 말투, 종족, 외모(얼굴, 체형, 피부색, 분위기), 기본 이미지"""
    name: str
    name_i18n: dict[str, str] = Field(default_factory=dict)
    intro: str = ""         # 소개: 캐릭터를 소개하는 100자 이내 요약
    titles: list[str] = Field(default_factory=list)  # 호칭/별칭 목록 (정규화 시 추출)
    gender: Gender
    age: Optional[int] = None
    base_image_url: Optional[str] = None
    closeup_image_url: Optional[str] = None
    race: str = ""
    personality: str = ""
    job: str = ""           # 직업/역할
    secret: str = ""        # 게임 중 드러날 수 있는 비밀
    hidden: str = ""        # AI만 인지하는 내부 정보
    forbidden: str = ""
    appearance: str = ""
    face: str = ""
    body_type: str = ""
    skin_tone: str = ""
    atmosphere: str = ""
    speech_style: str = ""
    talent: str = ""
    age_group: CharacterAgeGroup = CharacterAgeGroup.불명
    voice_profile: Optional["VoiceProfile"] = None
    required_appearance: bool = False  # 멀티플레이: 등장 필수 여부
    is_playable: bool = True           # 멀티플레이: 플레이어 선택 가능 여부


class CharacterBehavioral(BaseModel):
    """캐릭터 행동정보: 배경, 목표, 계획, 할일, 가치관, 제한, 욕망, 능력, 트라우마"""
    background: str = ""
    goals: str = ""
    plans: str = ""
    tasks: str = ""
    values: str = ""
    restrictions: str = ""
    desires: str = ""
    abilities: str = ""
    trauma: str = ""


class Character(BaseModel):
    character_id: str
    static: CharacterStatic
    behavioral: CharacterBehavioral
    relationships: dict = Field(default_factory=dict)
    is_protagonist: bool = False


# ── 인물관계 ──────────────────────────────────────────────────────

class CharacterRelationship(BaseModel):
    char_a: str = ""          # 주체 이름
    char_b: str = ""          # 대상 이름 (순서 의미 있음)
    affection: int = Field(default=0, ge=0, le=100)
    hostility: int = Field(default=0, ge=0, le=100)
    trust: int = Field(default=0, ge=0, le=100)
    fear: int = Field(default=0, ge=0, le=100)


# ── 사건 ─────────────────────────────────────────────────────────

class Event(BaseModel):
    event_id: str
    name: str
    description: str
    triggers: EventTriggers = Field(default_factory=EventTriggers)
    priority: EventPriority = Field(default=EventPriority.메인)  # 0=긴급, 1=메인, 2=서브, 3=일상
    allow_repeat: bool = False  # True이면 stage 6 완료 후 stage 0으로 리셋되어 재발생 가능

    # v2.5 선택 필드 — 씬 기반 추출 파이프라인이 채운 경우에만 존재
    first_occurrence_condition: Optional[dict] = None   # {time, character_changes}
    scene_ids: list[str] = Field(default_factory=list)
    scene_stages: dict[str, list[int]] = Field(default_factory=dict)  # 0~6 정수 척도
    stage_range: list[int] = Field(default_factory=list)  # 0~6 정수 척도


# ── 배경 ─────────────────────────────────────────────────────────

class Background(BaseModel):
    era: str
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


# ── Firestore 문서 스키마 ────────────────────────────────────────────────

class ContentPublic(BaseModel):
    content_id: str
    author_uid: str
    title: str
    title_i18n: dict[str, str] = Field(default_factory=dict)
    genre_i18n: dict[str, str] = Field(default_factory=dict)
    era_i18n: dict[str, str] = Field(default_factory=dict)
    synopsis: str
    synopsis_i18n: dict[str, str] = Field(default_factory=dict)
    status: ContentStatus = ContentStatus.SAVED
    thumbnail_url: Optional[str] = None
    eval_score: int = 0
    avg_rating: float = 0.0
    rating_count: int = 0
    play_count: int = 0
    unique_user_count: int = 0
    is_published: bool = False
    # is_link_shareable: bool = False
    ratings_enabled: bool = False
    ratings_public: bool = False
    is_adult: bool = False
    is_appropriate: Optional[bool] = None
    is_deleted: bool = False
    is_featured: bool = False
    featured_until: Optional[datetime] = None
    is_trending: bool = False
    trending_until: Optional[datetime] = None
    max_players: int = 1
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ContentPrivate(BaseModel):
    content_id: str
    author_uid: str
    context: str
    characters: list[Character] = Field(default_factory=list)
    character_ids: list[str] = Field(default_factory=list)
    background: Optional[Background] = None
    initial_relations: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    episodes: list[dict] = Field(default_factory=list)
    eval_detail: Optional[EvalScore] = None
    revenue_rate: int = 5
    viral_reward_granted: bool = False
    total_coin_consumed: int = 0
    total_revenue_coin: int = 0
    audio_settings: "AudioSettings" = Field(default_factory=lambda: AudioSettings())
    max_players: int = 1
    game_mode: str = "sync"
    conflict_resolution: str = "host"
    turn_time_limit: int = 0    # 실시간: 0~1440분(24시간), 턴제: 1~60분
    timeout_change: str = "none"
    game_rules: str = ""
    allow_late_join: bool = False
    party_size_limit: int = 1   # 1=개인플레이, 2~5=파티 허용
    allow_party_change: bool = False
    individual_activity_allowed: bool = False
    temp_solo_allowed: bool = False
    character_selection: str = "player"  # player | random
    character_selection_public: bool = True
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ── Request / Response ────────────────────────────────────────────────

class CharacterCreateRequest(BaseModel):
    static: CharacterStatic
    behavioral: CharacterBehavioral = Field(default_factory=CharacterBehavioral)
    relationships: dict = Field(default_factory=dict)
    is_protagonist: bool = False


class BackgroundCreateRequest(BaseModel):
    era: str
    time_of_day: TimeOfDay
    special: SpecialSetting = SpecialSetting.NONE
    description: str


class ContentCreateRequest(BaseModel):
    content_id: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=100)
    synopsis: str = Field(..., min_length=10, max_length=500)
    context: str = Field(..., min_length=50)
    characters: list[CharacterCreateRequest] = Field(..., min_length=1)
    background: BackgroundCreateRequest
    is_adult: bool = False
    initial_relations: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    scenes: list[dict] = Field(default_factory=list)
    audio_settings: dict = Field(default_factory=dict)
    max_players: int = Field(default=1, ge=1, le=10)
    game_mode: GameMode = GameMode.SYNC
    conflict_resolution: ConflictResolution = ConflictResolution.HOST
    turn_time_limit: int = Field(default=0, ge=0, le=1440)  # 실시간 0~1440분, 턴제 1~60분
    timeout_change: TimeoutChange = TimeoutChange.NONE
    game_rules: str = Field(default="", max_length=1000)
    allow_late_join: bool = False
    party_size_limit: int = Field(default=1, ge=1, le=5)
    allow_party_change: bool = False
    individual_activity_allowed: bool = False
    temp_solo_allowed: bool = False
    character_selection: CharacterSelection = CharacterSelection.PLAYER
    character_selection_public: bool = True


class ContentDraftRequest(BaseModel):
    content_id: Optional[str] = None
    title: str = ""
    synopsis: str = ""
    context: str = ""
    characters: list = Field(default_factory=list)
    initial_relations: list = Field(default_factory=list)
    events: list = Field(default_factory=list)
    audio_settings: dict = Field(default_factory=dict)
    background: Optional[dict] = None
    is_adult: bool = False
    max_players: int = Field(default=1, ge=1, le=10)
    game_mode: str = "sync"
    conflict_resolution: str = "host"
    turn_time_limit: int = Field(default=0, ge=0, le=1440)
    timeout_change: str = "none"
    game_rules: str = Field(default="", max_length=1000)
    allow_late_join: bool = False
    party_size_limit: int = Field(default=1, ge=1, le=5)
    allow_party_change: bool = False
    individual_activity_allowed: bool = False
    temp_solo_allowed: bool = False
    character_selection: str = "player"
    character_selection_public: bool = True


class ContentStructureExtractRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=45)
    synopsis: Optional[str] = Field(default=None, max_length=200)
    source_language: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")
    context: str = Field(..., min_length=100, max_length=100_000)
    max_characters: int = Field(default=3, ge=1, le=30)
    max_events: int = Field(default=9, ge=1, le=100)
    content_id: Optional[str] = None
    era: str = Field(default="현대", max_length=100)
    genre: str = Field(default="", max_length=100)
    background_description: str = Field(default="", max_length=500)
    is_adult: bool = False


class Episode(BaseModel):
    episode_id: str
    episode_number: int
    title: str = ""
    text: str
    event_id: str = ""
    char_offset: int = 0
    char_length: int = 0
    created_at: Optional[datetime] = None


class EpisodeGenerateRequest(BaseModel):
    content_id: Optional[str] = None
    title: Optional[str] = Field(default=None, max_length=45)
    synopsis: str = Field(..., min_length=10, max_length=500)
    era: str = Field(default="현대", max_length=100)
    genre: str = Field(default="", max_length=100)
    background_description: str = Field(default="", max_length=500)
    episode_number: int = Field(default=1, ge=1)
    user_direction: str = Field(default="", max_length=500)
    source_language: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")
    is_adult: bool = False


class EpisodeRegenerateRequest(BaseModel):
    content_id: str
    episode_id: str
    user_direction: str = Field(default="", max_length=500)
    source_language: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")


# ── v2.5 씬 기반 추출 모델 ────────────────────────────────────────

class SceneInfo(BaseModel):
    scene_id: str
    text: str
    summary: str
    characters: list[str] = Field(default_factory=list)            # Phase 2 raw (호칭 포함)
    canonical_characters: list[str] = Field(default_factory=list)  # Phase 4 정규화 실명
    character_titles: dict[str, list[str]] = Field(default_factory=dict)  # {실명: [호칭...]}
    event_id: str = ""
    event_stage: float = 0.0          # stage_range 선형 보간값 (0.0~6.0)
    event_stage_labels: list[int] = Field(default_factory=list)  # 0~6 정수 척도
    offset: int = 0                   # 원본 context 내 시작 위치
    size: int = 0                     # 원본 context 내 길이


class SceneEventFirstCondition(BaseModel):
    time: str = ""
    character_changes: dict[str, str] = Field(default_factory=dict)


class SceneEventSecondCondition(BaseModel):
    event_stages: list[dict] = Field(default_factory=list)
    event_results: list[dict] = Field(default_factory=list)


class SceneExtractedEvent(BaseModel):
    event_id: str
    name: str
    summary: str
    priority: int = 1  # 0=긴급 1=메인 2=서브 3=일상
    scene_ids: list[str] = Field(default_factory=list)
    scene_stages: dict[str, list[int]] = Field(default_factory=dict)  # 0~6 정수 척도
    stage_range: list[int] = Field(default_factory=list)  # 0~6 정수 척도
    first_occurrence_condition: SceneEventFirstCondition = Field(default_factory=SceneEventFirstCondition)
    second_occurrence_condition: SceneEventSecondCondition = Field(default_factory=SceneEventSecondCondition)
    trigger_required_characters: list[str] = Field(default_factory=list)
    forbidden_characters: list[str] = Field(default_factory=list)
    character_locations: list[dict] = Field(default_factory=list)
    character_states: list[dict] = Field(default_factory=list)
    character_relations: list[dict] = Field(default_factory=list)
    world_state: dict = Field(default_factory=dict)       # {era, period, date, time_of_day, region, place}

    @model_validator(mode="before")
    @classmethod
    def _migrate_required_characters(cls, values: dict) -> dict:
        if isinstance(values, dict) and "required_characters" in values:
            values = dict(values)
            values["trigger_required_characters"] = values.get("required_characters") or []
        return values


class SceneExtractedCharacter(BaseModel):
    name: str
    titles: list[str] = Field(default_factory=list)
    static: dict = Field(default_factory=dict)
    behavioral: dict = Field(default_factory=dict)
    is_protagonist: bool = False


class SceneStructureExtractResponse(BaseModel):
    content_id: Optional[str] = None
    scenes: list[SceneInfo] = Field(default_factory=list)
    events: list[SceneExtractedEvent] = Field(default_factory=list)
    characters: list[SceneExtractedCharacter] = Field(default_factory=list)
    scene_count: int = 0
    event_count: int = 0
    warnings: list[str] = Field(default_factory=list)


class AudioRecommendation(BaseModel):
    """AI 추출 시 추천된 오디오/UI 상점 아이템."""
    theme_bgm_item_id: Optional[str] = None
    sfx_set_item_id: Optional[str] = None
    ui_set_item_id: Optional[str] = None
    character_voices: dict[str, VoiceProfile] = Field(default_factory=dict)
    mood_keywords: list[str] = Field(default_factory=list)


class ContentStructureExtractResponse(BaseModel):
    characters: list[CharacterCreateRequest] = Field(default_factory=list)
    initial_relations: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    audio_recommendations: AudioRecommendation = Field(default_factory=AudioRecommendation)
    is_appropriate: Optional[bool] = None


class ContentUpdateRequest(BaseModel):
    """퍼블리시 전에만 수정 가능"""
    title: Optional[str] = None
    synopsis: Optional[str] = None
    context: Optional[str] = None
    is_adult: Optional[bool] = None
    characters: Optional[list[CharacterCreateRequest]] = None
    background: Optional[BackgroundCreateRequest] = None
    initial_relations: Optional[list[CharacterRelationship]] = None
    events: Optional[list[Event]] = None
    audio_settings: Optional[dict] = None
    max_players: Optional[int] = Field(default=None, ge=1, le=10)
    game_mode: Optional[GameMode] = None
    conflict_resolution: Optional[ConflictResolution] = None
    turn_time_limit: Optional[int] = Field(default=None, ge=0, le=1440)
    timeout_change: Optional[TimeoutChange] = None
    game_rules: Optional[str] = Field(default=None, max_length=1000)
    allow_late_join: Optional[bool] = None
    party_size_limit: Optional[int] = Field(default=None, ge=1, le=5)
    allow_party_change: Optional[bool] = None
    individual_activity_allowed: Optional[bool] = None
    temp_solo_allowed: Optional[bool] = None
    character_selection: Optional[CharacterSelection] = None
    character_selection_public: Optional[bool] = None


class ContentSummary(BaseModel):
    content_id: str
    author_uid: str
    title: str
    synopsis: str
    status: ContentStatus = ContentStatus.SAVED
    thumbnail_url: Optional[str] = None
    eval_score: int = 0
    avg_rating: float = 0.0
    rating_count: int = 0
    is_adult: bool = False
    is_featured: bool = False
    is_trending: bool = False
    play_count: int = 0
    max_players: int = 1
    created_at: Optional[datetime] = None


class ContentDetail(BaseModel):
    """게임 시작용 상세 응답"""
    content_id: str
    author_uid: str
    title: str
    synopsis: str
    thumbnail_url: Optional[str] = None
    status: ContentStatus = ContentStatus.SAVED
    context: str
    characters: list[Character]
    background: Optional[Background]
    initial_relations: list[CharacterRelationship] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    audio_settings: dict = Field(default_factory=dict)
    is_adult: bool
    is_appropriate: Optional[bool] = None
    avg_rating: float
    rating_count: int
    max_players: int = 1
    game_mode: str = "sync"
    turn_time_limit: int = 0
    timeout_change: str = "none"
    game_rules: str = ""
    allow_late_join: bool = False
    party_size_limit: int = 1
    allow_party_change: bool = False
    individual_activity_allowed: bool = False
    temp_solo_allowed: bool = False
    character_selection: str = "player"
    character_selection_public: bool = True


class EvalResponse(BaseModel):
    total: int
    originality: int
    immersion: int
    character_appeal: int
    interactivity: int
    is_nsfw: bool = False
    is_appropriate: bool = True
    is_published: bool
    is_featured: bool
    next_evaluation_at: Optional[datetime]
    message: str
    reason: str = ""
    copyright_flagged: bool = False   # 저작권 위반 의심 여부 (등록 차단 아님 — 경고 표시용)
    copyright_note: str = ""          # 의심 원작/근거


class RatingRequest(BaseModel):
    content_id: str
    score: int = Field(..., ge=1, le=5)


class ReportRequest(BaseModel):
    reason: str = Field(..., description="copyright / inappropriate / spam")
    description: str = Field(..., min_length=10, max_length=500)


class CommentCreateRequest(BaseModel):
    """덧글 — 작가가 켠 표면에서만 받는다. 길이 상한은 서비스와 같은 값이다."""
    body: str = Field(..., min_length=1, max_length=1000)


class CommentSettingsRequest(BaseModel):
    """어느 표면에 덧글을 받을 것인가. 둘 다 기본은 꺼짐이고, 켜는 것은 작가다."""
    author_page: bool = False
    work_pages: bool = False


class WorkVisibilityRequest(BaseModel):
    """발행물 공개 전환 — universe에서만 받는다(결정 28을 universe에 옮긴 것).

    전자책·웹툰·쇼츠가 같은 몸체를 쓴다. `Ebook…`이라는 이름으로 셋이 쓰면 이름이
    거짓말을 하므로 발행물 공통 이름으로 둔다.
    """
    is_public: bool


# 전자책 라우트가 쓰던 이름. 세 발행물이 같은 몸체를 쓰게 되면서 공통 이름으로
# 옮겼고, 이건 그 자리를 지키는 별명이다.
EbookVisibilityRequest = WorkVisibilityRequest
