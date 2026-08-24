"""나가는 영상의 표식본 — **잡 큐가 아니라 파생물 캐시다** (총괄 확정 2026-08).

같은 영상은 언제 구워도 같은 결과라 **media_id가 곧 키다.** 그 한 가지가 부품 셋을
없앤다:

- **상태 조회 API가 없다.** 클라이언트가 이 문서를 직접 구독한다(앱이 `gameSessions`에
  이미 쓰는 방식).
- **`Idempotency-Key`가 없다.** 두 번 눌러도 같은 문서라 인코딩은 한 번이다.
- **트랜잭션 임차가 없다.** 워커를 `parallelism 1`로 돌리면 경합이 없다. 이 저장소의
  테스트 더블은 트랜잭션을 흉내 내지 않아서, 트랜잭션을 쓰면 **검사로 덮이지 않는
  자리가 생긴다** — 안 쓰는 쪽이 확인 가능한 설계다.

굽는 일 자체는 요청 안에서 하지 않는다. 5초 영상에 1.7 vCPU-초 / 최대 211MB이고,
app-api는 `512Mi / CPU=1 / 동시 80`이라 두 건이면 인스턴스가 넘어간다.
"""
from datetime import datetime, timedelta, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

COLLECTION = "stamped_media"

PENDING = "pending"
READY = "ready"
FAILED = "failed"

# 워커가 잡을 물고 죽으면 이 시간이 지난 뒤 다시 집는다. 인코딩이 초 단위라
# 넉넉하게 잡아도 사람이 기다릴 만하다.
LEASE = timedelta(minutes=10)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class StampedMediaService:
    def __init__(self, db: Client):
        self.db = db

    # ── 접수 (앱) ────────────────────────────────────────────────
    def request(self, uid: str, media_id: str) -> dict:
        """표식본을 요청한다. 이미 있으면 그대로 돌려준다.

        **다시 굽지 않는다.** 한 번 구운 영상은 파일이 남아 있고, 같은 입력이 같은
        결과를 내므로 두 번째 요청은 첫 번째 결과를 그대로 쓴다.
        """
        ref = self.db.collection(COLLECTION).document(media_id)
        doc = ref.get()
        if doc.exists:
            data = doc.to_dict() or {}
            # 실패한 것은 다시 시도한다 — 한 번 실패했다고 영영 못 받으면 안 된다.
            if data.get("status") != FAILED:
                return {"status": data.get("status"), "url": data.get("url")}

        ref.set({
            "uid": uid,
            "media_id": media_id,
            "status": PENDING,
            "url": None,
            "error": None,
            "claimed_at": None,
            "created_at": _now(),
        })
        return {"status": PENDING, "url": None}

    # ── 워커 ────────────────────────────────────────────────────
    def claim(self, limit: int = 5) -> list[dict]:
        """처리할 것을 집어 온다.

        `parallelism 1`이 전제다. 그래도 `claimed_at`을 찍는 이유는 **실행이 겹치는
        경우**가 아니라 **죽은 실행**이다 — 잡을 물고 죽으면 리스가 만료될 때까지
        기다렸다가 다시 집는다.
        """
        cutoff = _now() - LEASE
        claimed = []
        docs = list(
            self.db.collection(COLLECTION)
            .where(filter=FieldFilter("status", "==", PENDING))
            .limit(limit)
            .stream()
        )
        for doc in docs:
            data = doc.to_dict() or {}
            at = data.get("claimed_at")
            if at is not None and at > cutoff:
                continue          # 아직 다른 실행이 붙들고 있다
            self.db.collection(COLLECTION).document(doc.id).update({"claimed_at": _now()})
            claimed.append({**data, "media_id": doc.id})
        return claimed

    def complete(self, media_id: str, url: str) -> None:
        self.db.collection(COLLECTION).document(media_id).update({
            "status": READY, "url": url, "error": None, "claimed_at": None,
        })

    def fail(self, media_id: str, error: str) -> None:
        """실패를 문서에 남긴다.

        조용히 두면 클라이언트가 영원히 "준비 중"을 본다. 무엇이 실패했는지는
        기록하되 **원문 그대로 화면에 띄우지는 않는다** — 앞부분만 남긴다.
        """
        self.db.collection(COLLECTION).document(media_id).update({
            "status": FAILED, "error": error[:200], "claimed_at": None,
        })
