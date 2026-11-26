"""Studio 노드 그래프 요청 모델 — Source Content 스키마 명세 v3.0.

1급 노드(character/event/scene/world/asset/work)는 top-level studio_nodes.
단일 언어(K5) — 노드 필드에 *_i18n 맵 없음. i18n은 후속 작업물 레이어(E3).
"""
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

NODE_GRAPH_TYPES = ("character", "event", "scene", "world", "asset", "work")


class StudioGraphNodeCreateRequest(BaseModel):
    type: str = Field(..., pattern="^(character|event|scene|world|asset|work)$")
    order: Optional[float] = None
    data: dict = Field(default_factory=dict)


class StudioEpisodeAddRequest(BaseModel):
    """작품에 회차 하나. 제목을 안 주면 서버가 「n화」로 짓는다."""
    title: Optional[str] = Field(default=None, max_length=200)


class StudioNodeForkRequest(BaseModel):
    base_updated_at: datetime
    version_no: Optional[int] = Field(default=None, ge=1)


class StudioGraphNodeUpdateRequest(BaseModel):
    """노드 단위 편집 — base_updated_at 조건부 쓰기(409, AD5)."""
    base_updated_at: datetime
    data: Optional[dict] = None
    order: Optional[float] = None


class StudioBoardgameCreateRequest(BaseModel):
    """보드게임 프로젝트 생성. definition은 불투명 초안 — 깨진 초안도 저장된다."""
    name: str = Field(..., min_length=1, max_length=200)
    definition: dict = Field(default_factory=dict)


class StudioBoardgameUpdateRequest(BaseModel):
    """보드게임 프로젝트 편집 — base_updated_at 조건부 쓰기(409)."""
    base_updated_at: datetime
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    definition: Optional[dict] = None


class StudioBoardgameImportPrevious(BaseModel):
    """직전 초안과 그것을 두고 나온 지적.

    `faults`는 경로가 아니라 **사람이 읽는 문장**이다. 플레이아웃 결함(끝나지 않는다·
    교착·첫 수가 없다)에는 가리킬 경로가 없고, 그 판정은 TS 참조 엔진에만 있다(B3).
    화면이 이미 번역해서 보여 주므로 그 문장을 그대로 싣는다.
    """
    definition: dict
    faults: list[str] = Field(default_factory=list, max_length=20)


class StudioBoardgameImportRequest(BaseModel):
    """룰북 → 정의 초안. **초안이지 정답이 아니다** — 작가가 대조해야 한다.

    저장하지 않는다. 만들어 준 것을 편집기에 띄우고, 저장은 작가가 기존 경로로 한다.
    자동으로 프로젝트를 만들면 "AI가 만든 것"과 "작가가 받아들인 것"이 구분되지 않는다.
    """
    rulebook: str = Field(..., min_length=1, max_length=20000)
    locale: str = Field(default="ko", max_length=8)
    # 작가가 "이 결함으로 다시" 를 눌렀을 때만 온다. 자동으로 여러 번 돌리지 않는
    # 이유는 측정에 있다 — 서버가 3회를 알아서 돌리면 모델이 결함을 없애려고 게임을
    # 축소했다. 몇 번 더 볼지는 결과를 본 사람이 정한다.
    previous: Optional[StudioBoardgameImportPrevious] = None


class StudioBoardgameVisibilityRequest(BaseModel):
    """공개 전환 — 발행과 별개다(발행은 판을 굳히고, 이건 게임 섹션에 내보낸다)."""
    visibility: Literal["private", "public"]


class BoardgameRatingRequest(BaseModel):
    """공개 게임 평가 — 플레이한 사람이 매기는 세 축. 자동 평가와 별개다."""
    fun: int = Field(ge=1, le=5)
    function: int = Field(ge=1, le=5)
    difficulty: int = Field(ge=1, le=5)


class StudioClientErrorRequest(BaseModel):
    """스튜디오 웹에서 발생한 오류 보고. 브라우저 콘솔에만 남던 것을 서버 로그로 올린다.

    request_id는 클라이언트가 API 호출에 실어보낸 X-Request-Id — 같은 id로 서버 요청
    로그와 맞춰 볼 수 있다. 길이 제한은 로그 한 건이 비대해지지 않도록 하는 상한이다.
    """
    message: str = Field(..., min_length=1, max_length=500)
    stack: str | None = Field(default=None, max_length=4000)
    code: str | None = Field(default=None, max_length=100)
    path: str | None = Field(default=None, max_length=500)
    request_id: str | None = Field(default=None, max_length=100)


class StudioTranslateRequest(BaseModel):
    """Work의 원문을 대상 locale로 초벌 번역 (작업물 translations 레이어, E3)."""
    targets: list[str] = Field(default=["en", "ja", "zh"], min_length=1, max_length=3)

    @field_validator("targets")
    @classmethod
    def _valid(cls, v):
        invalid = set(v) - {"en", "ja", "zh"}
        if invalid:
            raise ValueError(f"unsupported locales: {sorted(invalid)}")
        return v


class StudioAssetGenerateRequest(BaseModel):
    """AI 이미지 생성 → asset 노드 (보석 과금)."""
    kind: str = Field(..., pattern="^(character_base|character_closeup|background|illustration|thumbnail)$")
    prompt: str = Field(..., min_length=1, max_length=2000)
    negative_prompt: str = Field(default="", max_length=1000)
    style: str = Field(default="anime",
                       pattern="^(anime|webtoon|semi_realistic|real_anime|realistic|comics|diorama|pixel_art|game_cg)$")
    # 이 그림에 서는 인물 노드들. **URL이 아니라 노드로 받는다** — 클라이언트가 URL을
    # 고르면 남의 그림도 넣을 수 있고, 어느 그림이 그 인물의 것인지는 서버가 안다.
    # 과금은 그대로 보석 3이다: ref를 넘겨도 AI 호출은 한 번이다(D-p).
    ref_node_ids: list[str] = Field(default_factory=list, max_length=4)


class StudioComicUploadGrantRequest(BaseModel):
    """웹툰 페이지를 올릴 자리 요청 (universe 업로드 스키마 v1 §2).

    장별 바이트 수를 미리 받는다 — 서명에 크기를 박아 어긋난 업로드를 GCS가 먼저
    거절하게 하려는 것이다. 상한은 서비스가 판정한다(여기서 두 번 적으면 갈린다).
    """
    sizes: list[int] = Field(..., min_length=1, max_length=200)


class StudioComicPublishRequest(BaseModel):
    """올려 둔 페이지로 웹툰을 낸다 (업로드 스키마 v1 §2 ④).

    바이트는 이미 GCS에 있다 — 여기 오는 것은 **어느 자리에 몇 장**인지뿐이고,
    그것이 정말 있는지는 서버가 확인한다(C7).
    """
    session: str = Field(..., min_length=1, max_length=64, pattern="^[a-f0-9]+$")
    page_count: int = Field(..., ge=1, le=200)


class StudioReelUploadGrantRequest(BaseModel):
    """영상 한 편을 올릴 자리 요청."""
    bytes: int = Field(..., gt=0)
    content_type: str = Field(..., pattern="^video/(mp4|webm)$")


class StudioReelPublishRequest(BaseModel):
    """올려 둔 영상으로 쇼츠를 낸다.

    `declared_duration_seconds` — 서버가 재지 않는 값이다(스키마 §4). 이름이 그 사실을
    말하고 있어야 다음 사람이 잰 값으로 오해하지 않는다.
    """
    session: str = Field(..., min_length=1, max_length=64, pattern="^[a-f0-9]+$")
    content_type: str = Field(..., pattern="^video/(mp4|webm)$")
    declared_duration_seconds: float = Field(..., gt=0, le=3600)
    # 어느 길로 구웠는가. **저장하지 않고 로그로만 센다** — 발행물에 실을 값이 아니라
    # 운영이 세는 값이다(폴백을 지울지의 유일한 근거). content_type은 대리 지표가 못
    # 된다: 폴백도 브라우저에 따라 mp4를 낸다.
    encoder: Optional[str] = Field(default=None, pattern="^(webcodecs|mediarecorder)$")


class StudioNodeExtractRequest(BaseModel):
    """원문 → 노드 시드 생성 온램프 (기존 구조 추출 재사용)."""
    context: str = Field(..., min_length=100, max_length=100_000)
    source_language: str = Field(default="ko", pattern="^(ko|en|ja|zh)$")
    max_characters: int = Field(default=10, ge=1, le=30)
    max_events: int = Field(default=20, ge=1, le=100)
    work_kind: str = Field(default="vn", pattern="^(vn|book|reel|game)$")
    # 채울 대상. 주면 **새 작품을 만들지 않고 그 회차(work)에 이어 붙인다** — 백지
    # 회차를 채우는 길이 이것뿐이다. 안 주면 예전처럼 새 작품이 선다.
    into_work_id: Optional[str] = Field(default=None, max_length=64)
