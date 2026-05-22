"""
관리자 전용 엔드포인트
- 서버 예산 현황
- 유저 사용량 조회
- 신고 처리
- 콘텐츠 강제 비공개
- 탈퇴 보류 계정 일괄 실행
- 일일 통계 롤오버 + 트렌딩 갱신 (Cloud Scheduler)
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional
from pydantic import BaseModel

logger = logging.getLogger(__name__)

from app.core.dependencies import get_admin_user, AuthenticatedUser
from app.core.firebase import get_db
from app.services.monitor_service import MonitorService
from app.services.trust_score_service import TrustScoreService
from app.services.temp_char_service import TempCharService
from app.services.user_service import UserService
from app.services.content_service import ContentService
from app.models.temp_character import TempCharCreateRequest

router = APIRouter(prefix="/admin", tags=["admin"])

def get_monitor_service() -> MonitorService:
    return MonitorService(get_db())

def get_trust_service() -> TrustScoreService:
    return TrustScoreService(get_db())

def get_temp_char_service() -> TempCharService:
    return TempCharService(get_db())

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
            "status": "registered",
            "is_hidden": True,
            "is_published": False,
            "is_featured": False,
            "is_trending": False,
        })
        return {"message": f"Content {content_id} hidden"}
    except Exception as e:
        logger.error(f"hide_content failed: content_id={content_id}, error={e}")
        raise HTTPException(status_code=500, detail="Internal server error")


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


# ── 신뢰 점수 / 어비징 관리 ────────────────────────────

@router.get("/trust/suspicious")
async def get_suspicious_signups(
    limit: int = 50,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """신뢰 점수 낙은 최근 가입 목록 (어드민 검토용)"""
    svc = get_trust_service()
    return {"items": svc.get_suspicious_signups(limit)}


@router.post("/trust/{uid}/restore")
async def restore_eligibility(
    uid: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """
    오탐(False Positive) 수동 복원
    실제 사람인데 낙은 신뢰 점수로 보상 차단된 경우
    """
    db = get_db()
    svc = get_trust_service()
    try:
        svc.restore_eligibility(db, uid, admin.uid)
        return {"message": f"Eligibility restored for {uid}"}
    except Exception as e:
        logger.error(f"restore_eligibility failed: uid={uid}, error={e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/trust/{uid}")
async def get_trust_info(
    uid: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """특정 유저의 신뢰 점수 예및 가입 로그 조회"""
    db = get_db()
    doc = db.collection("signup_logs").document(uid).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="No signup log found")
    return doc.to_dict()


# ── 탈퇴 보류 계정 일괄 실행 ───────────────────────────

@router.post("/execute-withdrawals")
async def execute_pending_withdrawals(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """
    탈퇴 보류 24시간 경과 계정 삭제 실행
    - Cloud Scheduler: 매시간 호출
    - withdraw_requested_at이 24시간 이상 경과한 계정 일괄 처리
    """
    db = get_db()
    svc = UserService(db)

    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    docs = (
        db.collection("users")
        .where("withdraw_requested_at", "<=", cutoff)
        .where("is_withdrawn", "==", False)
        .get()
    )

    processed = []
    errors = []
    for doc in docs:
        uid = doc.id
        try:
            svc.execute_withdraw(uid)
            processed.append(uid)
        except Exception as e:
            errors.append({"uid": uid, "error": str(e)})
            logger.error(f"execute_withdraw failed for {uid}: {e}")

    return {
        "processed": len(processed),
        "errors": len(errors),
        "processed_uids": processed,
        "error_details": errors,
    }


# ── 일일 통계 롤오버 + 트렌딩 갱신 ────────────────────

@router.post("/rotate-daily-stats")
async def rotate_daily_stats(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """
    매일 자정 Cloud Scheduler 호출
    - plays_today, new_users_today → plays_24h, new_users_24h 로 롤오버
    - is_trending 콘텐츠 일괄 점검 (활동 기준 충족 시 24h 연장, 미달 시 종료)
    - featured_until 만료된 콘텐츠 is_featured 해제
    """
    db = get_db()
    svc = ContentService(db)
    try:
        result = svc.rotate_daily_stats()
        return {"message": "Daily stats rotated", **result}
    except Exception as e:
        logger.error(f"rotate_daily_stats failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")
