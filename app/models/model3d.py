"""미디어 백엔드의 캐릭터 3D 생성·검수 계약."""
from typing import Literal

from pydantic import BaseModel, Field

Model3DView = Literal["front", "left", "back", "right"]
ReferenceMode = Literal["auto", "image", "model3d"]


class CharacterModel3DRequest(BaseModel):
    content_id: str = Field(min_length=1, max_length=200, pattern=r"^[^/]+$")
    character_id: str = Field(min_length=1, max_length=200, pattern=r"^[^/]+$")
    resolution: Literal[512, 1024, 1536] = 1024
    # 다른 seed는 의도적인 새 유료 생성이다. 같은 입력·seed는 기존 작업을 반환한다.
    seed: int = Field(default=0, ge=0, le=2147483647)


class ApplyModel3DRequest(BaseModel):
    # GLB 축 방향은 생성기마다 다르므로 검수자가 실제 정면 렌더를 고른다.
    front_view: Model3DView = "front"


class RecoverModel3DRequest(BaseModel):
    # submit 응답 유실 시 FAL 대시보드의 기존 request_id를 연결한다. 재생성하지 않는다.
    provider_request_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
