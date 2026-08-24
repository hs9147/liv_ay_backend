"""나가는 영상의 표식본 — **파생물 캐시** (총괄 확정 2026-08).

같은 영상은 언제 구워도 같은 결과라 **media_id가 곧 키다.** 한 번 구운 것은 다시
굽지 않고, 두 번 눌러도 같은 문서라 중복 요청이 공짜로 멱등이 된다.

**요청 안에서 굽는다**(총괄 확정 2026-08 — ③ media-api). 처음에는 잡 큐로 만들었다가
숫자를 놓고 되돌렸다: 인코딩이 5초 영상에 **1.7초**인데 스케줄 워커는 평균 **30초**를
기다리게 했다 — 1.7초를 미루려고 30초를 물린 셈이었다. 요청 수명(100초)을 넘지 않는
일에 잡은 과하다.

**대신 어디서 도느냐가 중요하다.** 인코딩은 최대 211MB를 쓴다. app-api는
`512Mi / CPU 1 / 동시 80`이라 두 건이 겹치면 인스턴스가 넘어가고 **그 인스턴스의
결제 요청까지 함께 죽는다.** 그래서 media 라우트를 자기 배포 단위(`media_api`)로
빼고 거기서 돈다 — 인코딩에 맞춰 사이징하고, 동시 실행도 거기서 조인다.

잡이 정당해지는 시점은 따로 온다: 쇼츠 최종 인코딩(60초 영상 ≈ 20초)이나 배치
익스포트. 그때는 요청 수명을 진짜로 넘는다(C9).
"""
import asyncio
from datetime import datetime, timezone

import httpx
from google.cloud.firestore import Client

from app.core.firebase import get_bucket
from app.shared.video_stamp import stamp_video

COLLECTION = "stamped_media"

READY = "ready"
FAILED = "failed"

STORAGE_PREFIX = "stamped"

# **한 인스턴스에서 인코딩은 하나씩.** 서비스 동시성도 낮게 잡지만, 그것만 믿으면
# 설정 한 줄이 바뀔 때 조용히 메모리가 두 배가 된다. 여기서도 막는다.
_encoding = asyncio.Semaphore(1)


class StampedMediaService:
    def __init__(self, db: Client):
        self.db = db

    def cached(self, media_id: str) -> str | None:
        """이미 구워 둔 표식본 URL. 없으면 None."""
        doc = self.db.collection(COLLECTION).document(media_id).get()
        if not doc.exists:
            return None
        data = doc.to_dict() or {}
        # 실패한 기록은 캐시가 아니다 — 한 번 실패했다고 영영 못 받으면 안 된다.
        if data.get("status") != READY:
            return None
        url = data.get("url")
        return url or None

    async def stamp(self, uid: str, media_id: str, source_url: str) -> str:
        """원본을 받아 표식을 굽고 올린 뒤 URL을 돌려준다.

        실패하면 문서에 남기고 그대로 던진다. **조용히 원본 URL을 돌려주지 않는다** —
        그러면 표식 없는 파일이 다운로드되고 부르는 쪽은 성공했다고 믿는다.
        """
        try:
            async with _encoding:
                async with httpx.AsyncClient(timeout=60) as client:
                    resp = await client.get(source_url)
                    resp.raise_for_status()
                    stamped = await stamp_video(resp.content)

            blob = get_bucket().blob(f"{STORAGE_PREFIX}/{media_id}.mp4")
            await asyncio.to_thread(
                blob.upload_from_string, stamped, content_type="video/mp4")
            await asyncio.to_thread(blob.make_public)
        except Exception as e:                       # noqa: BLE001 — 기록하고 다시 던진다
            self._fail(uid, media_id, f"{type(e).__name__}: {e}")
            raise

        self.db.collection(COLLECTION).document(media_id).set({
            "uid": uid,
            "media_id": media_id,
            "status": READY,
            "url": blob.public_url,
            "error": None,
            "created_at": datetime.now(timezone.utc),
        })
        return blob.public_url

    def _fail(self, uid: str, media_id: str, error: str) -> None:
        """무엇이 실패했는지 남기되 앞부분만 남긴다."""
        self.db.collection(COLLECTION).document(media_id).set({
            "uid": uid,
            "media_id": media_id,
            "status": FAILED,
            "url": None,
            "error": error[:200],
            "created_at": datetime.now(timezone.utc),
        })
