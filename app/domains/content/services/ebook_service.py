"""전자책 — Studio가 낸 산출물을 universe가 읽는다 (총괄 확정 2026-08).

VN 발행과 두 가지가 갈린다.

**평가 관문이 없다.** 발행이 곧 등록이다 — VN의 60점 기준(결정 3)은 자동 평가
점수를 위한 것이고, 챕터 텍스트를 그 기준으로 재는 것은 다른 질문이다. 그 질문에
새로 답하지 않고, 관문 자체를 없앤다.

**공개는 universe에서 한다.** VN은 frontend가 읽는 앱이라 공개 전환(결정 28)도
frontend에 있다. 전자책은 읽는 앱이 universe이므로, 공개를 여는 자리도 거기다 —
작가가 읽히는 곳에서 켠다. 기본값은 비공개(`is_public=False`)다 — 안전 기본값이고,
발행 직후 곧바로 공개되면 작가가 검토할 틈이 없다.

**해제(release)에 해당하는 동작이 없다.** VN은 A-4 마커로 앱의 편집 경로와 경쟁하지만,
전자책은 편집 자체가 Studio에만 있어 경쟁할 대상이 없다 — 재발행이 같은 content_id를
계속 갱신한다. Work 노드를 지워도 이 문서는 남는다. 그건 알려진 한계이고, 다루려면
별도 결정(자동 비공개 전환? 삭제?)이 필요해서 지금은 손대지 않는다.
"""
import logging
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError

logger = logging.getLogger(__name__)

EBOOKS = "ebooks"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_content_id() -> str:
    return f"book_{uuid.uuid4().hex[:12]}"


def is_readable(doc: dict) -> bool:
    """플랫폼이 "읽힌다"고 보는 조건. 이름 있는 자리는 여기 하나다.

    성인 콘텐츠는 커뮤니티 열람과 같은 이유로 뺀다 — 성인 인증 경로가 아직
    이 표면에 연결돼 있지 않다.
    """
    return bool(doc.get("is_public")) and not doc.get("is_adult")


def _projection(doc: dict) -> dict:
    return {
        "content_id": doc.get("content_id"),
        "title": doc.get("title", ""),
        "synopsis": doc.get("synopsis", ""),
        "thumbnail_url": doc.get("thumbnail_url"),
        "author_uid": doc.get("author_uid"),
        "author_nickname": doc.get("author_nickname", ""),
        "chapter_count": len(doc.get("chapters") or []),
        "is_adult": bool(doc.get("is_adult")),
        # 생성형 AI 표시의 근거. 목록에도 실어야 한다 — 읽기 화면에서만 말하면
        # 목록에서 고를 때는 모르고 고르게 된다.
        "ai_provenance": doc.get("ai_provenance") or {},
        "created_at": doc.get("created_at"),
    }


class EbookService:
    def __init__(self, db: Client):
        self.db = db

    def _ref(self, content_id: str):
        return self.db.collection(EBOOKS).document(content_id)

    def publish(
        self, uid: str, content_id: str | None, title: str, synopsis: str,
        is_adult: bool, chapters: list[dict], source_work_id: str,
        source_version_no: int, publish_no: int, ai_provenance: dict,
    ) -> str:
        """새로 내거나(신규 content_id), 같은 content_id를 갱신한다.

        재발행은 `is_public`을 건드리지 않는다 — 공개 여부는 universe에서 작가가
        정한 값이고, 발행이 그걸 조용히 되돌리면 작가 모르게 비공개로 돌아간다.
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
            "chapters": chapters, "source_work_id": source_work_id,
            "source_version_no": source_version_no, "publish_no": publish_no,
            # 재발행 때도 다시 계산해 덮는다 — AI 이미지를 뺀 판을 다시 냈는데
            # 표시가 그대로 남으면 그것도 틀린 표시다.
            "ai_provenance": ai_provenance,
            "updated_at": now,
        }
        if existing.exists:
            ref.update(doc)
        else:
            doc["is_public"] = False
            doc["created_at"] = now
            ref.set(doc)
        logger.info(f"ebook published: {cid} (no={publish_no}) by {uid}")
        return cid

    def browse(self, limit: int = 50) -> list[dict]:
        """공개된 전자책 최신순 — 커뮤니티 탭 랜딩과 같은 구조."""
        query = self.db.collection(EBOOKS).where(
            filter=FieldFilter("is_public", "==", True))
        books = []
        for doc in query.stream():
            data = doc.to_dict() or {}
            if is_readable(data):
                books.append(_projection(data))
        books.sort(key=lambda b: b["created_at"] or "", reverse=True)
        return books[:limit]

    def read(self, content_id: str) -> dict:
        """책 한 권 — 챕터 포함. 공개가 아니면 없는 것으로 답한다.

        비공개 책의 존재를 확인시켜 주는 응답은 비공개가 아니다 — 작품 페이지와
        같은 판단이다.
        """
        doc = self._ref(content_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data or not is_readable(data):
            raise AppError("EBOOK_NOT_FOUND")
        return {**_projection(data), "chapters": data.get("chapters") or []}

    def my_books(self, uid: str) -> list[dict]:
        """내가 낸 전자책 전부 — 공개 여부 상관없이. 공개 스위치를 켜는 자리다."""
        query = self.db.collection(EBOOKS).where(
            filter=FieldFilter("author_uid", "==", uid))
        books = [doc.to_dict() or {} for doc in query.stream()]
        books.sort(key=lambda b: b.get("created_at") or "", reverse=True)
        return [{**_projection(b), "is_public": bool(b.get("is_public"))} for b in books]

    def set_public(self, uid: str, content_id: str, is_public: bool) -> dict:
        """공개 전환 — **여기서만** 한다(발행 ≠ 공개, VN의 결정 28과 같은 구도를
        universe에 옮긴 것). 켠 사람이 그 책의 작가인지 본다."""
        doc = self._ref(content_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data:
            raise AppError("EBOOK_NOT_FOUND")
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        self._ref(content_id).update({"is_public": bool(is_public), "updated_at": _now()})
        return {"content_id": content_id, "is_public": bool(is_public)}


    def by_author(self, uid: str, limit: int = 50) -> list[dict]:
        """그 작가가 **공개한** 전자책만. 작가 페이지가 쓴다.

        `mine`과 다르다 — 저쪽은 관리 화면용이라 비공개도 준다. 여기 그것을 쓰면
        작가 페이지가 남의 비공개 작품을 보여 준다.
        """
        query = self.db.collection(EBOOKS).where(
            filter=FieldFilter("author_uid", "==", uid))
        items = []
        for doc in query.stream():
            data = doc.to_dict() or {}
            if is_readable(data):
                items.append(_projection(data))
        items.sort(key=lambda d: d["created_at"] or "", reverse=True)
        return items[:limit]


def publish_ebook_for_studio(
    db: Client, author_uid: str, content_id: str | None, title: str, synopsis: str,
    is_adult: bool, chapters: list[dict], source_work_id: str, source_version_no: int,
    publish_no: int, ai_provenance: dict,
) -> str:
    """스튜디오 발행용 구현 (`app/shared/content_publishing` 포트의 구현체).

    등록은 조립 지점(entrypoints)이 담당한다 — content 라우터를 마운트하지 않는
    배포 단위(studio-api)에서도 이 함수는 import돼야 하므로, import 부수효과로
    등록하지 않는다(create_content_for_publishing과 같은 이유).
    """
    return EbookService(db).publish(
        author_uid, content_id, title, synopsis, is_adult, chapters,
        source_work_id, source_version_no, publish_no, ai_provenance)
