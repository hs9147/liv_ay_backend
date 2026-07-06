"""고객센터 — 문의하기 / 신고하기 접수."""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db

router = APIRouter(prefix="/support", tags=["support"])

_VALID_TYPES = ("inquiry", "report")
_VALID_CATEGORIES = {
    "inquiry": ("payment", "bug", "account", "content", "other"),
    "report": ("adult", "hate", "spam", "copyright", "privacy", "other"),
}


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
