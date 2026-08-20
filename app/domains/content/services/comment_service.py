"""덧글 — **작가가 켠 표면에서만** (총괄 확정 2026-08).

두 표면이 있다: 작가 페이지와 작품 페이지. 작가가 각각 따로 켠다.

기본값은 **꺼짐**이다. 이건 취향이 아니라 안전 기본값이다 — 덧글은 한번 열리면 작가가
감당해야 하는 일(모더레이션·신고·악플)을 만든다. 설정이 없는 작가에게 그 일을 시키지
않는다. 그래서 `_enabled`는 문서에 값이 없으면 False를 답하고, 그 판정이 이 파일에서
유일하게 쓰인다.

읽기는 비로그인, 쓰기는 로그인이다. 열람 표면(작가·작품 페이지)이 이미 그렇고,
덧글은 그 페이지의 일부다 — 신원은 **쓸 때** 규칙의 일부가 된다(누가 썼는지 남고,
지울 수 있는 사람이 정해진다).

지우는 사람은 둘이다: 쓴 사람, 그리고 **그 표면의 주인**. 작가가 덧글을 켰는데 지울 수
없으면 그건 덧글을 켠 것이 아니라 남에게 자기 페이지를 내준 것이다.

삭제는 소프트다. 신고·분쟁 때 "무엇이 지워졌는가"를 답할 수 없으면 모더레이션 창구가
성립하지 않는다(운영 전 체크리스트 §11).

열람할 수 없는 작품에는 덧글도 없다. 페이지가 404인데 덧글만 열려 있으면 그 404는
비공개가 아니다 — 비공개 작품의 존재를 확인시켜 주는 통로가 된다.
"""
import logging
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError
from app.domains.content.services.community_service import PUBLIC, is_browsable

logger = logging.getLogger(__name__)

COMMENTS = "community_comments"
USERS = "users"

# 덧글은 글이 아니다. 길면 페이지가 아니라 게시판이 되고, 그건 지금 만드는 것이 아니다.
MAX_COMMENT_LENGTH = 1000
# 한 페이지에서 돌려주는 최대 개수. 더 필요해지면 그때 페이징을 만든다.
LIST_LIMIT = 100

AUTHOR, WORK = "author", "work"
TARGET_TYPES = (AUTHOR, WORK)

# 사용자 문서에 얹히는 설정. 표면마다 따로 켠다 — "작가 페이지는 열되 작품은 닫는다"가
# 실제로 있는 선택이다.
SETTINGS_FIELD = "community_comments"
SURFACES = {AUTHOR: "author_page", WORK: "work_pages"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_comment_id() -> str:
    return f"cm_{uuid.uuid4().hex[:12]}"


def _target_key(target_type: str, target_id: str) -> str:
    """두 값을 한 필드로 합친다.

    질의가 등호 하나로 끝나서 복합 색인이 필요 없다. 정렬은 파이썬에서 한다 —
    한 표면의 덧글 수는 색인을 새로 깔 만큼 많지 않다(열람 서비스도 같은 방식이다).
    """
    return f"{target_type}:{target_id}"


class CommentService:
    def __init__(self, db: Client):
        self.db = db

    # ── 설정 ─────────────────────────────────────────────────

    def settings_of(self, author_uid: str) -> dict:
        """작가가 어느 표면을 열어 뒀는가. **없으면 둘 다 닫혀 있다.**"""
        doc = self.db.collection(USERS).document(author_uid).get()
        stored = ((doc.to_dict() or {}) if doc.exists else {}).get(SETTINGS_FIELD) or {}
        return {field: bool(stored.get(field)) for field in SURFACES.values()}

    def set_settings(self, uid: str, author_page: bool, work_pages: bool) -> dict:
        settings = {"author_page": bool(author_page), "work_pages": bool(work_pages)}
        self.db.collection(USERS).document(uid).set({SETTINGS_FIELD: settings}, merge=True)
        return settings

    def _enabled(self, author_uid: str, target_type: str) -> bool:
        return self.settings_of(author_uid)[SURFACES[target_type]]

    # ── 표면 판정 ────────────────────────────────────────────

    def _owner_of(self, target_type: str, target_id: str) -> str:
        """이 표면의 주인. 작가 페이지는 그 작가이고, 작품 페이지는 작품의 작가다.

        작품은 **열람할 수 있는 것만** 주인을 답한다 — 열람 서비스와 같은 판정을 쓴다.
        """
        if target_type == AUTHOR:
            return target_id
        doc = self.db.collection(PUBLIC).document(target_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data or not is_browsable(data):
            raise AppError("CONTENT_NOT_FOUND")
        return data.get("author_uid") or ""

    # ── 덧글 ─────────────────────────────────────────────────

    def list_comments(self, target_type: str, target_id: str) -> dict:
        """그 표면의 덧글. 꺼져 있으면 **빈 목록이 아니라 꺼졌다고** 답한다.

        빈 목록으로 답하면 앱은 "아직 아무도 안 썼다"로 그리고, 작가가 닫아 둔 것과
        구분되지 않는다.
        """
        if target_type not in TARGET_TYPES:
            raise AppError("COMMENT_TARGET_INVALID", target_type=target_type)
        owner = self._owner_of(target_type, target_id)
        enabled = self._enabled(owner, target_type)
        if not enabled:
            return {"enabled": False, "comments": []}

        query = self.db.collection(COMMENTS).where(
            filter=FieldFilter("target", "==", _target_key(target_type, target_id)))
        rows = [d.to_dict() or {} for d in query.stream()]
        alive = [c for c in rows if not c.get("is_deleted")]
        alive.sort(key=lambda c: c.get("created_at") or "", reverse=True)
        return {"enabled": True, "comments": [_projection(c) for c in alive[:LIST_LIMIT]]}

    def add_comment(self, uid: str, target_type: str, target_id: str, body: str) -> dict:
        if target_type not in TARGET_TYPES:
            raise AppError("COMMENT_TARGET_INVALID", target_type=target_type)
        text = (body or "").strip()
        if not text:
            raise AppError("COMMENT_EMPTY")
        if len(text) > MAX_COMMENT_LENGTH:
            raise AppError("COMMENT_TOO_LONG", max_length=MAX_COMMENT_LENGTH)

        owner = self._owner_of(target_type, target_id)
        if not self._enabled(owner, target_type):
            # 화면이 입력칸을 그렸더라도 여기서 막는다. 설정은 서버가 지킨다.
            raise AppError("COMMENTS_DISABLED")

        user = self.db.collection(USERS).document(uid).get().to_dict() or {}
        comment = {
            "comment_id": _new_comment_id(),
            "target": _target_key(target_type, target_id),
            "target_type": target_type,
            "target_id": target_id,
            # 표면 주인을 같이 적어 둔다. 지울 수 있는지 판정할 때 작품 문서를 다시 읽지
            # 않기 위해서고, 작품이 지워진 뒤에도 그 판정이 남아야 하기 때문이다.
            "owner_uid": owner,
            "author_uid": uid,
            "author_nickname": user.get("nickname", ""),
            "body": text,
            "created_at": _now().isoformat(),
            "is_deleted": False,
        }
        self.db.collection(COMMENTS).document(comment["comment_id"]).set(comment)
        logger.info(f"comment added: {comment['comment_id']} on {comment['target']} by {uid}")
        return _projection(comment)

    def delete_comment(self, uid: str, comment_id: str) -> dict:
        doc = self.db.collection(COMMENTS).document(comment_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data or data.get("is_deleted"):
            raise AppError("COMMENT_NOT_FOUND")
        if uid not in (data.get("author_uid"), data.get("owner_uid")):
            raise AppPermissionError("ACCESS_DENIED")

        self.db.collection(COMMENTS).document(comment_id).update({
            "is_deleted": True,
            "deleted_by": uid,
            "deleted_at": _now().isoformat(),
        })
        return {"comment_id": comment_id, "deleted": True}


def _projection(comment: dict) -> dict:
    """내보내는 것. owner_uid는 나가지 않는다 — 화면이 쓸 일이 없고, 작품 페이지에서
    작가 uid는 페이지 응답이 이미 준다."""
    return {
        "comment_id": comment.get("comment_id"),
        "author_uid": comment.get("author_uid"),
        "author_nickname": comment.get("author_nickname", ""),
        "body": comment.get("body", ""),
        "created_at": comment.get("created_at"),
    }
