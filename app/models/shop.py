from pydantic import BaseModel, Field
from typing import Optional
from enum import Enum


class ShopItemCategory(str, Enum):
    UI_SET            = "ui_set"
    SFX_SET           = "sfx_set"
    BGM_SET           = "bgm_set"
    CHARACTER_BGM_SET = "character_bgm_set"
    VOICE_CONCEPT     = "voice_concept"


class ShopItem(BaseModel):
    item_id:       str
    name:          str
    description:   str
    category:      ShopItemCategory
    gem_cost:      int = Field(ge=1)
    preview_url:   Optional[str] = None
    catalog_items: list[str] = Field(default_factory=list)  # audio_catalog item_id 목록
    is_available:  bool = True


class ShopPurchaseRequest(BaseModel):
    item_id: str
