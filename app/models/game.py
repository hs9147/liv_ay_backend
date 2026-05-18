from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from enum import Enum


class SceneStatus(str, Enum):
    READY = "ready"
    PROCESSING = "processing"
    ERROR = "error"


class CharacterOnScene(BaseModel):
    """장면에 등장하는 캐릭터 상태"""
    character_id: str
    index: int
    current_state: dict = Field(default_factory=dict)
    image_url: Optional[str] = None


class Choice(BaseModel):
    id: int
    text: str
    is_custom: bool = False
    choice_type: Optional[str] = None          # "conservative" | "progressive" | "custom"
    estimated_change: Optional[int] = None     # 예상 변화량 5-20
    estimated_risk: Optional[float] = None     # 예상 리스크 % 5-30


class BgmHint(BaseModel):
    track_type: str    # event | character | place | situation | theme
    url: str
    action: str = "play"   # play | stop


class GameScene(BaseModel):
    """
    Firestore gameSessions/{uid}_{contentId}/current_scene
    Flutter는 이 문서를 Stream 구독하여 화면 렌더링
    """
    scene_id: str
    status: SceneStatus = SceneStatus.READY
    situation: str
    characters_on_scene: list[CharacterOnScene] = Field(default_factory=list)
    dialogue: str
    choices: list[Choice] = Field(default_factory=list)
    ai_understood: Optional[str] = None
    background_image_url: Optional[str] = None
    coin_spent: int = 0
    outcome_description: Optional[str] = None  # 이전 유저 행동 결과 간접 묘사
    bgm_hint: Optional[BgmHint] = None
    sfx_hints: list[str] = Field(default_factory=list)
    tts_configs: list[dict] = Field(default_factory=list)


class Layer2State(BaseModel):
    """
    유저-콘텐츠별 진행 상태 (Firestore Layer2)
    """
    location: str = ""
    unlocked_characters: list[str] = Field(default_factory=list)
    choices_history: list[dict] = Field(default_factory=list)
    turn_count: int = 0
    session_started_at: Optional[datetime] = None

    # 등장인물 현재 상태
    # { "캐릭터이름": { "purpose": str, "values": str,
    #                   "emotion": {"희": int, "노": int, "애": int, "락": int},  # 각 0-100
    #                   "relationships": {"캐릭터명": {"호의": int, "악의": int}},  # 각 0-100
    #                   "revealed_secrets": list[str] } }
    char_states: dict = Field(default_factory=dict)

    # 세계 상태
    world_state: dict = Field(default_factory=lambda: {
        "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
        "current_place": "",
        # { event_id: { "stage": 0-6, "stage_summaries": [], "result_summary": "", "similarity": 0.0 } }
        "events": {},
        "active_event_ids": [],     # stage 1-5
        "finished_event_ids": [],   # stage 6
        "possible_event_ids": [],   # 다음으로 발생 가능한 사건 (stage 0)
    })

    # 연속 선택 추적
    consecutive: dict = Field(default_factory=lambda: {
        "last_type": None,        # "conservative" | "progressive" | None
        "count": 0,
        "risk_modifier": 1.0,    # 보수적 연속: 1.5배 누적 (cap 3.0 → 리스크 최대 30%)
        "change_modifier": 1.0,  # 진보적 연속: 0.85배 감소 (floor 0.34 → 변화 최솟값 ≈5)
    })


class GameSession(BaseModel):
    """Firestore gameSessions/{uid}_{contentId}"""
    session_id: str
    uid: str
    content_id: str
    slot: int
    current_scene: Optional[GameScene] = None
    layer2_state: Layer2State = Field(default_factory=Layer2State)
    updated_at: Optional[datetime] = None


# ── Request / Response ────────────────────────────────────

class GameStartRequest(BaseModel):
    content_id: str
    slot: int = Field(default=1, ge=1, le=10)
    force_new: bool = True


class GameNextRequest(BaseModel):
    session_id: str
    content_id: str
    choice_id: Optional[int] = None
    custom_text: Optional[str] = Field(default=None, max_length=200)


class GameChatRequest(BaseModel):
    content_id: str
    message: str = Field(..., max_length=200)


class HintRequest(BaseModel):
    session_id: str
    content_id: str
    choice_id: int


class EndGameRequest(BaseModel):
    session_id: str
    content_id: str


class SessionInfo(BaseModel):
    """세션 목록 응답용"""
    slot: int
    session_id: str
    content_id: str
    content_title: str
    turn_count: int
    updated_at: Optional[datetime]
