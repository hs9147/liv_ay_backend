"""
v2.5 씬 기반 구조 추출 - SSE 스트리밍 엔드포인트
POST /api/v1/content/extract-structure-stream
"""
import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.content import ContentStructureExtractRequest
from app.services.content_service import _get_tier_limits
from app.services.content_service import ContentService

router = APIRouter(prefix="/content", tags=["content-stream"])
logger = logging.getLogger(__name__)


@router.post("/extract-structure-stream")
async def extract_structure_stream(
    body: ContentStructureExtractRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    씬 분할 → 병렬 요약 → 순차 사건 결정 → 2차 분석을 SSE로 스트리밍.

    진행 이벤트:
      {"type":"progress","stage":"scene_extraction","accumulated_chars":N,"total_chars":M}
      {"type":"progress","stage":"event_determination","processed_scenes":n,"total_scenes":N}
      {"type":"progress","stage":"event_relationship"}
    완료 이벤트:
      {"type":"result","content_id":"...","scene_count":N,"event_count":M,"characters":[...]}
    오류 이벤트:
      {"type":"error","detail":"..."}
    """
    db = get_db()

    from app.models.monitor import RequestType
    from app.services.monitor_service import MonitorService
    monitor = MonitorService(db)
    try:
        monitor.check_and_increment(current_user.uid, RequestType.CONTENT_EXTRACT)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=str(e))

    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}
    limits = _get_tier_limits(user_data)
    max_characters = min(body.max_characters, limits["max_characters"])
    max_events = min(body.max_events, limits["max_events"])

    # 추출 전 content_id 확보 + title/synopsis/context 저장
    svc = ContentService(db)
    try:
        content_id, context_url = svc.prepare_extraction(
            uid=current_user.uid,
            title=body.title or "",
            synopsis=body.synopsis or "",
            context=body.context,
            content_id=body.content_id,
            user_data=user_data,
        )
    except (ValueError, PermissionError, RuntimeError) as e:
        raise HTTPException(status_code=403 if isinstance(e, PermissionError) else 400, detail=str(e))

    # 보석 1개 선차감 (SSE 시작 전 — 연결 해제 여부와 무관하게 과금)
    from app.services.credit_engine import CreditEngine
    from app.models.transaction import TransactionType
    credit = CreditEngine(db)
    try:
        credit.apply_gem(
            uid=current_user.uid,
            amount=-1,
            rate=0,
            tx_type=TransactionType.CONTENT_EXTRACT_STREAM,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="보석이 부족합니다. (1보석 필요)")

    progress_queue: asyncio.Queue = asyncio.Queue()

    async def _run() -> None:
        from app.services.scene_event_extract_service import SceneEventExtractService
        from app.services.rag_service import RagService
        extract_svc = SceneEventExtractService()
        success = False
        try:
            result = await extract_svc.extract_with_progress(
                context=body.context,
                title=body.title or "",
                synopsis=body.synopsis or "",
                max_characters=max_characters,
                max_events=max_events,
                progress_queue=progress_queue,
                source_language=body.source_language,
                content_id=content_id,
            )

            svc.auto_save_extraction(
                uid=current_user.uid,
                title=body.title or "",
                synopsis=body.synopsis or "",
                context=body.context,
                extraction_result=result,
                content_id=content_id,
                context_url=context_url,
            )

            # 씬 청크 Supabase 인덱싱 (실패해도 결과는 반환)
            try:
                rag_svc = RagService(db)
                await rag_svc.index_scene_chunks(content_id, result.get("scenes", []))
            except Exception as ie:
                logger.warning(f"Scene chunk indexing failed (non-fatal): {ie}")

            await progress_queue.put({
                "type": "result",
                "content_id": content_id,
                "scene_count": result.get("scene_count", 0),
                "event_count": result.get("event_count", 0),
                "character_count": result.get("character_count", 0),
            })
            success = True

        except Exception as e:
            logger.error(f"Scene extraction failed: {e}")
            # 추출 실패 시 선차감된 보석 1개 환불
            try:
                credit.apply_gem(
                    uid=current_user.uid,
                    amount=+1,
                    rate=0,
                    tx_type=TransactionType.CONTENT_EXTRACT_STREAM_REFUND,
                )
            except Exception as refund_err:
                logger.error(f"Gem refund failed for {current_user.uid}: {refund_err}")
            await progress_queue.put({"type": "error", "detail": str(e)})
        finally:
            monitor.log_request(current_user.uid, RequestType.CONTENT_EXTRACT, success=success)
            await progress_queue.put(None)  # sentinel

    asyncio.create_task(_run())

    async def event_generator():
        while True:
            item = await progress_queue.get()
            if item is None:
                break
            yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
