"""웹툰·코믹스 — Studio가 구워 올린 페이지를 universe가 읽는다.

전자책(`ebook_service`)과 같은 자리에 나란히 선다. 갈라 두는 이유도 같다 — 한
컬렉션에 섞으면 목록 조회가 서로의 content_id를 자기 것으로 착각한다.

전자책과 다른 것은 **무엇이 들어 있느냐**뿐이다. 저쪽은 챕터 텍스트라 발행 요청 하나로
끝나지만, 여기는 페이지가 이미지라 클라이언트가 구워 올린 뒤에야 발행이 시작된다
(universe 업로드 스키마 v1). 규칙은 그대로다:

- **평가 관문이 없다.** 발행이 곧 등록이다.
- **공개는 universe에서 한다.** 읽는 앱이 거기이므로 켜는 자리도 거기다. 기본은 비공개.
- **해제에 해당하는 동작이 없다.** 앱의 편집 경로와 경쟁하지 않는다.
"""
import logging
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

logger = logging.getLogger(__name__)

COMICS = "comics"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_content_id() -> str:
    return f"comic_{uuid.uuid4().hex[:12]}"


def is_readable(doc: dict) -> bool:
    """플랫폼이 "읽힌다"고 보는 조건 — 전자책과 같은 기준을 같은 모양으로 둔다."""
    return bool(doc.get("is_public")) and not doc.get("is_adult")


def _projection(doc: dict) -> dict:
    pages = doc.get("pages") or []
    return {
        "content_id": doc.get("content_id"),
        "title": doc.get("title", ""),
        "synopsis": doc.get("synopsis", ""),
        # 첫 장이 표지다 — 웹툰에 따로 표지를 만들게 하지 않는다.
        "thumbnail_url": pages[0].get("url") if pages else None,
        "author_uid": doc.get("author_uid"),
        "author_nickname": doc.get("author_nickname", ""),
        "layout": doc.get("layout"),
        "page_count": len(pages),
        "is_adult": bool(doc.get("is_adult")),
        "ai_provenance": doc.get("ai_provenance") or {},
        "created_at": doc.get("created_at"),
    }


class ComicService:
    def __init__(self, db: Client):
        self.db = db

    def _ref(self, content_id: str):
        return self.db.collection(COMICS).document(content_id)

    def publish(
        self, uid: str, content_id: str | None, title: str, synopsis: str,
        is_adult: bool, layout: str, pages: list[dict], source_work_id: str,
        source_version_no: int, publish_no: int, ai_provenance: dict,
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
            "layout": layout, "pages": pages,
            "source_work_id": source_work_id,
            "source_version_no": source_version_no, "publish_no": publish_no,
            # 재발행 때 다시 계산해 덮는다 — AI 이미지를 뺀 판을 다시 냈는데 표시가
            # 그대로 남으면 그것도 틀린 표시다.
            "ai_provenance": ai_provenance,
            "updated_at": now,
        }
        if existing.exists:
            ref.update(doc)
        else:
            doc["is_public"] = False
            doc["created_at"] = now
            ref.set(doc)
        logger.info(f"comic published: {cid} (no={publish_no}, {len(pages)}p) by {uid}")
        return cid

    def browse(self, limit: int = 50) -> list[dict]:
        """공개된 웹툰 최신순."""
        query = self.db.collection(COMICS).where(
            filter=FieldFilter("is_public", "==", True))
        comics = []
        for doc in query.stream():
            data = doc.to_dict() or {}
            if is_readable(data):
                comics.append(_projection(data))
        comics.sort(key=lambda c: c["created_at"] or "", reverse=True)
        return comics[:limit]


def publish_comic_for_studio(
    db: Client, author_uid: str, content_id: str | None, title: str, synopsis: str,
    is_adult: bool, layout: str, pages: list[dict], source_work_id: str,
    source_version_no: int, publish_no: int, ai_provenance: dict,
) -> str:
    """스튜디오 발행용 구현 (`app/shared/content_publishing` 포트의 구현체).

    등록은 조립 지점(entrypoints)이 담당한다 — content 라우터를 마운트하지 않는
    배포 단위(studio-api)에서도 이 함수는 import돼야 하므로, import 부수효과로
    등록하지 않는다(전자책과 같은 이유).
    """
    return ComicService(db).publish(
        author_uid, content_id, title, synopsis, is_adult, layout, pages,
        source_work_id, source_version_no, publish_no, ai_provenance)
