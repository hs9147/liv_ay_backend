"""고객센터 — 문의하기 / 신고하기 접수."""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db

router = APIRouter(prefix="/support", tags=["support"])

_VALID_TYPES = ("inquiry", "report")


@router.post("/inquiry")
async def create_inquiry(
    body: dict,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    inquiry_type = body.get("type", "inquiry")
    if inquiry_type not in _VALID_TYPES:
        raise HTTPException(status_code=400, detail="type must be inquiry or report")
    content = (body.get("content") or "").strip()
    if len(content) < 5:
        raise HTTPException(status_code=400, detail="문의 내용을 입력해 주세요.")

    db = get_db()
    inquiry_id = str(uuid.uuid4())
    db.collection("support_inquiries").document(inquiry_id).set({
        "inquiry_id": inquiry_id,
        "uid": current_user.uid,
        "email": current_user.email,
        "type": inquiry_type,
        "content": content,
        "created_at": datetime.now(timezone.utc),
        "status": "open",
    })
    return {"inquiry_id": inquiry_id, "status": "open"}
