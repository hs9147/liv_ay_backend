"""Studio 프로젝트 요청/응답 모델 — Source Content 스키마 명세 v1.0 §1.1."""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator

STUDIO_LOCALES = ("ko", "en", "ja", "zh")


def _validate_i18n_map(v: dict[str, str]) -> dict[str, str]:
    invalid = set(v) - set(STUDIO_LOCALES)
    if invalid:
        raise ValueError(f"unsupported locale keys: {sorted(invalid)}")
    return v


class StudioProjectCreateRequest(BaseModel):
    title_i18n: dict[str, str] = Field(..., min_length=1)
    description_i18n: dict[str, str] = Field(default_factory=dict)
    primary_locale: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")

    _title_locales = field_validator("title_i18n")(_validate_i18n_map)
    _desc_locales = field_validator("description_i18n")(_validate_i18n_map)


class StudioProjectUpdateRequest(BaseModel):
    title_i18n: Optional[dict[str, str]] = Field(default=None, min_length=1)
    description_i18n: Optional[dict[str, str]] = None
    primary_locale: Optional[str] = Field(default=None, pattern="^(ko|en|ja|zh)$")

    @field_validator("title_i18n", "description_i18n")
    @classmethod
    def _locales(cls, v):
        if v is None:
            return v
        return _validate_i18n_map(v)


NODE_TYPES = ("world", "character", "story", "scene", "event", "asset")


class StudioNodeCreateRequest(BaseModel):
    type: str = Field(..., pattern="^(world|character|story|scene|event|asset)$")
    parent_id: Optional[str] = None
    order: Optional[float] = None
    data: dict = Field(default_factory=dict)


class StudioNodeUpdateRequest(BaseModel):
    """자동 저장의 단위 — base_updated_at 조건부 쓰기 (AD5, 불일치 시 409)."""
    base_updated_at: datetime
    data: Optional[dict] = None
    order: Optional[float] = None


class StudioExtractRequest(BaseModel):
    """설정문 → 구조 생성 (기존 content_structure_extract 중계)."""
    context: str = Field(..., min_length=100, max_length=100_000)
    source_language: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")
    max_characters: int = Field(default=10, ge=1, le=30)
    max_events: int = Field(default=20, ge=1, le=100)


class StudioTranslateRequest(BaseModel):
    target_locales: list[str] = Field(default=["en", "ja", "zh"], min_length=1, max_length=3)

    @field_validator("target_locales")
    @classmethod
    def _valid_targets(cls, v):
        invalid = set(v) - set(STUDIO_LOCALES)
        if invalid:
            raise ValueError(f"unsupported locales: {sorted(invalid)}")
        return v


class StudioAssetGenerateRequest(BaseModel):
    kind: str = Field(..., pattern="^(character_base|character_closeup|background|illustration|thumbnail)$")
    prompt: str = Field(..., min_length=1, max_length=2000)
    negative_prompt: str = Field(default="", max_length=1000)
    style: str = Field(default="anime", pattern="^(anime|webtoon|semi_realistic|realistic|comics|diorama|pixel_art|game_cg)$")


class StudioProjectSummary(BaseModel):
    project_id: str
    title_i18n: dict[str, str]
    primary_locale: str
    status: str
    node_count: dict[str, int] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class StudioProjectDetail(StudioProjectSummary):
    description_i18n: dict[str, str] = Field(default_factory=dict)
    published_contents: list[dict] = Field(default_factory=list)


# ── Source Content v2.0 (확정 스키마 명세 — 기존+확장 superset) ──────────────
# 소스는 단일 언어(primary_locale, K5). i18n은 작업물 translations 레이어(E3, 후속).
# 임베드 엔티티 종류 (소스 문서 배열). scene은 본문 크기 탓에 서브컬렉션(1MiB 회피).
SOURCE_ENTITY_KINDS = ("glossary", "character", "event", "asset")


class StudioSourceCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    synopsis: str = Field(default="", max_length=5000)
    genre: str = Field(default="", max_length=100)
    era: str = Field(default="", max_length=200)
    is_adult: bool = False
    primary_locale: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")


class StudioSourceUpdateRequest(BaseModel):
    """소스 문서 레벨 메타 + world 갱신 — base_updated_at 조건부 쓰기(409, AD5)."""
    base_updated_at: datetime
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    synopsis: Optional[str] = Field(default=None, max_length=5000)
    genre: Optional[str] = Field(default=None, max_length=100)
    era: Optional[str] = Field(default=None, max_length=200)
    is_adult: Optional[bool] = None
    world: Optional[dict] = None
    audio_settings: Optional[dict] = None
    publish_settings: Optional[dict] = None
    source_ref: Optional[dict] = None


class StudioEntityCreateRequest(BaseModel):
    """임베드 엔티티 추가 (glossary/character/event/asset)."""
    kind: str = Field(..., pattern="^(glossary|character|event|asset)$")
    data: dict = Field(default_factory=dict)


class StudioEntityUpdateRequest(BaseModel):
    base_updated_at: datetime
    data: dict = Field(default_factory=dict)


class StudioSceneCreateRequest(BaseModel):
    order: Optional[float] = None
    data: dict = Field(default_factory=dict)


class StudioSceneUpdateRequest(BaseModel):
    base_updated_at: datetime
    data: Optional[dict] = None
    order: Optional[float] = None


# ── Source Content v3.0 (확정: 노드 그래프 + 노드 단위 편집·버전) ──────────
# 1급 독립 노드(character/event/scene/world/asset/work), top-level studio_nodes.
# 노드는 기본 원작자 단독 사용(결정 15-6). 단일 언어(K5).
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
