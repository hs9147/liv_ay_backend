from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field

class Notice(BaseModel):
    notice_id: str
    title: str
    content: str
    thumbnail_url: Optional[str] = None
    is_pinned: bool = False
    created_at: datetime
    updated_at: datetime

class NoticeCreateRequest(BaseModel):
    title: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)
    thumbnail_url: Optional[str] = None
    is_pinned: bool = False

class NoticeUpdateRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=1)
    content: Optional[str] = Field(None, min_length=1)
    thumbnail_url: Optional[str] = None
    is_pinned: Optional[bool] = None
