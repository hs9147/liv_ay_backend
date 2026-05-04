"""
관리자 전용 엔드포인트
- 서버 예산 현황
- 유저 사용량 조회
- 신고 처리
- 콘텐츠 강제 비공개
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional

from app.core.dependencies import get_admin_user, AuthenticatedUser
from app.core.firebase import get_db
from app.services.monitor_service import MonitorService
from app.services.trust_score_service import TrustScoreService
from app.services.temp_char_service import TempCharService
from app.models.temp_character import TempCharCreateRequest
from app.services.temp_character_service import TempCharacterService
from pydantic import BaseModel
from typing import Optional

router = APIRouter(prefix="/admin", tags=["admin"])


def get_monitor_service() -> MonitorService:
    return MonitorService(get_db())


def get_trust_service() -> TrustScoreService:
    return TrustScoreService(get_db())


def get_temp_char_service() -> TempCharService:
    return TempCharService(get_db())

    return MonitorService(get_db())


@router.get("/budget")
async def get_server_budget(
    date: Optional[str] = Query(default=None, description="YYYY-MM-DD (기본: 오늘)"),
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """서버 전체 일일 예산 현황"""
    svc = get_monitor_service()
    return svc.get_server_status(date)


@router.get("/usage/{uid}")
async def get_user_usage(
    uid: str,
    date: Optional[str] = Query(default=None),
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """특정 유저의 일일 사용량"""
    svc = get_monitor_service()
    return svc.get_user_usage(uid, date)


@router.get("/my-usage")
async def get_my_usage(
    current_user: AuthenticatedUser = Depends(get_admin_user),
):
    """내 사용량 (관리자 자신)"""
    svc = get_monitor_service()
    return svc.get_user_usage(current_user.uid)


@router.post("/content/{content_id}/hide")
async def hide_content(
    content_id: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """신고 확인 후 콘텐츠 강제 비공개"""
    db = get_db()
    try:
        db.collection("contents_public").document(content_id).update({
            "is_hidden": True,
            "is_published": False,
            "is_featured": False,
            "is_trending": False,
        })
        return {"message": f"Content {content_id} hidden"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/reports/{report_id}")
async def update_report(
    report_id: str,
    status: str = Query(..., description="confirmed | dismissed"),
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """신고 상태 업데이트"""
    if status not in ("confirmed", "dismissed"):
        raise HTTPException(status_code=400, detail="Invalid status")

    db = get_db()
    db.collection("reports").document(report_id).update({"status": status})
    return {"message": f"Report {report_id} → {status}"}


# ── 신뢰 점수 / 어뷰징 관리 ──────────────────────────────

@router.get("/trust/suspicious")
async def get_suspicious_signups(
    limit: int = 50,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """신뢰 점수 낮은 최근 가입 목록 (어드민 검토용)"""
    svc = get_trust_service()
    return {"items": svc.get_suspicious_signups(limit)}


@router.post("/trust/{uid}/restore")
async def restore_eligibility(
    uid: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """
    오탐(False Positive) 수동 복원
    실제 사람인데 낮은 신뢰 점수로 보상 차단된 경우
    """
    db = get_db()
    svc = get_trust_service()
    try:
        svc.restore_eligibility(db, uid, admin.uid)
        return {"message": f"Eligibility restored for {uid}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/trust/{uid}")
async def get_trust_info(
    uid: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """특정 유저의 신뢰 점수 및 가입 로그 조회"""
    db = get_db()
    doc = db.collection("signup_logs").document(uid).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="No signup log found")
    return doc.to_dict()


# ── 임시 캐릭터 풀 관리 ──────────────────────────────────

class TempCharAddRequest(BaseModel):
    temp_char_id: str
    gender: str   # male | female | unknown
    role: str     # noble | merchant | soldier | ...
    image_url: str
    description: str


def get_temp_char_service() -> TempCharacterService:
    return TempCharacterService(get_db())


@router.get("/temp-chars")
async def list_temp_chars(
    gender: Optional[str] = None,
    role: Optional[str] = None,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """임시 캐릭터 풀 목록 조회"""
    svc = get_temp_char_service()
    return {"items": svc.list_pool(gender, role)}


@router.post("/temp-chars", status_code=201)
async def add_temp_char(
    body: TempCharAddRequest,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """임시 캐릭터 풀 등록"""
    svc = get_temp_char_service()
    result = svc.add_to_pool(
        temp_char_id=body.temp_char_id,
        gender=body.gender,
        role=body.role,
        image_url=body.image_url,
        description=body.description,
    )
    return {"message": "등록 완료", "item": result}


@router.delete("/temp-chars/{temp_char_id}")
async def deactivate_temp_char(
    temp_char_id: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """임시 캐릭터 비활성화"""
    svc = get_temp_char_service()
    svc.deactivate(temp_char_id)
    return {"message": f"{temp_char_id} deactivated"}


@router.post("/temp-chars/cache/clear")
async def clear_temp_char_cache(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """인메모리 캐시 초기화 (풀 업데이트 후 즉시 반영)"""
    svc = get_temp_char_service()
    svc.clear_cache()
    return {"message": "Cache cleared"}


# ── 임시 캐릭터 풀 관리 ────────────────────────────────────

@router.get("/temp-chars")
async def list_temp_chars(
    gender: Optional[str] = None,
    role_id: Optional[str] = None,
    char_type: Optional[str] = None,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """임시 캐릭터 풀 목록 조회"""
    svc = get_temp_char_service()
    return {"items": svc.list_pool(gender, role_id, char_type)}


@router.post("/temp-chars")
async def add_temp_char(
    body: TempCharCreateRequest,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """임시 캐릭터 풀에 새 항목 추가"""
    svc = get_temp_char_service()
    pool_id = svc.add_to_pool(body.model_dump())
    return {"message": "추가되었습니다.", "pool_id": pool_id}


@router.delete("/temp-chars/{pool_id}")
async def deactivate_temp_char(
    pool_id: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """임시 캐릭터 비활성화"""
    svc = get_temp_char_service()
    svc.deactivate(pool_id)
    return {"message": f"{pool_id} 비활성화되었습니다."}


@router.post("/temp-chars/reload")
async def reload_temp_char_pool(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """임시 캐릭터 인메모리 캐시 강제 갱신"""
    svc = get_temp_char_service()
    svc.reload_pool()
    return {"message": "캐시가 갱신되었습니다.", "count": len(svc._pool_cache)}
