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


class StudioAssetGenerateRequest(BaseModel):
    """AI 이미지 생성 → asset 노드 (보석 과금)."""
    kind: str = Field(..., pattern="^(character_base|character_closeup|background|illustration|thumbnail)$")
    prompt: str = Field(..., min_length=1, max_length=2000)
    negative_prompt: str = Field(default="", max_length=1000)
    style: str = Field(default="anime",
                       pattern="^(anime|webtoon|semi_realistic|realistic|comics|diorama|pixel_art|game_cg)$")


class StudioNodeExtractRequest(BaseModel):
    """원문 → 노드 시드 생성 온램프 (기존 구조 추출 재사용)."""
    context: str = Field(..., min_length=100, max_length=100_000)
    source_language: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")
    max_characters: int = Field(default=10, ge=1, le=30)
    max_events: int = Field(default=20, ge=1, le=100)
    work_kind: str = Field(default="vn", pattern="^(vn|book|reel|game)$")
