from pydantic import BaseModel, Field
from typing import Optional
from enum import Enum


class TempCharType(str, Enum):
    """
    임시 캐릭터 등장순서
    A: 첫번째 단역
    B: 두번째 단역
    C: 세번째 단역
    향후 D, E 등 추가 가능
    """
    A = "A"
    B = "B"
    C = "C"


class TempCharGender(str, Enum):
    MALE   = "male"
    FEMALE = "female"
    UNKNOWN  = "unknown"


# ── 배역 유의어 시드 데이터 ───────────────────────────────
# 코드에 하드코딩하지 않고 Firestore에서 관리
# 아래는 초기 deploy 시 seed_temp_characters.py로 일괄 등록
ROLE_SEED_DATA = [
    # 사회/직업
    {"role_id": "merchant",   "role_keywords": ["상인", "장사꾼", "merchant", "trader", "vendor", "shopkeeper"]},
    {"role_id": "soldier",    "role_keywords": ["병사", "군인", "soldier", "guard", "warrior", "knight"]},
    {"role_id": "noble",      "role_keywords": ["귀족", "양반", "noble", "aristocrat", "lord", "lady"]},
    {"role_id": "servant",    "role_keywords": ["하인", "종", "servant", "maid", "butler", "attendant"]},
    {"role_id": "scholar",    "role_keywords": ["학자", "선비", "scholar", "sage", "intellectual", "professor"]},
    {"role_id": "priest",     "role_keywords": ["사제", "신관", "승려", "priest", "monk", "cleric", "shaman"]},
    {"role_id": "villager",   "role_keywords": ["마을사람", "촌민", "villager", "peasant", "commoner", "citizen"]},
    {"role_id": "innkeeper",  "role_keywords": ["주막주인", "여관주인", "innkeeper", "bartender", "tavern keeper"]},
    {"role_id": "blacksmith", "role_keywords": ["대장장이", "blacksmith", "craftsman", "artisan"]},
    {"role_id": "doctor",     "role_keywords": ["의원", "의사", "doctor", "healer", "medic", "physician"]},
    # 적대/중립
    {"role_id": "bandit",     "role_keywords": ["도둑", "강도", "bandit", "thief", "rogue", "outlaw"]},
    {"role_id": "assassin",   "role_keywords": ["암살자", "assassin", "spy", "agent", "ninja"]},
    {"role_id": "stranger",   "role_keywords": ["낯선사람", "stranger", "traveler", "wanderer", "passerby"]},
    # 판타지/특수
    {"role_id": "wizard",     "role_keywords": ["마법사", "wizard", "mage", "sorcerer", "witch"]},
    {"role_id": "bard",       "role_keywords": ["음유시인", "bard", "musician", "singer", "performer"]},
]


class TempCharacter(BaseModel):
    """
    Firestore temp_character_pool/{poolId}
    운영팀이 이미지 업로드 후 이 컬렉션에 등록
    """
    pool_id: str
    gender: TempCharGender
    role_id: str                           # ROLE_SEED_DATA의 role_id
    role_keywords: list[str]               # 배역 유의어 (AI 응답 매칭용)
    type: TempCharType = TempCharType.A    # 단역 등급
    age_group: Optional[str] = None        # 아동|청소년|청년|성인|중년|고령
    image_url: str                         # Cloud Storage CDN URL
    description: Optional[str] = None     # 어드민 메모
    is_active: bool = True


class TempCharCreateRequest(BaseModel):
    gender: TempCharGender
    role_id: str
    role_keywords: list[str] = Field(..., min_length=1)
    type: TempCharType = TempCharType.A
    image_url: str
    description: Optional[str] = None