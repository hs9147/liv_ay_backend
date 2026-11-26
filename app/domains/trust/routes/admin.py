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
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from typing import Optional
from pydantic import BaseModel

logger = logging.getLogger(__name__)

from app.core.dependencies import get_admin_user, AuthenticatedUser
from app.core.firebase import get_db, get_bucket
from google.cloud.firestore_v1.base_query import FieldFilter
from app.shared.monitor_service import MonitorService
from app.domains.trust.services.trust_score_service import TrustScoreService
from app.shared.user_service import UserService
from app.domains.content.services.content_service import ContentService
from app.models.notice import NoticeCreateRequest, NoticeUpdateRequest

router = APIRouter(prefix="/admin", tags=["admin"])

def get_monitor_service() -> MonitorService:
    return MonitorService(get_db())

def get_trust_service() -> TrustScoreService:
    return TrustScoreService(get_db())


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
            "is_deleted": True,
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
        .where(filter=FieldFilter("withdraw_requested_at", "<=", cutoff))
        .where(filter=FieldFilter("is_withdrawn", "==", False))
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


# ── 평가 실패 콘텐츠 재평가 ───────────────────────────

@router.post("/eval/retry-failed")
async def retry_failed_evaluations(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """
    eval_status == "failed" 콘텐츠 재평가 (배치 최대 20건)
    - Cloud Scheduler 또는 수동 호출용
    - 쿨다운 중이거나 재평가도 실패한 건은 error_details에 남고
      eval_status가 "failed"로 유지되어 다음 배치에서 다시 시도된다
    - 재시도는 라우트 경유가 아니므로 작성자의 일일 쿼터를 소모하지 않는다
      (원 시도에서 이미 소모함)
    """
    db = get_db()
    svc = ContentService(db)
    docs = (
        db.collection("contents_private")
        .where(filter=FieldFilter("eval_status", "==", "failed"))
        .limit(20)
        .get()
    )

    processed = []
    errors = []
    for doc in docs:
        content_id = doc.id
        pub = db.collection("contents_public").document(content_id).get()
        author_uid = (pub.to_dict() or {}).get("author_uid")
        if not author_uid:
            errors.append({"content_id": content_id, "error": "author_uid not found"})
            continue
        try:
            await svc.evaluate_content(author_uid, content_id)
            processed.append(content_id)
        except Exception as e:
            errors.append({"content_id": content_id, "error": str(e)})
            logger.error(f"eval retry failed for {content_id}: {e}")

    return {
        "processed": len(processed),
        "errors": len(errors),
        "processed_ids": processed,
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


@router.post("/upload-image")
async def upload_admin_image(
    file: UploadFile = File(...),
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """공지사항용 사진 업로드 API"""
    if not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files are allowed")
    
    bucket = get_bucket()
    ext = file.filename.split(".")[-1] if "." in file.filename else "png"
    blob_path = f"notices/{uuid.uuid4()}.{ext}"
    blob = bucket.blob(blob_path)
    
    # GCS 업로드
    blob.upload_from_file(file.file, content_type=file.content_type)
    # Public URL 생성
    blob.make_public()
    return {"url": blob.public_url}


@router.post("/notices")
async def create_notice(
    req: NoticeCreateRequest,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """신규 공지사항 등록"""
    db = get_db()
    notice_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    
    doc_data = {
        "notice_id": notice_id,
        "title": req.title,
        "content": req.content,
        "thumbnail_url": req.thumbnail_url,
        "is_pinned": req.is_pinned,
        "created_at": now,
        "updated_at": now,
    }
    db.collection("notices").document(notice_id).set(doc_data)
    return doc_data


@router.put("/notices/{notice_id}")
async def update_notice(
    notice_id: str,
    req: NoticeUpdateRequest,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """공지사항 수정"""
    db = get_db()
    doc_ref = db.collection("notices").document(notice_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Notice not found")
        
    update_data = {}
    if req.title is not None:
        update_data["title"] = req.title
    if req.content is not None:
        update_data["content"] = req.content
    if req.thumbnail_url is not None:
        update_data["thumbnail_url"] = req.thumbnail_url
    if req.is_pinned is not None:
        update_data["is_pinned"] = req.is_pinned
        
    if update_data:
        update_data["updated_at"] = datetime.now(timezone.utc)
        doc_ref.update(update_data)
        
    updated_doc = doc_ref.get().to_dict()
    return updated_doc


@router.delete("/notices/{notice_id}")
async def delete_notice(
    notice_id: str,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """공지사항 삭제"""
    db = get_db()
    doc_ref = db.collection("notices").document(notice_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Notice not found")
        
    doc_ref.delete()
    return {"message": f"Notice {notice_id} deleted"}


@router.patch("/android-version")
async def update_android_version(
    body: dict,
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """안드로이드 최신/최소 지원 버전 설정 (앱 업데이트 안내용)"""
    update = {
        k: body[k]
        for k in ("latest_version", "min_version", "store_url")
        if k in body
    }
    if not update:
        raise HTTPException(status_code=400, detail="No valid fields provided")
    get_db().collection("app_config").document("android").set(update, merge=True)
    return {"message": "Android version config updated"}




@router.get("/self-model")
async def get_self_model_status(
    admin: AuthenticatedUser = Depends(get_admin_user),
):
    """자체 모델(Ollama) 상태 — 앱의 어드민 설정에서 켜기 전에 본다.
    어드민이 아니면 403이라, 앱은 이 응답으로 설정 칸을 보일지 정한다."""
    from app.shared import self_model
    from app.shared.moderation_service import nsfw_unfiltered
    # 성인 모델 후보는 NSFW 필터를 해제한 어드민에게만 고를 거리로 보인다
    return await self_model.status(adult_ok=nsfw_unfiltered(get_db(), admin.uid))
