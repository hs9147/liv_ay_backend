"""Studio 노드 그래프 요청 모델 — Source Content 스키마 명세 v3.0.

1급 노드(character/event/scene/world/asset/work)는 top-level studio_nodes.
단일 언어(K5) — 노드 필드에 *_i18n 맵 없음. i18n은 후속 작업물 레이어(E3).
"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

NODE_GRAPH_TYPES = ("character", "event", "scene", "world", "asset", "work")


class StudioGraphNodeCreateRequest(BaseModel):
    type: str = Field(..., pattern="^(character|event|scene|world|asset|work)$")
    order: Optional[float] = None
    data: dict = Field(default_factory=dict)


class StudioGraphNodeUpdateRequest(BaseModel):
    """노드 단위 편집 — base_updated_at 조건부 쓰기(409, AD5)."""
    base_updated_at: datetime
    data: Optional[dict] = None
    order: Optional[float] = None
