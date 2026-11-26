from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from enum import Enum


# ── Enum ─────────────────────────────────────────────────────


class ContentStatus(str, Enum):
    DRAFT = "draft"          # 임시저장: 미완성 데이터 허용
    SAVED = "saved"          # 저장: 정식 콘텐츠 데이터 저장 완료
    REGISTERED = "registered"  # 작품등록: 비공개, 공개 전 상태
    PUBLISHED = "published"  # 작품공개


class ContentDetail(BaseModel):
    """콘텐츠 상세 — 공개 메타 + 원작 도서관 요약(인물은 /canon/contents/{id}/characters)."""
    content_id: str
    author_uid: str
    author_nickname: str = ""
    title: str
    synopsis: str
    thumbnail_url: Optional[str] = None
    status: ContentStatus = ContentStatus.SAVED
    is_adult: bool
    is_appropriate: Optional[bool] = None
    avg_rating: float
    rating_count: int
    canon: dict = Field(default_factory=dict)


class EvalResponse(BaseModel):
    total: int
    originality: int
    immersion: int
    character_appeal: int
    interactivity: int
    is_nsfw: bool = False
    is_appropriate: bool = True
    is_published: bool
    is_featured: bool
    next_evaluation_at: Optional[datetime]
    message: str
    reason: str = ""
    copyright_flagged: bool = False   # 저작권 위반 의심 여부 (등록 차단 아님 — 경고 표시용)
    copyright_note: str = ""          # 의심 원작/근거


class RatingRequest(BaseModel):
    content_id: str
    score: int = Field(..., ge=1, le=5)


class ReportRequest(BaseModel):
    reason: str = Field(..., description="copyright / inappropriate / spam")
    description: str = Field(..., min_length=10, max_length=500)


class CommentCreateRequest(BaseModel):
    """덧글 — 작가가 켠 표면에서만 받는다. 길이 상한은 서비스와 같은 값이다."""
    body: str = Field(..., min_length=1, max_length=1000)


class CommentSettingsRequest(BaseModel):
    """어느 표면에 덧글을 받을 것인가. 둘 다 기본은 꺼짐이고, 켜는 것은 작가다."""
    author_page: bool = False
    work_pages: bool = False


class WorkVisibilityRequest(BaseModel):
    """발행물 공개 전환 — universe에서만 받는다(결정 28을 universe에 옮긴 것).

    전자책·웹툰·쇼츠가 같은 몸체를 쓴다. `Ebook…`이라는 이름으로 셋이 쓰면 이름이
    거짓말을 하므로 발행물 공통 이름으로 둔다.
    """
    is_public: bool


EbookVisibilityRequest = WorkVisibilityRequest
