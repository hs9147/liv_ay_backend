"""④ export-worker — 나가는 영상에 표식을 굽는다 (총괄 확정 2026-08).

**Cloud Run Job이다. 서비스가 아니다.** 한 번 실행되어 밀린 것을 처리하고 끝난다.
HTTP 요청 수명에 묶이지 않으므로 인코딩처럼 초 단위로 CPU를 쓰는 일이 여기 온다.

**`parallelism 1`로 돌린다.** 그러면 경합이 없어서 트랜잭션 임차가 필요 없고,
이 저장소의 테스트 더블이 흉내 내지 못하는 부분을 설계에서 빼게 된다 —
간단해서가 아니라 확인할 수 있어서 그렇게 한다.

**밖에 맡길 일이 생기면 여기서 부른다.** 이 계층이 곧 외부 연결 방식이다(A2A 검토서
§7-3, 결정 A2A-9) — 접수 문서·워커·Firestore 구독 세 조각이 비동기 접수와 상태·결과
전달을 이미 준다. 프로바이더 API는 지금도 직접 호출하고 있으므로, 그 호출을 요청 밖으로
빼야 할 때 이 자리로 온다.

두 번째 종류의 일이 붙으면 컬렉션 하나와 아래 분기 하나가 는다. **미리 일반화하지
않는다** — 두 번째가 무엇인지 모르는 채 만든 공통 계층은 첫 번째에만 맞는다.

실행 방법(스케줄):
    gcloud run jobs execute livay-export-worker

한 번에 다 처리하지 않는다. 남은 것은 다음 실행이 가져간다 — 한 실행이 오래 붙들고
있으면 그게 곧 리스가 만료되는 상황을 만든다.
"""
import asyncio
import logging
import os

from app.core.firebase import get_bucket, get_db, init_firebase
from app.core.observability import configure_logging
from app.domains.media.services.stamped_media_service import StampedMediaService
from app.shared.video_stamp import stamp_video

logger = logging.getLogger(__name__)

# 한 실행이 가져갈 최대 건수. 인코딩이 건당 초 단위라 이 정도면 잡 타임아웃 안에 끝난다.
BATCH = int(os.getenv("EXPORT_WORKER_BATCH", "5"))

STAMPED_PREFIX = "stamped"


async def _process(svc: StampedMediaService, job: dict) -> None:
    media_id = job["media_id"]
    db = svc.db

    media = db.collection("media_library").document(media_id).get()
    if not media.exists:
        # 원본이 지워졌으면 구울 것이 없다. 실패로 남겨야 클라이언트가 기다림을 멈춘다.
        svc.fail(media_id, "source media deleted")
        return

    source_url = (media.to_dict() or {}).get("url") or ""
    if not source_url:
        svc.fail(media_id, "source media has no url")
        return

    import httpx

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.get(source_url)
        resp.raise_for_status()
        original = resp.content

    stamped = await stamp_video(original)

    path = f"{STAMPED_PREFIX}/{media_id}.mp4"
    blob = get_bucket().blob(path)
    await asyncio.to_thread(blob.upload_from_string, stamped, content_type="video/mp4")
    await asyncio.to_thread(blob.make_public)

    svc.complete(media_id, blob.public_url)
    logger.info("stamped %s -> %s", media_id, path)


async def run_once(svc: StampedMediaService, batch: int = BATCH) -> int:
    """밀린 것을 처리하고 처리한 건수를 돌려준다.

    **한 건이 실패해도 나머지를 계속한다.** 하나 때문에 실행이 죽으면 그 뒤의 사람들은
    이유도 모르고 계속 기다린다.
    """
    jobs = svc.claim(limit=batch)
    done = 0
    for job in jobs:
        try:
            await _process(svc, job)
            done += 1
        except Exception as e:                      # noqa: BLE001 — 다음 건으로 넘어간다
            logger.exception("stamp failed: %s", job.get("media_id"))
            svc.fail(job["media_id"], f"{type(e).__name__}: {e}")
    return done


def main() -> None:
    configure_logging("export-worker", debug=False, project_id=os.getenv("GCP_PROJECT_ID"))
    init_firebase()
    processed = asyncio.run(run_once(StampedMediaService(get_db())))
    logger.info("export-worker done: %d processed", processed)


if __name__ == "__main__":
    main()
