"""고객센터 — 문의하기 / 신고하기 접수."""
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db

router = APIRouter(prefix="/support", tags=["support"])

_VALID_TYPES = ("inquiry", "report")
_VALID_CATEGORIES = {
    "inquiry": ("payment", "bug", "account", "content", "other"),
    "report": ("adult", "hate", "spam", "copyright", "privacy", "other"),
}
_SUPPORTED_NOTICE_LOCALES = ("ko", "en", "ja", "zh")


def _localized_notice_text(data: dict, lang: str) -> tuple[Optional[str], Optional[str]]:
    """translations[lang]이 있으면 사용, 없으면 translations['ko'] 또는 원본 title/content로 폴백."""
    translations = data.get("translations") or {}
    locale_data = translations.get(lang) or translations.get("ko") or {}
    title = locale_data.get("title") or data.get("title")
    content = locale_data.get("content") or data.get("content")
    return title, content


@router.post("/inquiry")
async def create_inquiry(
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    inquiry_type = body.get("type", "inquiry")
    if inquiry_type not in _VALID_TYPES:
        raise HTTPException(status_code=400, detail="type must be inquiry or report")
    category = (body.get("category") or "").strip()
    if category not in _VALID_CATEGORIES[inquiry_type]:
        raise HTTPException(status_code=400, detail={"code": "SUPPORT_CATEGORY_REQUIRED", "params": {}})
    content = (body.get("content") or "").strip()
    if len(content) < 5:
        raise HTTPException(status_code=400, detail={"code": "SUPPORT_CONTENT_TOO_SHORT", "params": {"min_length": 5}})

    db = get_db()
    inquiry_id = str(uuid.uuid4())
    db.collection("support_inquiries").document(inquiry_id).set({
        "inquiry_id": inquiry_id,
        "uid": current_user.uid,
        "email": current_user.email,
        "type": inquiry_type,
        "category": category,
        "content": content,
        "created_at": datetime.now(timezone.utc),
        "status": "open",
    })
    return {"inquiry_id": inquiry_id, "status": "open"}


@router.get("/notices")
async def get_notices(
    limit: int = Query(default=20, le=100),
    offset: int = Query(default=0),
    lang: str = Query(default="ko"),
):
    """공지사항 목록 조회 (is_pinned 내림차순, created_at 내림차순 정렬)"""
    if lang not in _SUPPORTED_NOTICE_LOCALES:
        lang = "ko"
    db = get_db()
    docs = list(db.collection("notices").stream())
    
    # Python 메모리 정렬 (is_pinned가 True이면 0, False이면 1로 하여 오름차순 => Pinned가 상단)
    # 그 후 created_at 내림차순으로 정렬
    def sort_key(doc):
        data = doc.to_dict() or {}
        is_pinned = data.get("is_pinned", False)
        created_at = data.get("created_at")
        ts = created_at.timestamp() if isinstance(created_at, datetime) else 0
        return (0 if is_pinned else 1, -ts)
        
    docs.sort(key=sort_key)
    
    # 페이지네이션 슬라이스
    sliced_docs = docs[offset:offset+limit]
    
    items = []
    for doc in sliced_docs:
        data = doc.to_dict() or {}
        title, content = _localized_notice_text(data, lang)
        created_at = data.get("created_at")
        updated_at = data.get("updated_at")
        items.append({
            "notice_id": data.get("notice_id"),
            "title": title,
            "content": content,
            "thumbnail_url": data.get("thumbnail_url"),
            "is_pinned": data.get("is_pinned", False),
            "created_at": created_at.isoformat() if isinstance(created_at, datetime) else None,
            "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else None,
        })

    return {"items": items, "total": len(docs)}


@router.get("/notices/latest")
async def get_latest_notice(lang: str = Query(default="ko")):
    """최신 공지사항 1개 조회 (홈 화면 노출용)"""
    if lang not in _SUPPORTED_NOTICE_LOCALES:
        lang = "ko"
    db = get_db()
    docs = list(db.collection("notices").stream())
    if not docs:
        return {"notice": None}
        
    def sort_key(doc):
        data = doc.to_dict() or {}
        is_pinned = data.get("is_pinned", False)
        created_at = data.get("created_at")
        ts = created_at.timestamp() if isinstance(created_at, datetime) else 0
        return (0 if is_pinned else 1, -ts)
        
    docs.sort(key=sort_key)
    latest_doc = docs[0].to_dict()
    title, content = _localized_notice_text(latest_doc, lang)

    created_at = latest_doc.get("created_at")
    updated_at = latest_doc.get("updated_at")

    return {
        "notice": {
            "notice_id": latest_doc.get("notice_id"),
            "title": title,
            "content": content,
            "thumbnail_url": latest_doc.get("thumbnail_url"),
            "is_pinned": latest_doc.get("is_pinned", False),
            "created_at": created_at.isoformat() if isinstance(created_at, datetime) else None,
            "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else None,
        }
    }


@router.get("/android-version")
async def get_android_version():
    """안드로이드 최신/최소 지원 버전 조회 (앱 업데이트 안내용)"""
    db = get_db()
    doc = db.collection("app_config").document("android").get()
    data = doc.to_dict() if doc.exists else {}
    return {
        "latest_version": data.get("latest_version"),
        "min_version": data.get("min_version"),
        "store_url": data.get("store_url"),
    }


@router.get("/notices/{notice_id}")
async def get_notice_detail(notice_id: str, lang: str = Query(default="ko")):
    """공지사항 상세 조회"""
    if lang not in _SUPPORTED_NOTICE_LOCALES:
        lang = "ko"
    db = get_db()
    doc = db.collection("notices").document(notice_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Notice not found")

    data = doc.to_dict() or {}
    title, content = _localized_notice_text(data, lang)
    created_at = data.get("created_at")
    updated_at = data.get("updated_at")

    return {
        "notice_id": data.get("notice_id"),
        "title": title,
        "content": content,
        "thumbnail_url": data.get("thumbnail_url"),
        "is_pinned": data.get("is_pinned", False),
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else None,
        "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else None,
    }
