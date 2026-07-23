from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field


class OutputMode(str, Enum):
    OUTCOME = "OUTCOME"
    SITUATION = "SITUATION"
    DIALOG = "DIALOG"
    CHOICE = "CHOICE"
    STATUS = "STATUS"


class SplitStreamPacket(BaseModel):
    sessionId: str
    turnId: str
    outputMode: OutputMode
    status: str = "success"  # "streaming", "success", "error"
    delta: Optional[str] = None
    content: Optional[Any] = None
    error: Optional[str] = None


class ChoiceItem(BaseModel):
    choice_id: int
    text: str = ""
    type: str = "normal"  # "normal", "special", "risk"
    hint: Optional[str] = None


class ChoiceOutput(BaseModel):
    choices: list[ChoiceItem] = Field(default_factory=list)


class StatusOutput(BaseModel):
    state_changes: dict = Field(default_factory=dict)
    referenced_scene_id: Optional[str] = None
    referenced_scene_position: Optional[float] = None
