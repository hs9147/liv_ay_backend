from pydantic import BaseModel, Field, model_validator
from typing import Optional
from datetime import datetime, timezone
from enum import Enum


class Language(str, Enum):
    KO = "ko"
    EN = "en"
    JA = "ja"
    ZH = "zh"


class SessionType(str, Enum):
    SINGLE = "single"
    MULTI = "multi"


class SceneStatus(str, Enum):
    READY = "ready"
    PROCESSING = "processing"
    ERROR = "error"


class DialogueLine(BaseModel):
    character_id: str
    speech: str = ""
    action: str = ""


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
    character_id: Optional[str] = None         # 선택의 주체가 되는 player character_id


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
    situation: str = ""
    characters_on_scene: list[CharacterOnScene] = Field(default_factory=list)
    dialogue: list[DialogueLine] = Field(default_factory=list)
    choices: list[Choice] = Field(default_factory=list)
    background_image_url: Optional[str] = None
    outcome_description: Optional[str] = None  # 이전 유저 행동 결과 간접 묘사
    bgm_hint: Optional[BgmHint] = None
    sfx_hints: list[dict] = Field(default_factory=list)
    tts_configs: list[dict] = Field(default_factory=list)


class Layer2State(BaseModel):
    """
    유저-콘텐츠별 진행 상태 (Firestore Layer2)
    """
    location: str = ""
    choices_history: list[dict] = Field(default_factory=list)
    turn_count: int = 0
    session_started_at: Optional[datetime] = None

    # 등장인물 현재 상태
    char_states: dict = Field(default_factory=dict)

    # 세계 상태
    world_state: dict = Field(default_factory=lambda: {
        "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
        "current_site": {"region": "", "place": ""},
        "events": {},
        "active_event_ids": [],
        "finished_event_ids": [],
        "possible_event_ids": [],
    })

    # 게임 클리어 / 자유 플레이
    game_clear: bool = False
    free_play: bool = False
    ending_story: str = ""

    # 연속 선택 추적
    consecutive: dict = Field(default_factory=lambda: {
        "last_type": None,
        "count": 0,
        "risk_modifier": 1.0,
        "change_modifier": 1.0,
    })


class PlayerAction(BaseModel):
    """단일 플레이어의 행동 (싱글/멀티 공통)"""
    uid: str
    choice_id: Optional[int] = None
    custom_text: Optional[str] = None
    submitted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class GameSession(BaseModel):
    """Firestore gameSessions/{session_id}"""
    session_id: str
    session_type: SessionType = SessionType.SINGLE
    lobby_status: str = "playing"       # lobby | playing
    host_uid: str = ""
    players: list[str] = Field(default_factory=list)
    action_queue: list[PlayerAction] = Field(default_factory=list)
    conflict_resolution: str = "host"   # host | majority | first
    max_players: int = 1
    content_id: str
    slot: int
    game_language: Language = Language.KO
    current_scene: Optional[GameScene] = None
    layer2_state: Layer2State = Field(default_factory=Layer2State)
    updated_at: Optional[datetime] = None

    @model_validator(mode='before')
    @classmethod
    def _sync_uid_players(cls, values: dict) -> dict:
        """기존 uid-only Firestore 문서와 신규 players 필드를 양방향 동기화."""
        uid = values.get('uid', '')
        players = values.get('players') or []
        if uid and not players:
            values['players'] = [uid]
        if players and not uid:
            values['uid'] = players[0]
        if not values.get('host_uid'):
            values['host_uid'] = players[0] if players else uid
        return values


# ── Request / Response ────────────────────────────────────

class GameStartRequest(BaseModel):
    content_id: str
    slot: int = Field(default=1, ge=1, le=10)
    is_my_content: bool = False


class SetPlayerNameRequest(BaseModel):
    name_choice: str = Field(pattern="^(nickname|character|custom)$")
    custom_name: Optional[str] = Field(default=None, min_length=1, max_length=20)


class JoinSessionRequest(BaseModel):
    session_id: str


class MultiReadyRequest(BaseModel):
    session_id: str


class GameNextRequest(BaseModel):
    session_id: str
    choice_id: Optional[int] = None
    custom_text: Optional[str] = Field(default=None, max_length=200)


class HintRequest(BaseModel):
    session_id: str
    choice_id: int


class EndGameRequest(BaseModel):
    session_id: str


class SessionInfo(BaseModel):
    """세션 목록 응답용"""
    slot: int
    session_id: str
    content_id: str
    content_title: str
    turn_count: int
    updated_at: Optional[datetime]
