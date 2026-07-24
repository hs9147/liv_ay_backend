"""
v2.5 씬 기반 구조 추출 - 백그라운드 실행 + Firestore 구독
POST /api/v1/content/extract-structure-async
"""
import asyncio
import json
import logging
import time
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import StreamingResponse

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.models.content import ContentStructureExtractRequest, EpisodeGenerateRequest, EpisodeRegenerateRequest
from app.domains.content.services.content_service import _get_tier_limits, _now
from app.domains.content.services.content_service import ContentService, ExtractionInProgressError
from app.domains.content.services.scene_event_extract_service import _get_char_ref

router = APIRouter(prefix="/content", tags=["content-stream"])
logger = logging.getLogger(__name__)

# content_id → 진행 중인 추출 백그라운드 태스크. 취소 요청이 같은 인스턴스에서
# 처리되는 경우, Firestore 플래그(다음 단계 경계에서 확인)를 기다리지 않고
# asyncio.Task.cancel()로 실행 중인 AI 호출까지 즉시 중단시키는 데 쓰인다.
# (인스턴스별 메모리이므로 취소 요청이 다른 인스턴스로 갈 경우엔 적용되지 않고,
# 기존 Firestore 플래그 확인 경로로 자연히 폴백된다.)
_extraction_tasks: dict[str, asyncio.Task] = {}

# content_id → 최신 추출 진행 상황(progress_queue의 최신 이벤트). Firestore 구독
# 대신 클라이언트가 /extraction/progress를 롱폴링으로 호출해 읽어간다.
# 진행 상황은 이 딕셔너리 하나만 유지되므로(직전 값을 덮어씀), 조회 시점의 값을
# 기준으로 "바뀌었는지"만 비교하면 두 폴링 사이에 순간적으로 지나간 단계(예:
# event_relationship)가 조회 시점 스냅샷에는 이미 반영돼 있어 변화 없음으로
# 오인되어 유실될 수 있다. 이를 막기 위해 이벤트마다 단조 증가하는 _seq를 붙이고,
# 클라이언트가 마지막으로 확인한 _seq를 보내 그 값과 다를 때만 반환한다.
# _extraction_owner는 그 조회 요청의 소유자 확인용(Firestore 조회 없이 메모리로 확인).
# 모두 인스턴스별 메모리이므로, 조회 요청이 추출을 실행 중인 인스턴스와 다른
# 인스턴스로 가면 못 찾을 수 있다 — Cloud Run은 요청을 특정 인스턴스에 고정하지
# 않으므로, 이 경우 클라이언트가 재호출을 반복하면 결국 같은 인스턴스로 갈 수 있다.
_extraction_progress: dict[str, dict] = {}
_extraction_seq: dict[str, int] = {}
_extraction_owner: dict[str, str] = {}

# 진행 조회는 최대한 연결을 유지하다가(롱폴링) 이 시간 안에 새 이벤트가 없으면 그때
# 반환한다. Cloud Run 요청 timeout(100s)보다 여유 있게 짧게 잡는다.
_LONG_POLL_TIMEOUT = 80.0
_LONG_POLL_CHECK_INTERVAL = 0.5


def _clamp_int(value, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _start_paid_extraction(
    db,
    body: ContentStructureExtractRequest,
    current_user: AuthenticatedUser,
) -> tuple[str, asyncio.Queue]:
    """상세 추출 공통 준비(사용량 체크·content_id 확보·보석 차감) 후 추출 백그라운드
    태스크를 시작한다. 진행/결과/오류 이벤트는 반환된 큐로 전달되며 None이 종료 신호.
    """
    from app.models.monitor import RequestType
    from app.shared.monitor_service import MonitorService
    monitor = MonitorService(db)
    try:
        monitor.check_and_increment(current_user.uid, RequestType.CONTENT_EXTRACT)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))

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
    except ExtractionInProgressError as e:
        raise HTTPException(status_code=409, detail=error_detail(e))
    except (ValueError, PermissionError, RuntimeError) as e:
        raise HTTPException(status_code=403 if isinstance(e, PermissionError) else 400, detail=error_detail(e))
    svc.set_extracting_flag(content_id, True)

    _extraction_owner[content_id] = current_user.uid
    # 이전 추출의 result/error가 남아 있으면 클라이언트가 즉시 완료로 오인하므로 초기화
    _extraction_seq[content_id] = 0
    _extraction_progress[content_id] = {
        "type": "progress",
        "stage": "scene_extraction",
        "accumulated_chars": 0,
        "total_chars": len(body.context),
        "_seq": 0,
    }

    from google.cloud.firestore_v1 import DELETE_FIELD
    try:
        pub_ref = db.collection("contents_public").document(content_id)
        pub_ref.update({"extraction_final_event": DELETE_FIELD})
    except Exception:
        pass

    # 보석 2개 선차감 (SSE 시작 전 — 연결 해제 여부와 무관하게 과금)
    from app.shared.credit_engine import CreditEngine
    from app.models.transaction import TransactionType
    credit = CreditEngine(db)
    try:
        credit.apply_gem(
            uid=current_user.uid,
            amount=-2,
            rate=0,
            tx_type=TransactionType.CONTENT_EXTRACT_STREAM,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail={"code": "INSUFFICIENT_GEMS", "params": {"required": 2}})

    progress_queue: asyncio.Queue = asyncio.Queue()

    async def _run() -> None:
        from app.domains.content.services.scene_event_extract_service import SceneEventExtractService, ExtractionCancelledError
        from app.shared.rag_service import RagService
        extract_svc = SceneEventExtractService()
        success = False
        try:
            # 성인 콘텐츠는 모더레이션 건너뜀 — 이미 연령 인증된 사용자이므로
            # prohibited 수준 위반은 AI 생성 단계에서 별도로 차단된다.
            if not body.is_adult:
                from app.domains.trust.services.moderation_service import check_text
                mod = await check_text(
                    db, current_user.uid, "content_context",
                    f"{body.title or ''}\n{body.synopsis or ''}\n{body.context}",
                    is_adult=False, content_id=content_id,
                )
                if not mod.allowed:
                    credit.apply_gem(
                        uid=current_user.uid, amount=2, rate=0,
                        tx_type=TransactionType.CONTENT_EXTRACT_STREAM_REFUND,
                    )
                    svc.set_extracting_flag(content_id, False)
                    await progress_queue.put({
                        "type": "error", "detail": "CONTENT_MODERATION_BLOCKED",
                        "categories": [
                            {"key": d.key, "confidence": d.confidence}
                            for d in mod.category_details
                        ],
                    })
                    return

            result = await extract_svc.extract_with_progress(
                context=body.context,
                title=body.title or "",
                synopsis=body.synopsis or "",
                genre=body.genre or "",
                era=body.era or "",
                max_characters=max_characters,
                max_events=max_events,
                progress_queue=progress_queue,
                source_language=body.source_language,
                content_id=content_id,
                is_adult=body.is_adult,
                db=db,
            )

            svc.auto_save_extraction(
                uid=current_user.uid,
                title=body.title or "",
                synopsis=body.synopsis or "",
                context=body.context,
                extraction_result=result,
                content_id=content_id,
                context_url=context_url,
                era=body.era,
                genre=body.genre,
                background_description=body.background_description,
                is_adult=body.is_adult,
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

        except ExtractionCancelledError as e:
            # 사용자가 직접 취소한 경우 — 실행 중이던 AI 호출 비용은 환불하지 않는다.
            logger.info(f"Extraction cancelled by user for content {content_id}: {e}")
            svc.set_extracting_flag(content_id, False)
            await progress_queue.put({"type": "error", "detail": str(e)})
        except asyncio.CancelledError:
            # task.cancel()로 실행 중인 AI 호출 도중에 즉시 중단된 경우.
            # (asyncio.CancelledError는 BaseException이라 아래 Exception 절에 안 걸린다.)
            logger.info(f"Extraction task cancelled (in-flight call aborted) for content {content_id}")
            svc.set_extracting_flag(content_id, False)
            await progress_queue.put({"type": "error", "detail": "사용자가 추출을 취소했습니다."})
        except Exception as e:
            logger.error(f"Scene extraction failed: {e}")
            # 추출 실패 시 선차감된 보석 2개 환불 (사용자 취소는 위 절에서 제외 — 환불 안 함)
            from app.shared.credit_guard import refund_credit
            refund_credit(credit, current_user.uid, 2, "gem", TransactionType.CONTENT_EXTRACT_STREAM_REFUND)
            svc.set_extracting_flag(content_id, False)
            await progress_queue.put({"type": "error", "detail": str(e)})
        finally:
            monitor.log_request(current_user.uid, RequestType.CONTENT_EXTRACT, success=success)
            await progress_queue.put(None)  # sentinel
            _extraction_tasks.pop(content_id, None)

    _extraction_tasks[content_id] = asyncio.create_task(_run())
    return content_id, progress_queue


@router.post("/extract-structure-async")
async def extract_structure_async(
    body: ContentStructureExtractRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    상세 추출을 백그라운드로 시작하고 즉시 content_id를 반환한다.
    진행 상황은 Firestore 구독이 아니라 서버 메모리(_extraction_progress)에 보관되며,
    클라이언트는 GET /{content_id}/extraction/progress를 롱폴링으로 호출해 조회한다
    (새 이벤트가 생기거나 시간 만료될 때까지 연결을 유지하다 응답). 이 시작 호출
    자체는 HTTP 연결을 유지하지 않으므로 Cloud Run 요청 timeout(--timeout)의 영향을
    받지 않는다.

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
    content_id, progress_queue = _start_paid_extraction(db, body, current_user)

    pub_ref = db.collection("contents_public").document(content_id)
    _MIN_HEARTBEAT_INTERVAL = 1.0  # 만료 판정용 하트비트 쓰기 최소 간격(초)

    async def _pump_progress() -> None:
        last_heartbeat_at = 0.0
        while True:
            item = await progress_queue.get()
            if item is None:
                break
            _extraction_seq[content_id] = _extraction_seq.get(content_id, 0) + 1
            _extraction_progress[content_id] = {**item, "_seq": _extraction_seq[content_id]}
            is_final = item.get("type") in ("result", "error")
            now = time.monotonic()
            if not is_final and now - last_heartbeat_at < _MIN_HEARTBEAT_INTERVAL:
                continue
            last_heartbeat_at = now
            try:
                updates: dict = {"extraction_last_progress_at": _now()}
                if is_final:
                    updates["extraction_final_event"] = {**item, "_seq": _extraction_seq[content_id]}
                await asyncio.to_thread(pub_ref.update, updates)
            except Exception as e:
                logger.warning(f"Extraction heartbeat write failed for {content_id}: {e}")

    asyncio.create_task(_pump_progress())
    return {"content_id": content_id, "status": "started"}


@router.get("/{content_id}/extraction/progress")
async def get_extraction_progress(
    content_id: str,
    since_seq: int = -1,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """상세 추출 진행 상황 조회(롱폴링). 클라이언트가 마지막으로 받은 이벤트의 _seq를
    since_seq로 보내면, 그보다 큰 _seq(새 이벤트)가 생기거나 완료(result/error)될 때까지
    최대 _LONG_POLL_TIMEOUT초 동안 연결을 유지하다 반환한다. 조회 시점의 스냅샷을
    기준으로 비교하면 두 폴링 사이에 순간적으로 지나간 단계가 유실될 수 있어(다음
    폴링의 기준값이 이미 그 단계로 앞서 있으므로 "변화 없음"으로 오인됨), 클라이언트가
    실제로 마지막으로 본 _seq를 명시적으로 전달받아 비교한다. 그동안 새 이벤트가 없으면
    시간 만료 시 그 상태를 그대로 반환한다. 이 호출이 타임아웃되거나 실패해도 클라이언트는
    그냥 다시 호출하면 된다(마지막으로 받은 _seq를 그대로 재전달하면 됨).

    인스턴스 재시작으로 인메모리 진행 상황이 소실된 경우, Firestore에 기록된
    extraction_final_event를 반환해 최종 완료/오류가 유실되지 않도록 한다."""
    # 인메모리에 있으면 롱폴링으로 대기
    if _extraction_owner.get(content_id) == current_user.uid:
        deadline = time.monotonic() + _LONG_POLL_TIMEOUT
        while True:
            current = _extraction_progress.get(content_id)
            if current and (current.get("_seq", 0) != since_seq or current.get("type") in ("result", "error")):
                return current
            if time.monotonic() >= deadline:
                return current or {
                    "type": "progress", "stage": "scene_extraction",
                    "accumulated_chars": 0, "total_chars": 0,
                }
            await asyncio.sleep(_LONG_POLL_CHECK_INTERVAL)

    # 인메모리에 없음 — Firestore 확인 (인스턴스 재시작 또는 다른 인스턴스에서 실행 중)
    db = get_db()
    pub_doc = await asyncio.to_thread(
        db.collection("contents_public").document(content_id).get
    )
    if not pub_doc.exists:
        raise HTTPException(status_code=404, detail="Extraction not found")
    pub_data = pub_doc.to_dict() or {}
    if pub_data.get("author_uid") != current_user.uid:
        raise HTTPException(status_code=404, detail="Extraction not found")
    final_event = pub_data.get("extraction_final_event")
    if final_event:
        return final_event
    # 다른 인스턴스에서 진행 중이면 빈 진행 상태로 응답 (클라이언트 에러 카운트 방지)
    from app.domains.content.services.content_service import _is_extraction_stale
    if pub_data.get("is_extracting") and not _is_extraction_stale(pub_data):
        return {
            "type": "progress", "stage": "scene_extraction",
            "accumulated_chars": 0, "total_chars": 0, "_seq": 0,
        }
    raise HTTPException(status_code=404, detail="Extraction not found")


@router.post("/{content_id}/extraction/cancel")
async def cancel_extraction(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """진행 중인 상세 추출에 취소를 요청한다.
    취소 요청을 처리하는 인스턴스가 추출을 실행 중인 인스턴스와 같다면
    실행 중인 AI 호출까지 즉시 중단하고(asyncio.Task.cancel()), 그렇지 않다면
    (다른 인스턴스에서 실행 중) 다음 단계 경계에서 확인 후 중단된다.
    보석 환불과 is_extracting 해제는 두 경우 모두 그 시점의 오류 처리 경로가 담당한다."""
    db = get_db()
    svc = ContentService(db)
    try:
        svc.request_extraction_cancel(current_user.uid, content_id)
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=403 if isinstance(e, PermissionError) else 404, detail=error_detail(e))
    task = _extraction_tasks.get(content_id)
    if task is not None and not task.done():
        task.cancel()
    return {"status": "cancel_requested"}


@router.post("/generate-episode-stream")
async def generate_episode_stream(
    body: EpisodeGenerateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    db = get_db()

    from app.models.monitor import RequestType
    from app.shared.monitor_service import MonitorService
    monitor = MonitorService(db)
    try:
        monitor.check_and_increment(current_user.uid, RequestType.EPISODE_GENERATE)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))

    user_data = db.collection("users").document(current_user.uid).get().to_dict() or {}

    svc = ContentService(db)
    content_id = body.content_id
    context_url = ""

    if content_id:
        pub_doc = db.collection("contents_public").document(content_id).get()
        if not pub_doc.exists:
            raise HTTPException(status_code=404, detail="Content not found")
        pub_doc_data = pub_doc.to_dict() or {}
        if pub_doc_data.get("author_uid") != current_user.uid:
            raise HTTPException(status_code=403, detail="Not your content")
        content_is_adult = pub_doc_data.get("is_adult", False)
    else:
        content_is_adult = body.is_adult
        try:
            content_id, context_url = svc.prepare_extraction(
                uid=current_user.uid,
                title=body.title or "",
                synopsis=body.synopsis or "",
                context="",
                content_id=None,
                user_data=user_data,
            )
        except (ValueError, PermissionError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=error_detail(e))

    from app.shared.credit_engine import CreditEngine
    from app.models.transaction import TransactionType
    credit = CreditEngine(db)
    try:
        credit.apply_gem(
            uid=current_user.uid,
            amount=-1,
            rate=0,
            tx_type=TransactionType.EPISODE_GENERATE,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail={"code": "INSUFFICIENT_GEMS", "params": {"required": 1}})

    progress_queue: asyncio.Queue = asyncio.Queue()

    async def _run() -> None:
        from app.domains.game.services.episode_gen_service import EpisodeGenService
        from datetime import datetime, timezone
        ep_svc = EpisodeGenService()
        success = False
        ep_embedding_task = None
        try:
            priv_doc = db.collection("contents_private").document(content_id).get()
            priv_data = priv_doc.to_dict() or {}
            existing_characters = priv_data.get("characters", [])
            existing_events = priv_data.get("events", [])
            existing_episodes = priv_data.get("episodes", [])

            from app.domains.content.services.content_service import _download_context_from_storage
            existing_context = _download_context_from_storage(priv_data.get("context_storage_url", ""))

            char_names = [
                (c.get("static") or {}).get("name", "") or c.get("name", "")
                for c in existing_characters
            ]
            char_names = [n for n in char_names if n]

            event_summaries = [
                {"name": e.get("name", ""), "description": e.get("description", "")}
                for e in existing_events
            ]

            await progress_queue.put({"type": "progress", "stage": "generating"})

            recent_context = existing_context[-2000:] if len(existing_context) > 2000 else existing_context

            result = await ep_svc.generate_episode(
                synopsis=body.synopsis,
                era=body.era,
                background_description=body.background_description,
                episode_number=body.episode_number,
                characters=existing_characters,
                previous_events=event_summaries,
                user_direction=body.user_direction,
                source_language=body.source_language,
                recent_context=recent_context,
                existing_character_names=char_names,
                is_adult=content_is_adult,
            )

            episode_text = result.get("episode_text", "")
            episode_title = (result.get("episode_title") or "").strip()
            ai_event = result.get("event") or {}
            new_chars = result.get("new_characters") or []
            new_rels = result.get("relationships") or []

            # episode_number은 삭제 시 재정렬되어 재사용될 수 있으므로 episode_id/event_id는
            # 별도 uuid로 발급해 기존(삭제되지 않고 남은) 에피소드/이벤트와 충돌하지 않게 한다.
            event_id = f"ev_{uuid.uuid4().hex[:8]}"
            event = {
                "event_id": event_id,
                "name": ai_event.get("name", f"에피소드 {body.episode_number} 사건"),
                "summary": ai_event.get("summary", ""),
                "priority": _clamp_int(ai_event.get("priority"), 0, 3, 1),
                "required_characters": ai_event.get("required_characters", []),
                "forbidden_characters": ai_event.get("forbidden_characters", []),
                "character_states": [
                    {
                        "character_name": s.get("character_name", ""),
                        "stat": s.get("stat", ""),
                        "min_value": _clamp_int(s.get("min_value"), 0, 100, 0),
                        "max_value": _clamp_int(s.get("max_value"), 0, 100, 100),
                    }
                    for s in ai_event.get("character_states", []) if s.get("character_name")
                ],
                "character_relations": [
                    {
                        "char_a": r.get("char_a", ""),
                        "char_b": r.get("char_b", ""),
                        "relation": r.get("relation", ""),
                        "min_value": _clamp_int(r.get("min_value"), 0, 100, 0),
                        "max_value": _clamp_int(r.get("max_value"), 0, 100, 100),
                    }
                    for r in ai_event.get("character_relations", []) if r.get("char_a") and r.get("char_b")
                ],
                "character_locations": [
                    {"character_name": loc.get("character_name", ""), "location_keyword": loc.get("location_keyword", "")}
                    for loc in ai_event.get("character_locations", []) if loc.get("character_name")
                ],
                "current_time": ai_event.get("current_time", ""),
                "event_results": ai_event.get("event_results", []),
                "stage_range": [_clamp_int(v, 0, 6, 1) for v in (ai_event.get("stage_range") or [])],
                "world_state": ai_event.get("world_state") or {},
            }

            header = f"### {episode_title}\n\n" if episode_title else ""
            char_offset = (len(existing_context) + 2 if existing_context else 0) + len(header)
            block = header + episode_text
            new_context = (existing_context + "\n\n" + block).strip() if existing_context else block

            ep_id = f"ep_{uuid.uuid4().hex[:8]}"
            episode_meta = {
                "episode_id": ep_id,
                "episode_number": body.episode_number,
                "title": episode_title,
                "event_id": event_id,
                "char_offset": char_offset,
                "char_length": len(episode_text),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }

            updated_episodes = existing_episodes + [episode_meta]
            game_event = {
                "event_id": event_id,
                "name": event["name"],
                "description": event["summary"],
                "priority": event["priority"],
                "allow_repeat": False,
                "stage_range": event.get("stage_range", []),
                "first_occurrence_condition": None,
                "triggers": {
                    "current_time": event.get("current_time", ""),
                    "event_stages": [],
                    "event_results": event.get("event_results", []),
                    "required_characters": event.get("required_characters", []),
                    "forbidden_characters": event.get("forbidden_characters", []),
                    "character_locations": event.get("character_locations", []),
                    "character_states": event.get("character_states", []),
                    "character_relations": event.get("character_relations", []),
                },
                "world_state": event.get("world_state") or {},
            }
            updated_events = existing_events + [game_event]

            merged_characters = list(existing_characters)
            existing_names = {(c.get("static") or {}).get("name", "") for c in existing_characters}
            characters_added = []
            for nc in new_chars:
                nc_name = _get_char_ref(nc)
                if nc_name and nc_name not in existing_names:
                    from app.domains.content.services.content_service import _new_char_id
                    s = nc.get("static") or {}
                    b = nc.get("behavioral") or {}
                    voice_tone = s.get("voice_tone")
                    char_dict = {
                        "character_id": _new_char_id(),
                        "static": {
                            "name": nc_name,
                            "intro": s.get("intro", ""),
                            "titles": [],
                            "gender": s.get("gender", "unknown"),
                            "age_group": s.get("age_group"),
                            "voice_profile": {"tone": voice_tone, "pitch": 0.0, "speed": 1.0} if voice_tone else None,
                            "race": s.get("race", ""),
                            "personality": s.get("personality", ""),
                            "job": s.get("job", ""),
                            "appearance": s.get("appearance", ""),
                            "atmosphere": s.get("atmosphere", ""),
                            "speech_style": s.get("speech_style", ""),
                            "talent": s.get("talent", ""),
                        },
                        "behavioral": {
                            "background": b.get("background", ""),
                            "values": b.get("values", ""),
                            "restrictions": b.get("restrictions", ""),
                            "desires": b.get("desires", ""),
                            "abilities": b.get("abilities", ""),
                            "trauma": b.get("trauma", ""),
                            "secret": b.get("secret", ""),
                            "hidden": b.get("hidden", ""),
                            "forbidden": b.get("forbidden", ""),
                        },
                        "is_protagonist": nc.get("is_protagonist", False),
                    }
                    merged_characters.append(char_dict)
                    characters_added.append(nc_name)
                    existing_names.add(nc_name)

            from app.domains.content.services.content_service import _resolve_trigger_char_ids
            from app.domains.game.services.story_manager import build_name_to_id
            _resolve_trigger_char_ids([game_event], build_name_to_id(merged_characters))

            existing_rels = priv_data.get("initial_relations", [])
            from app.domains.content.services.content_service import _filter_nonzero_relations
            nonzero_new_rels = [
                r for r in new_rels
                if any(r.get(k, 0) != 0 for k in ("affection", "hostility", "trust", "fear"))
            ]
            new_pairs = {(r.get("char_a"), r.get("char_b")) for r in nonzero_new_rels}
            merged_rels = [
                r for r in existing_rels
                if (r.get("char_a"), r.get("char_b")) not in new_pairs
            ] + nonzero_new_rels

            nonlocal context_url
            context_url = svc._upload_context_to_storage(
                f"contents/{current_user.uid}/{content_id}/context.txt", new_context
            )

            # 에피소드를 5개 scene chunk로 분할 (RAG 인덱싱 + priv_data.scenes 등록에 사용)
            from app.domains.game.services.episode_gen_service import split_episode_into_chunks
            from app.domains.content.services.scene_event_extract_service import _calc_event_stage
            ep_chunks = split_episode_into_chunks(episode_text, n=5)
            ep_stage_range = event.get("stage_range") or []
            ep_scenes = [
                {
                    "scene_id": f"{ep_id}_s{idx + 1}",
                    "event_id": event_id,
                    "event_stage": _calc_event_stage(idx, len(ep_chunks), ep_stage_range),
                    "offset": char_offset + chunk_offset,
                    "size": len(chunk_text),
                    "character_titles": {},
                    "text": chunk_text,
                }
                for idx, (chunk_offset, chunk_text) in enumerate(ep_chunks)
            ]

            # 임베딩 인덱싱은 ep_scenes만 있으면 되므로, 이후의 Firestore 저장/RAG 인덱싱과
            # 병렬로 실행되도록 백그라운드로 시작한다 (완료 대기는 finally에서).
            async def _index_ep_embeddings() -> None:
                try:
                    from app.shared.embedding_service import index_scene_embeddings
                    await index_scene_embeddings(content_id, ep_scenes)
                except Exception as e:
                    logger.warning(f"Episode embedding failed (non-fatal): {e}")
            ep_embedding_task = asyncio.create_task(_index_ep_embeddings())

            now = datetime.now(timezone.utc)
            batch = db.batch()
            priv_update = {
                "episodes": [ep if isinstance(ep, dict) else ep for ep in updated_episodes],
                "events": updated_events,
                "characters": merged_characters,
                "scenes": priv_data.get("scenes", []) + ep_scenes,
                "context_storage_url": context_url,
                "updated_at": now,
                "background": {
                    **(priv_data.get("background") or {}),
                    "era": body.era,
                    "description": body.background_description,
                },
            }
            if merged_rels:
                priv_update["initial_relations"] = _filter_nonzero_relations(merged_rels)
            batch.update(db.collection("contents_private").document(content_id), priv_update)
            batch.update(db.collection("contents_public").document(content_id), {
                "updated_at": now,
                "is_adult": content_is_adult,
            })
            batch.commit()

            try:
                from app.shared.rag_service import RagService
                rag_svc = RagService(db)
                await rag_svc.index_scene_chunks(content_id, ep_scenes)
            except Exception as rag_err:
                logger.warning(f"Episode RAG indexing failed (non-fatal): {rag_err}")

            added_char_dicts = [
                c for c in merged_characters
                if (c.get("static") or {}).get("name", "") in characters_added
            ]

            await progress_queue.put({
                "type": "result",
                "content_id": content_id,
                "episode_number": body.episode_number,
                "episode_id": ep_id,
                "episode_title": episode_title,
                "event": event,
                "characters_added": characters_added,
                "characters_added_data": added_char_dicts,
                "episode_text": episode_text,
                "episode_text_length": len(episode_text),
            })
            success = True

        # 취소(asyncio.CancelledError)는 BaseException이라 아래 except에 안 걸린다 →
        # 의도적으로 환불하지 않음(AI 호출 비용 이미 발생). credit_guard 정책 참고.
        except Exception as e:
            from app.shared.vertex_ai_service import ContentSafetyError
            # from app.domains.trust.services.report_service import record_safety_ban
            if isinstance(e, ContentSafetyError):
                logger.warning(f"Episode generation blocked by safety filter (uid={current_user.uid}, is_adult={content_is_adult})")
                if e.is_violation:
                    # viol = record_safety_ban(db, current_user.uid)
                    # err_detail = viol.get("warning", "콘텐츠 안전 정책에 의해 거부되었습니다.")
                    err_detail = "콘텐츠 안전 정책에 의해 거부되었습니다."
                else:
                    err_detail = str(e)
            else:
                logger.error(f"Episode generation failed: {e}")
                err_detail = str(e)
            from app.shared.credit_guard import refund_credit
            refund_credit(credit, current_user.uid, 1, "gem", TransactionType.EPISODE_GENERATE_REFUND)
            await progress_queue.put({"type": "error", "detail": err_detail})
        finally:
            if ep_embedding_task:
                await ep_embedding_task
            monitor.log_request(current_user.uid, RequestType.EPISODE_GENERATE, success=success)
            await progress_queue.put(None)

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


@router.post("/regenerate-episode-stream")
async def regenerate_episode_stream(
    body: EpisodeRegenerateRequest,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """가장 최근 에피소드를 현재 작성 내용 + 요청사항을 반영해 다시 생성한다.
    기존 에피소드 블록을 컨텍스트에서 제거하고 같은 자리에 새 내용을 이어붙인다
    (episode_number는 유지, episode_id/event_id는 새로 발급해 재사용 충돌을 피한다)."""
    db = get_db()

    from app.models.monitor import RequestType
    from app.shared.monitor_service import MonitorService
    monitor = MonitorService(db)
    try:
        monitor.check_and_increment(current_user.uid, RequestType.EPISODE_GENERATE)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=error_detail(e))

    pub_doc = db.collection("contents_public").document(body.content_id).get()
    if not pub_doc.exists:
        raise HTTPException(status_code=404, detail="Content not found")
    pub_data = pub_doc.to_dict() or {}
    if pub_data.get("author_uid") != current_user.uid:
        raise HTTPException(status_code=403, detail="Not your content")
    content_is_adult = pub_data.get("is_adult", False)

    priv_doc = db.collection("contents_private").document(body.content_id).get()
    priv_data = priv_doc.to_dict() or {}
    episodes = priv_data.get("episodes", [])
    if not episodes:
        raise HTTPException(status_code=404, detail={"code": "EPISODE_NOT_FOUND", "params": {}})
    target = episodes[-1]
    if target.get("episode_id") != body.episode_id:
        # 컨텍스트 뒤섞임을 피하기 위해 가장 최근 에피소드만 재생성 허용
        raise HTTPException(status_code=400, detail={"code": "REGENERATE_LAST_EPISODE_ONLY", "params": {}})

    from app.domains.content.services.content_service import _download_context_from_storage, ContentService
    svc = ContentService(db)
    full_context = _download_context_from_storage(priv_data.get("context_storage_url", ""))
    off, length = target.get("char_offset", 0), target.get("char_length", 0)
    old_text = full_context[off:off + length] if full_context else ""
    old_title = target.get("title", "")
    old_event_id = target.get("event_id", "")
    old_episode_id = target.get("episode_id", "")
    episode_number = target.get("episode_number", len(episodes))

    block = f"### {old_title}\n\n{old_text}" if old_title else old_text
    match = block if block in full_context else (old_text if old_text in full_context else None)
    context_before = full_context.replace(match, "", 1).strip() if match else full_context
    context_before = "\n\n".join(p for p in context_before.split("\n\n") if p.strip())

    existing_characters = priv_data.get("characters", [])
    existing_events = [e for e in priv_data.get("events", []) if e.get("event_id") != old_event_id]
    existing_episodes = episodes[:-1]
    existing_scenes = [s for s in priv_data.get("scenes", []) if s.get("event_id") != old_event_id]

    char_names = [
        (c.get("static") or {}).get("name", "") or c.get("name", "")
        for c in existing_characters
    ]
    char_names = [n for n in char_names if n]
    event_summaries = [
        {"name": e.get("name", ""), "description": e.get("description", "")}
        for e in existing_events
    ]

    from app.shared.credit_engine import CreditEngine
    from app.models.transaction import TransactionType
    credit = CreditEngine(db)
    try:
        credit.apply_gem(
            uid=current_user.uid,
            amount=-1,
            rate=0,
            tx_type=TransactionType.EPISODE_GENERATE,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail={"code": "INSUFFICIENT_GEMS", "params": {"required": 1}})

    progress_queue: asyncio.Queue = asyncio.Queue()

    async def _run() -> None:
        from app.domains.game.services.episode_gen_service import EpisodeGenService
        from datetime import datetime, timezone
        ep_svc = EpisodeGenService()
        success = False
        ep_embedding_task = None
        try:
            await progress_queue.put({"type": "progress", "stage": "generating"})

            recent_context = context_before[-2000:] if len(context_before) > 2000 else context_before
            direction = (
                f"Rewrite this episode reflecting the request below. "
                f"Improve on the previous draft rather than repeating it as-is.\n\n"
                f"Request: {body.user_direction}\n\n"
                f"Previous draft:\n{old_text}"
                if body.user_direction
                else f"Rewrite this episode with a different take on the previous draft.\n\nPrevious draft:\n{old_text}"
            )

            result = await ep_svc.generate_episode(
                synopsis=pub_data.get("synopsis", ""),
                era=(priv_data.get("background") or {}).get("era", "현대"),
                background_description=(priv_data.get("background") or {}).get("description", ""),
                episode_number=episode_number,
                characters=existing_characters,
                previous_events=event_summaries,
                user_direction=direction,
                source_language=body.source_language,
                recent_context=recent_context,
                existing_character_names=char_names,
                is_adult=content_is_adult,
            )

            episode_text = result.get("episode_text", "")
            episode_title = (result.get("episode_title") or "").strip()
            ai_event = result.get("event") or {}
            new_chars = result.get("new_characters") or []
            new_rels = result.get("relationships") or []

            event_id = f"ev_{uuid.uuid4().hex[:8]}"
            event = {
                "event_id": event_id,
                "name": ai_event.get("name", f"에피소드 {episode_number} 사건"),
                "summary": ai_event.get("summary", ""),
                "priority": _clamp_int(ai_event.get("priority"), 0, 3, 1),
                "required_characters": ai_event.get("required_characters", []),
                "forbidden_characters": ai_event.get("forbidden_characters", []),
                "character_states": [
                    {
                        "character_name": s.get("character_name", ""),
                        "stat": s.get("stat", ""),
                        "min_value": _clamp_int(s.get("min_value"), 0, 100, 0),
                        "max_value": _clamp_int(s.get("max_value"), 0, 100, 100),
                    }
                    for s in ai_event.get("character_states", []) if s.get("character_name")
                ],
                "character_relations": [
                    {
                        "char_a": r.get("char_a", ""),
                        "char_b": r.get("char_b", ""),
                        "relation": r.get("relation", ""),
                        "min_value": _clamp_int(r.get("min_value"), 0, 100, 0),
                        "max_value": _clamp_int(r.get("max_value"), 0, 100, 100),
                    }
                    for r in ai_event.get("character_relations", []) if r.get("char_a") and r.get("char_b")
                ],
                "character_locations": [
                    {"character_name": loc.get("character_name", ""), "location_keyword": loc.get("location_keyword", "")}
                    for loc in ai_event.get("character_locations", []) if loc.get("character_name")
                ],
                "current_time": ai_event.get("current_time", ""),
                "event_results": ai_event.get("event_results", []),
                "stage_range": [_clamp_int(v, 0, 6, 1) for v in (ai_event.get("stage_range") or [])],
                "world_state": ai_event.get("world_state") or {},
            }

            header = f"### {episode_title}\n\n" if episode_title else ""
            char_offset = (len(context_before) + 2 if context_before else 0) + len(header)
            block_new = header + episode_text
            new_context = (context_before + "\n\n" + block_new).strip() if context_before else block_new

            ep_id = f"ep_{uuid.uuid4().hex[:8]}"
            episode_meta = {
                "episode_id": ep_id,
                "episode_number": episode_number,
                "title": episode_title,
                "event_id": event_id,
                "char_offset": char_offset,
                "char_length": len(episode_text),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }

            updated_episodes = existing_episodes + [episode_meta]
            game_event = {
                "event_id": event_id,
                "name": event["name"],
                "description": event["summary"],
                "priority": event["priority"],
                "allow_repeat": False,
                "stage_range": event.get("stage_range", []),
                "first_occurrence_condition": None,
                "triggers": {
                    "current_time": event.get("current_time", ""),
                    "event_stages": [],
                    "event_results": event.get("event_results", []),
                    "required_characters": event.get("required_characters", []),
                    "forbidden_characters": event.get("forbidden_characters", []),
                    "character_locations": event.get("character_locations", []),
                    "character_states": event.get("character_states", []),
                    "character_relations": event.get("character_relations", []),
                },
                "world_state": event.get("world_state") or {},
            }
            updated_events = existing_events + [game_event]

            merged_characters = list(existing_characters)
            existing_names = {(c.get("static") or {}).get("name", "") for c in existing_characters}
            characters_added = []
            for nc in new_chars:
                nc_name = _get_char_ref(nc)
                if nc_name and nc_name not in existing_names:
                    from app.domains.content.services.content_service import _new_char_id
                    s = nc.get("static") or {}
                    b = nc.get("behavioral") or {}
                    voice_tone = s.get("voice_tone")
                    char_dict = {
                        "character_id": _new_char_id(),
                        "static": {
                            "name": nc_name,
                            "intro": s.get("intro", ""),
                            "titles": [],
                            "gender": s.get("gender", "unknown"),
                            "age_group": s.get("age_group"),
                            "voice_profile": {"tone": voice_tone, "pitch": 0.0, "speed": 1.0} if voice_tone else None,
                            "race": s.get("race", ""),
                            "personality": s.get("personality", ""),
                            "job": s.get("job", ""),
                            "appearance": s.get("appearance", ""),
                            "atmosphere": s.get("atmosphere", ""),
                            "speech_style": s.get("speech_style", ""),
                            "talent": s.get("talent", ""),
                        },
                        "behavioral": {
                            "background": b.get("background", ""),
                            "values": b.get("values", ""),
                            "restrictions": b.get("restrictions", ""),
                            "desires": b.get("desires", ""),
                            "abilities": b.get("abilities", ""),
                            "trauma": b.get("trauma", ""),
                            "secret": b.get("secret", ""),
                            "hidden": b.get("hidden", ""),
                            "forbidden": b.get("forbidden", ""),
                        },
                        "is_protagonist": nc.get("is_protagonist", False),
                    }
                    merged_characters.append(char_dict)
                    characters_added.append(nc_name)
                    existing_names.add(nc_name)

            from app.domains.content.services.content_service import _resolve_trigger_char_ids
            from app.domains.game.services.story_manager import build_name_to_id
            _resolve_trigger_char_ids([game_event], build_name_to_id(merged_characters))

            existing_rels = priv_data.get("initial_relations", [])
            from app.domains.content.services.content_service import _filter_nonzero_relations
            nonzero_new_rels = [
                r for r in new_rels
                if any(r.get(k, 0) != 0 for k in ("affection", "hostility", "trust", "fear"))
            ]
            new_pairs = {(r.get("char_a"), r.get("char_b")) for r in nonzero_new_rels}
            merged_rels = [
                r for r in existing_rels
                if (r.get("char_a"), r.get("char_b")) not in new_pairs
            ] + nonzero_new_rels

            context_url = svc._upload_context_to_storage(
                f"contents/{current_user.uid}/{body.content_id}/context.txt", new_context
            )

            from app.domains.game.services.episode_gen_service import split_episode_into_chunks
            from app.domains.content.services.scene_event_extract_service import _calc_event_stage
            ep_chunks = split_episode_into_chunks(episode_text, n=5)
            ep_stage_range = event.get("stage_range") or []
            ep_scenes = [
                {
                    "scene_id": f"{ep_id}_s{idx + 1}",
                    "event_id": event_id,
                    "event_stage": _calc_event_stage(idx, len(ep_chunks), ep_stage_range),
                    "offset": char_offset + chunk_offset,
                    "size": len(chunk_text),
                    "character_titles": {},
                    "text": chunk_text,
                }
                for idx, (chunk_offset, chunk_text) in enumerate(ep_chunks)
            ]

            async def _index_ep_embeddings() -> None:
                try:
                    from app.shared.embedding_service import index_scene_embeddings
                    await index_scene_embeddings(body.content_id, ep_scenes)
                except Exception as e:
                    logger.warning(f"Episode embedding failed (non-fatal): {e}")
            ep_embedding_task = asyncio.create_task(_index_ep_embeddings())

            now = datetime.now(timezone.utc)
            batch = db.batch()
            priv_update = {
                "episodes": updated_episodes,
                "events": updated_events,
                "characters": merged_characters,
                "scenes": existing_scenes + ep_scenes,
                "context_storage_url": context_url,
                "updated_at": now,
            }
            if merged_rels:
                priv_update["initial_relations"] = _filter_nonzero_relations(merged_rels)
            batch.update(db.collection("contents_private").document(body.content_id), priv_update)
            batch.update(db.collection("contents_public").document(body.content_id), {"updated_at": now})
            batch.commit()

            try:
                from app.shared.rag_service import RagService
                rag_svc = RagService(db)
                await rag_svc.index_scene_chunks(body.content_id, ep_scenes)
            except Exception as rag_err:
                logger.warning(f"Episode RAG indexing failed (non-fatal): {rag_err}")

            from app.domains.content.routes.content import _cleanup_episode_rag
            background_tasks.add_task(_cleanup_episode_rag, body.content_id, old_episode_id)

            added_char_dicts = [
                c for c in merged_characters
                if (c.get("static") or {}).get("name", "") in characters_added
            ]

            await progress_queue.put({
                "type": "result",
                "content_id": body.content_id,
                "episode_number": episode_number,
                "episode_id": ep_id,
                "episode_title": episode_title,
                "event": event,
                "characters_added": characters_added,
                "characters_added_data": added_char_dicts,
                "episode_text": episode_text,
                "episode_text_length": len(episode_text),
            })
            success = True

        except Exception as e:
            from app.shared.vertex_ai_service import ContentSafetyError
            if isinstance(e, ContentSafetyError):
                logger.warning(f"Episode regeneration blocked by safety filter (uid={current_user.uid}, is_adult={content_is_adult})")
                if e.is_violation:
                    err_detail = "콘텐츠 안전 정책에 의해 거부되었습니다."
                else:
                    err_detail = str(e)
            else:
                logger.error(f"Episode regeneration failed: {e}")
                err_detail = str(e)
            from app.shared.credit_guard import refund_credit
            refund_credit(credit, current_user.uid, 1, "gem", TransactionType.EPISODE_GENERATE_REFUND)
            await progress_queue.put({"type": "error", "detail": err_detail})
        finally:
            if ep_embedding_task:
                await ep_embedding_task
            monitor.log_request(current_user.uid, RequestType.EPISODE_GENERATE, success=success)
            await progress_queue.put(None)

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
