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
