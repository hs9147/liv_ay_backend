from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from enum import Enum


class SceneStatus(str, Enum):
    READY = "ready"           # AI 처리 완료, 화면 표시 가능
    PROCESSING = "processing" # AI 처리 중 (Flutter 로딩 스피너)
    ERROR = "error"           # AI 처리 실패


class CharacterOnScene(BaseModel):
    """장면에 등장하는 캐릭터 상태"""
    character_id: str
    index: int                      # Z축 레이어 (낮을수록 뒤)
    current_state: dict = Field(default_factory=dict)
    # current_state 구조:
    # {
    #   "mood": "suspicious",
    #   "outfit": "검은 직령포",
    #   "position": "center",      # left/center/right/far_left/far_right
    #   "position_index": 0,       # 다중 캐릭터 배치용
    # }
    image_url: Optional[str] = None


class DialogueLine(BaseModel):
    character_id: str
    text: str


class Choice(BaseModel):
    id: int
    text: str
    is_custom: bool = False         # True면 직접 입력 (10코인)


class GameScene(BaseModel):
    """
    Firestore gameSessions/{uid}_{contentId}/current_scene 에 저장
    Flutter는 이 문서를 Stream 구독하여 화면 렌더링
    """
    scene_id: str
    status: SceneStatus = SceneStatus.READY

    situation: str                              # 상황 설명 (지문)
    characters_on_scene: list[CharacterOnScene] = Field(default_factory=list)
    dialogue: list[DialogueLine] = Field(default_factory=list)
    choices: list[Choice] = Field(default_factory=list)
    ai_understood: Optional[str] = None        # AI가 이해한 유저 행동/대사
    background_image_url: Optional[str] = None
    coin_spent: int = 0


class Layer2State(BaseModel):
    """
    유저-콘텐츠별 진행 상태 (Firestore Layer2)
    AI 컨텍스트에 텍스트로 추가되는 데이터
    """
    location: str = ""
    unlocked_characters: list[str] = Field(default_factory=list)  # character_id 목록
    choices_history: list[dict] = Field(default_factory=list)     # 선택 이력
    turn_count: int = 0
    session_started_at: Optional[datetime] = None


class GameSession(BaseModel):
    """Firestore gameSessions/{uid}_{contentId}"""
    session_id: str
    uid: str
    content_id: str
    slot: int                                  # 1~3
    current_scene: Optional[GameScene] = None
    layer2_state: Layer2State = Field(default_factory=Layer2State)
    updated_at: Optional[datetime] = None


# ── Request / Response ────────────────────────────────────

class GameStartRequest(BaseModel):
    content_id: str
    slot: int = Field(default=1, ge=1, le=3)
    force_new: bool = False                    # True면 기존 세션 덮어쓰기


class GameNextRequest(BaseModel):
    session_id: str
    content_id: str
    choice_id: Optional[int] = None           # 선택지 ID
    custom_text: Optional[str] = Field(default=None, max_length=200)  # 직접 입력


class GameChatRequest(BaseModel):
    content_id: str
    message: str = Field(..., max_length=200)


class SessionInfo(BaseModel):
    """세션 목록 응답용"""
    slot: int
    session_id: str
    content_id: str
    content_title: str
    turn_count: int
    updated_at: Optional[datetime]
