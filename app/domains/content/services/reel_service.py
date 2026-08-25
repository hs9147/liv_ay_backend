"""영상(쇼츠) — Studio가 브라우저에서 인코딩해 올린 것을 universe가 읽는다.

전자책·웹툰과 나란히 선다. 컬렉션을 갈라 두는 이유도 같다 — 섞이면 목록 조회가
서로의 content_id를 자기 것으로 착각한다.

**길이와 비율은 작가가 신고한 값이다.** 서버는 파일을 디코딩하지 않으므로 그 둘을
확인할 수 없다(업로드 스키마 v1 §4). 확인한 것처럼 저장하면 그 자체가 거짓이므로,
필드 이름과 화면 문구 모두 신고값임을 밝힌다. universe가 재생할 때는 파일이 정답이고
이 값은 목록에서 어림잡는 데 쓴다.

**컨테이너는 mp4일 수도 webm일 수도 있다.** 브라우저가 구울 수 있는 것을 받기로 했기
때문이다(스키마 §4 개정). 어느 쪽인지 남겨야 universe가 재생 경로를 고를 수 있다.

규칙은 전자책과 같다: 평가 관문 없음, 기본 비공개, 공개는 universe에서.
"""
import logging
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError

logger = logging.getLogger(__name__)

REELS = "reels"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_content_id() -> str:
    return f"reel_{uuid.uuid4().hex[:12]}"


def is_readable(doc: dict) -> bool:
    """플랫폼이 "볼 수 있다"고 보는 조건 — 전자책·웹툰과 같은 기준."""
    return bool(doc.get("is_public")) and not doc.get("is_adult")


def _projection(doc: dict) -> dict:
    return {
        "content_id": doc.get("content_id"),
        "title": doc.get("title", ""),
        "synopsis": doc.get("synopsis", ""),
        "thumbnail_url": doc.get("thumbnail_url"),
        "author_uid": doc.get("author_uid"),
        "author_nickname": doc.get("author_nickname", ""),
        "video_url": doc.get("video_url"),
        "video_type": doc.get("video_type"),
        # 이름이 곧 경고다 — 잰 값이 아니라 신고값이다.
        "declared_duration_seconds": doc.get("declared_duration_seconds"),
        "aspect": doc.get("aspect"),
        "is_adult": bool(doc.get("is_adult")),
        "ai_provenance": doc.get("ai_provenance") or {},
        "created_at": doc.get("created_at"),
    }


class ReelService:
    def __init__(self, db: Client):
        self.db = db

    def _ref(self, content_id: str):
        return self.db.collection(REELS).document(content_id)

    def publish(
        self, uid: str, content_id: str | None, title: str, synopsis: str,
        is_adult: bool, video: dict, declared_duration_seconds: float,
        source_work_id: str, source_version_no: int, publish_no: int,
        ai_provenance: dict,
    ) -> str:
        """새로 내거나 같은 content_id를 갱신한다.

        재발행은 `is_public`을 건드리지 않는다 — 공개 여부는 universe에서 작가가 정한
        값이고, 발행이 그걸 조용히 되돌리면 작가 모르게 비공개로 돌아간다.
        """
        now = _now()
        user = self.db.collection("users").document(uid).get().to_dict() or {}

        cid = content_id or _new_content_id()
        ref = self._ref(cid)
        existing = ref.get()
        doc = {
            "content_id": cid, "author_uid": uid,
            "author_nickname": user.get("nickname", ""),
            "title": title, "synopsis": synopsis, "is_adult": is_adult,
            "video_url": video["url"], "video_type": video["content_type"],
            "video_bytes": video["bytes"],
            "declared_duration_seconds": declared_duration_seconds,
            "aspect": "9:16",
            "source_work_id": source_work_id,
            "source_version_no": source_version_no, "publish_no": publish_no,
            "ai_provenance": ai_provenance,
            "updated_at": now,
        }
        if existing.exists:
            ref.update(doc)
        else:
            doc["is_public"] = False
            doc["created_at"] = now
            ref.set(doc)
        logger.info(f"reel published: {cid} (no={publish_no}, {video['content_type']}) by {uid}")
        return cid

    def browse(self, limit: int = 50) -> list[dict]:
        """공개된 쇼츠 최신순."""
        query = self.db.collection(REELS).where(
            filter=FieldFilter("is_public", "==", True))
        reels = []
        for doc in query.stream():
            data = doc.to_dict() or {}
            if is_readable(data):
                reels.append(_projection(data))
        reels.sort(key=lambda r: r["created_at"] or "", reverse=True)
        return reels[:limit]


    def read(self, content_id: str) -> dict:
        """쇼츠 한 편 — 영상 주소 포함. 공개가 아니면 없는 것으로 답한다.

        비공개 작품의 존재를 확인시켜 주는 응답은 비공개가 아니다 — 전자책과 같은
        판단이다.
        """
        doc = self._ref(content_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data or not is_readable(data):
            raise AppError("REEL_NOT_FOUND")
        return {**_projection(data), "video_url": data.get("video_url")}

    def mine(self, uid: str) -> list[dict]:
        """내가 낸 쇼츠 전부 — 공개 여부 상관없이. 공개 스위치를 켜는 자리다."""
        query = self.db.collection(REELS).where(
            filter=FieldFilter("author_uid", "==", uid))
        items = [doc.to_dict() or {} for doc in query.stream()]
        items.sort(key=lambda d: d.get("created_at") or "", reverse=True)
        return [{**_projection(d), "is_public": bool(d.get("is_public"))} for d in items]

    def set_public(self, uid: str, content_id: str, is_public: bool) -> dict:
        """공개 전환 — **여기서만** 한다. 켠 사람이 그 작품의 작가인지 본다.

        이 자리가 없으면 발행된 쇼츠은 영영 비공개다 — 발행은 성공하고, 아무
        데서도 실패가 나지 않으며, 보는 사람에게는 존재하지 않는다.
        """
        doc = self._ref(content_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data:
            raise AppError("REEL_NOT_FOUND")
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        self._ref(content_id).update({"is_public": bool(is_public), "updated_at": _now()})
        return {"content_id": content_id, "is_public": bool(is_public)}


    def by_author(self, uid: str, limit: int = 50) -> list[dict]:
        """그 작가가 **공개한** 쇼츠만. 작가 페이지가 쓴다.

        `mine`과 다르다 — 저쪽은 관리 화면용이라 비공개도 준다. 여기 그것을 쓰면
        작가 페이지가 남의 비공개 작품을 보여 준다.
        """
        query = self.db.collection(REELS).where(
            filter=FieldFilter("author_uid", "==", uid))
        items = []
        for doc in query.stream():
            data = doc.to_dict() or {}
            if is_readable(data):
                items.append(_projection(data))
        items.sort(key=lambda d: d["created_at"] or "", reverse=True)
        return items[:limit]


def publish_reel_for_studio(
    db: Client, author_uid: str, content_id: str | None, title: str, synopsis: str,
    is_adult: bool, video: dict, declared_duration_seconds: float,
    source_work_id: str, source_version_no: int, publish_no: int, ai_provenance: dict,
) -> str:
    """스튜디오 발행용 구현 (`app/shared/content_publishing` 포트의 구현체).

    등록은 조립 지점(entrypoints)이 담당한다 — 전자책·웹툰과 같은 이유다.
    """
    return ReelService(db).publish(
        author_uid, content_id, title, synopsis, is_adult, video,
        declared_duration_seconds, source_work_id, source_version_no,
        publish_no, ai_provenance)
