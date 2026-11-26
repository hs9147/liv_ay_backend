"""플레이 요청과 LLM이 내는 장면 형식."""
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

EMOTIONS = ("joy", "anger", "sadness", "pleasure")          # 희노애락
RELATIONS = ("favor", "hostility", "trust", "fear")         # 주인공을 향한 호의·악의·신뢰·두려움
STATS = EMOTIONS + RELATIONS


class PlayStartRequest(BaseModel):
    content_id: str
    protagonist_id: Optional[str] = None      # 원작 인물로 플레이(canon character_id)
    protagonist_name: Optional[str] = None    # 원작 밖 인물로 플레이
    start_chapter: Optional[int] = Field(default=None, ge=1)   # 비우면 콘텐츠 설정(없으면 1회)
    max_players: int = Field(default=1, ge=1, le=4)             # 2 이상이면 함께하기(초대로 참가)


class PlayJoinRequest(BaseModel):
    protagonist_id: Optional[str] = None
    protagonist_name: Optional[str] = None


class PlayTurnRequest(BaseModel):
    session_id: str
    choice: Optional[int] = Field(default=None, ge=0)   # 직전 장면 선택지 번호
    text: Optional[str] = Field(default=None, max_length=500)  # 자유 행동

    @model_validator(mode="after")
    def _one_action(self):
        if (self.choice is None) == (not (self.text or "").strip()):
            raise ValueError("choice와 text 중 하나만 준다")
        return self


class Line(BaseModel):
    speaker: str
    text: str
    emotion: str = "neutral"


class Change(BaseModel):
    character: str
    joy: int = 0
    anger: int = 0
    sadness: int = 0
    pleasure: int = 0
    favor: int = 0
    hostility: int = 0
    trust: int = 0
    fear: int = 0


MEMORY_KINDS = ("promise", "grudge", "debt", "bond", "secret")   # 약속·응어리·빚·정·비밀


class Memory(BaseModel):
    character: str
    kind: str = "bond"
    note: str

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        return v if v in MEMORY_KINDS else "bond"


class Scene(BaseModel):
    narration: str
    dialogue: list[Line] = Field(default_factory=list)
    choices: list[str] = Field(default_factory=list)
    chapter: int = 0                      # 지금 장면과 가장 가까운 원작의 회
    facts: list[str] = Field(default_factory=list)   # 이 판에서 새로 생긴, 원작과 다른 사실
    changes: list[Change] = Field(default_factory=list)
    memories: list[Memory] = Field(default_factory=list)   # 인물이 주인공에 대해 오래 기억할 일
    place: str = ""                       # 지금 장소
    time: str = ""                        # 지금 때(계절·날·시간대·날씨)
    present: list[str] = Field(default_factory=list)  # 이 장면에 있는 인물 이름

    @field_validator("choices")
    @classmethod
    def _three(cls, v: list[str]) -> list[str]:
        v = [c.strip() for c in v if c and c.strip()]
        if not v:
            raise ValueError("선택지가 없다")
        return v[:3]
