from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime, timezone
from enum import Enum


class MemberStatus(str, Enum):
    ACTIVE = "active"
    SOLO = "solo"
    LEFT = "left"
    EXPELLED = "expelled"
    AI_CONTROLLED = "ai_controlled"


class VoteType(str, Enum):
    EXPEL = "expel"
    JOIN = "join"


class VoteStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class VoteResponse(str, Enum):
    AGREE = "agree"
    REJECT = "reject"
    ABSTAIN = "abstain"
    PENDING = "pending"


class InstanceStatus(str, Enum):
    WAITING = "waiting"
    ACTIVE = "active"
    PAUSED = "paused"
    ENDED = "ended"


class PartyMember(BaseModel):
    uid: str
    character_id: Optional[str] = None
    character_name: Optional[str] = None
    status: MemberStatus = MemberStatus.ACTIVE
    action_submitted: bool = False
    submitted_action: Optional[dict] = None
    joined_at: Optional[datetime] = None
    is_ready: bool = False


class PartyVote(BaseModel):
    vote_id: str
    type: VoteType
    target_uid: str
    proposer_uid: str
    proposed_at_turn: int
    responses: dict[str, VoteResponse] = Field(default_factory=dict)
    status: VoteStatus = VoteStatus.PENDING


class TimerState(BaseModel):
    is_paused: bool = False
    turn_started_at: Optional[datetime] = None
    elapsed_before_pause: float = 0.0
    paused_at: Optional[datetime] = None

    def elapsed_seconds(self, now: Optional[datetime] = None) -> float:
        if now is None:
            now = datetime.now(timezone.utc)
        base = self.elapsed_before_pause
        if not self.is_paused and self.turn_started_at:
            ts = self.turn_started_at
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            base += (now - ts).total_seconds()
        return base


class PartyRenameRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=20)


class RoomRenameRequest(BaseModel):
    name: str = Field(..., max_length=30)


class Party(BaseModel):
    party_id: str
    name: Optional[str] = None
    status: str = "active"
    turn_count: int = 0
    consecutive_no_response: int = 0
    current_scene: Optional[dict] = None
    display_scenes: dict[str, dict] = Field(default_factory=dict)
    timer_state: TimerState = Field(default_factory=TimerState)
    members: dict[str, PartyMember] = Field(default_factory=dict)
    active_votes: dict[str, PartyVote] = Field(default_factory=dict)
    # 파티가 지금까지 마주친 NPC/단역 누적 목록 [{character_id, name}] — 직접 입력 주소록용
    known_characters: list[dict] = Field(default_factory=list)


class RoomPlayer(BaseModel):
    uid: str
    nickname: str = ""
    party_id: Optional[str] = None
    joined_at: Optional[datetime] = None


class MultiInstance(BaseModel):
    """멀티플레이 Room 문서 (Firestore: multiInstances/{instance_id})"""
    instance_id: str
    room_code: str
    content_id: str
    host_uid: str
    game_language: str = "ko"
    status: InstanceStatus = InstanceStatus.WAITING
    is_public: bool = True
    game_mode: str = "sync"
    image_style: str = "anime"   # 방 배경 이미지 스타일 (배경 풀 키에 사용)
    turn_time_limit: int = 0
    timeout_change: str = "none"
    max_players: int = Field(default=1, ge=1, le=10)
    party_size_limit: int = Field(default=1, ge=1, le=5)
    allow_late_join: bool = False
    allow_party_change: bool = False
    character_selection: str = "player"
    character_selection_public: bool = True
    layer2_state: dict = Field(default_factory=dict)
    room_players: dict[str, RoomPlayer] = Field(default_factory=dict)
    player_uids: list[str] = Field(default_factory=list)
    parties: dict[str, Party] = Field(default_factory=dict)
    individual_activity_allowed: bool = False
    temp_solo_allowed: bool = False
    conflict_resolution: str = "host"
    turn_queue: list[dict] = Field(default_factory=list)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ── Request/Response ─────────────────────────────────────────

class RoomCreateRequest(BaseModel):
    content_id: str
    room_name: str = ""
    game_mode: str = "sync"
    is_public: bool = True
    image_style: str = "anime"
    turn_time_limit: int = Field(default=0, ge=0)
    timeout_change: str = "none"
    max_players: int = Field(default=4, ge=1, le=10)
    party_size_limit: int = Field(default=4, ge=1, le=5)
    allow_late_join: bool = False
    allow_party_change: bool = True
    character_selection: str = "player"
    character_selection_public: bool = True
    individual_activity_allowed: bool = False
    temp_solo_allowed: bool = False
    conflict_resolution: str = "host"


class CharacterSelectRequest(BaseModel):
    character_id: str


class ActionSubmitRequest(BaseModel):
    choice_id: Optional[int] = None
    custom_text: Optional[str] = None


class VoteRespondRequest(BaseModel):
    response: VoteResponse
