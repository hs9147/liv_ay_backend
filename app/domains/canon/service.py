"""콘텐츠 = 원문 + 도서관. 원문을 GCS에 두고, 짓고, Firestore에 작은 메타(`contents_private.canon`)를 남긴다.

창작자가 하는 일은 셋뿐이다: 원문 올리기, 인물 카드 다듬기(소개·소속), 시작 시점 정하기.
예전 콘텐츠 필드(characters·events·scenes·initial_relations)는 만들지도 읽지도 않는다.
"""
from datetime import datetime, timezone
import logging
import uuid
from typing import Callable

from app.core.errors import AppError, AppPermissionError
from app.domains.canon.build import CanonBuilder
from app.domains.canon.store import CanonStore

logger = logging.getLogger(__name__)

VERSION = 1
MAX_SOURCE_CHARS = 5_000_000      # 한국어 번역 전권도 들어가는 크기


def _now() -> datetime:
    return datetime.now(timezone.utc)


def source_path(content_id: str) -> str:
    return f"canon/{content_id}/source.txt"


def upload_source(content_id: str, text: str) -> str:
    from google.cloud import storage
    from app.core.config import get_settings
    bucket = get_settings().gcs_bucket_name
    storage.Client().bucket(bucket).blob(source_path(content_id)).upload_from_string(
        text, content_type="text/plain; charset=utf-8")
    return f"gs://{bucket}/{source_path(content_id)}"


def download_source(url: str) -> str:
    from app.shared.context_storage import download_context
    return download_context(url)


class CanonContents:
    def __init__(self, db, store: CanonStore, upload: Callable[[str, str], str] = upload_source,
                 download: Callable[[str], str] = download_source, builder=CanonBuilder):
        self.db, self.store, self.upload, self.download, self.builder = db, store, upload, download, builder

    def _pub(self, content_id):
        return self.db.collection("contents_public").document(content_id)

    def _priv(self, content_id):
        return self.db.collection("contents_private").document(content_id)

    def _owned(self, uid: str, content_id: str) -> tuple[dict, dict]:
        pub, priv = self._pub(content_id).get(), self._priv(content_id).get()
        if not pub.exists or not priv.exists or (pub.to_dict() or {}).get("is_deleted"):
            raise AppError("CONTENT_NOT_FOUND")
        if (pub.to_dict() or {}).get("author_uid") != uid:
            raise AppPermissionError("NOT_CONTENT_OWNER")
        return pub.to_dict() or {}, priv.to_dict() or {}

    def _readable(self, uid: str, content_id: str) -> dict:
        """주인은 언제나, 다른 사람은 공개된 콘텐츠만."""
        pub, priv = self._pub(content_id).get(), self._priv(content_id).get()
        p = (pub.to_dict() or {}) if pub.exists else {}
        if not pub.exists or not priv.exists or p.get("is_deleted"):
            raise AppError("CONTENT_NOT_FOUND")
        if p.get("author_uid") != uid and not p.get("is_published"):
            raise AppPermissionError("CONTENT_NOT_PUBLISHED")
        return priv.to_dict() or {}

    # ── 원문 올리기 ──────────────────────────────────────

    def create(self, uid: str, nickname: str, title: str, synopsis: str, is_adult: bool, text: str) -> str:
        """새 콘텐츠: 공개·비공개 문서를 만들고 원문을 올린다. 짓기는 build()가 따로 한다."""
        text = text.strip()
        if not text:
            raise AppError("SOURCE_EMPTY")
        if len(text) > MAX_SOURCE_CHARS:
            raise AppError("SOURCE_TOO_LONG", max=MAX_SOURCE_CHARS)
        content_id = f"cnt_{uuid.uuid4().hex[:12]}"
        url = self.upload(content_id, text)
        now = _now()
        self._pub(content_id).set({
            "content_id": content_id, "author_uid": uid, "author_nickname": nickname,
            "title": title, "synopsis": synopsis, "status": "saved", "thumbnail_url": None,
            "eval_score": 0, "avg_rating": 0.0, "rating_count": 0, "play_count": 0, "unique_user_count": 0,
            "is_published": False, "is_adult": is_adult, "max_players": 1, "is_deleted": False,
            "is_featured": False, "featured_until": None, "is_trending": False, "trending_until": None,
            "created_at": now, "updated_at": now,
        })
        self._priv(content_id).set({
            "content_id": content_id, "author_uid": uid,
            "canon": {"source_url": url, "status": "building", "version": VERSION, "start_chapter": 1},
        })
        return content_id

    def replace_source(self, uid: str, content_id: str, title: str, synopsis: str, is_adult: bool,
                       text: str) -> None:
        """다시 발행: 원문을 갈아 끼우고 다시 짓게 한다. 공개 중이면 저장 상태로 돌린다."""
        self._owned(uid, content_id)
        if not text.strip():
            raise AppError("SOURCE_EMPTY")
        url = self.upload(content_id, text.strip())
        self._pub(content_id).set({"title": title, "synopsis": synopsis, "is_adult": is_adult,
                                   "status": "saved", "is_published": False, "updated_at": _now()},
                                  merge=True)
        self._priv(content_id).set({"canon": {"source_url": url, "status": "building"}}, merge=True)

    def prepare_rebuild(self, uid: str, content_id: str) -> str:
        """이미 올라간 원문으로 다시 짓기(이관된 콘텐츠 포함). 원문을 돌려준다."""
        _, priv = self._owned(uid, content_id)
        url = (priv.get("canon") or {}).get("source_url") or ""
        text = self.download(url) if url else ""
        if not text.strip():
            raise AppError("SOURCE_MISSING")
        self._priv(content_id).set({"canon": {"status": "building"}}, merge=True)
        return text

    async def build(self, content_id: str, text: str, max_chapters: int | None = None) -> dict:
        """짓는다. 끝나면 status=ready, 실패하면 failed를 남긴다(백그라운드에서 부른다)."""
        try:
            adult = bool((self._pub(content_id).get().to_dict() or {}).get("is_adult"))
            result = await self.builder(self.store, is_adult=adult).build(content_id, text, max_chapters=max_chapters)
        except Exception:
            logger.exception(f"canon build failed: {content_id}")
            self._priv(content_id).set({"canon": {"status": "failed"}}, merge=True)
            raise
        self._priv(content_id).set({"canon": {
            "status": "ready", "version": VERSION,
            "chapters": result["chapters"], "characters": result["characters"],
            "overview": result["overview"], "failed_chapters": result["failed_chapters"],
            "world": result.get("world") or {},
            "chapter_titles": result.get("chapter_titles") or [],
            "built_at": _now().isoformat(),
        }}, merge=True)
        self._pub(content_id).set({"updated_at": _now()}, merge=True)
        return result

    # ── 보기 ─────────────────────────────────────────────

    def status(self, uid: str, content_id: str) -> dict:
        canon = self._readable(uid, content_id).get("canon") or {}
        return {k: canon.get(k) for k in ("status", "chapters", "characters", "overview",
                                          "failed_chapters", "start_chapter", "built_at", "chapter_titles")}

    async def characters(self, uid: str, content_id: str, q: str = "", offset: int = 0,
                         limit: int = 50) -> dict:
        self._readable(uid, content_id)
        rows = await self.store.get("canon_characters", content_id)
        if q.strip():
            rows = [c for c in rows if q in c["name"] or any(q in a for a in c.get("aliases") or [])]
        rows.sort(key=lambda c: (-c["appearances"], c["first_chapter"]))
        return {"total": len(rows), "characters": rows[offset:offset + limit]}

    # ── 다듬기 ───────────────────────────────────────────

    async def update_card(self, uid: str, content_id: str, character_id: str, fields: dict) -> None:
        self._owned(uid, content_id)
        if not await self.store.update_character(content_id, character_id, fields):
            raise AppError("CHARACTER_NOT_FOUND")

    def update_settings(self, uid: str, content_id: str, *, title: str | None = None,
                        synopsis: str | None = None, is_adult: bool | None = None,
                        start_chapter: int | None = None) -> None:
        _, priv = self._owned(uid, content_id)
        if start_chapter is not None:
            total = (priv.get("canon") or {}).get("chapters")
            if start_chapter < 1 or (total and start_chapter > total):
                raise AppError("START_CHAPTER_OUT_OF_RANGE", max=total)
            self._priv(content_id).set({"canon": {"start_chapter": start_chapter}}, merge=True)
        pub = {k: v for k, v in (("title", title), ("synopsis", synopsis), ("is_adult", is_adult)) if v is not None}
        if pub:
            # 공개 콘텐츠를 고치면 다시 저장 상태로(기존 규칙)
            self._pub(content_id).set({**pub, "status": "saved", "is_published": False, "updated_at": _now()},
                                      merge=True)


_builds: set = set()   # 백그라운드 짓기가 GC되지 않게 잡아 둔다


def start_background_build(svc: CanonContents, content_id: str, text: str) -> None:
    """지금 돌고 있는 이벤트 루프에 짓기를 띄운다(요청 처리 중에 부른다)."""
    import asyncio
    task = asyncio.get_running_loop().create_task(svc.build(content_id, text))
    _builds.add(task)
    task.add_done_callback(_builds.discard)


def create_for_studio(db, author_uid: str, *, content_id: str | None, title: str, synopsis: str,
                      is_adult: bool, text: str, nickname: str = "") -> str:
    """Studio 발행 포트 구현: 새로 만들거나 원문을 갈아 끼우고, 도서관을 백그라운드로 짓는다."""
    from app.domains.canon.store import get_canon_store
    store = get_canon_store()
    if store is None:
        raise AppError("CANON_STORE_UNAVAILABLE")
    svc = CanonContents(db, store)
    if content_id:
        svc.replace_source(author_uid, content_id, title, synopsis, is_adult, text)
    else:
        content_id = svc.create(author_uid, nickname, title, synopsis, is_adult, text)
    start_background_build(svc, content_id, text)
    return content_id


async def build_content(content_id: str, text: str, max_chapters: int | None = None) -> dict:
    """CLI용: 원문을 올리고 바로 짓는다(Firestore 문서가 이미 있어야 한다)."""
    from app.core.firebase import get_db
    from app.domains.canon.store import get_canon_store
    store = get_canon_store()
    if store is None:
        raise RuntimeError("canon store is not configured (POSTGRES_DSN or SUPABASE_URL)")
    db = get_db()
    url = upload_source(content_id, text)
    db.collection("contents_private").document(content_id).set(
        {"canon": {"source_url": url, "status": "building", "version": VERSION}}, merge=True)
    return await CanonContents(db, store).build(content_id, text, max_chapters=max_chapters)


PENDING = ("source_only", "failed")


async def build_pending(contents: "CanonContents", only: list[str] | None = None) -> list[dict]:
    """원문만 있거나 실패한 콘텐츠를 하나씩 짓는다. 하나가 실패해도 다음으로 넘어간다.

    building·ready는 건드리지 않는다 — 다른 짓기가 돌고 있거나 이미 끝난 것이다.
    """
    report = []
    # 목록을 먼저 다 읽는다. 스트림을 연 채로 몇 분씩 지으면 Firestore가 스트림을 끊는다(운영 실측).
    docs = [(d.id, d.to_dict() or {}) for d in contents.db.collection("contents_private").stream()]
    for doc_id, data in docs:
        canon = data.get("canon") or {}
        if (only and doc_id not in only) or canon.get("status") not in PENDING or not canon.get("source_url"):
            continue
        row = {"content_id": doc_id}
        try:
            text = contents.download(canon["source_url"])
            contents._priv(doc_id).set({"canon": {"status": "building"}}, merge=True)
            result = await contents.build(doc_id, text)
            row.update(status="ready", chapters=result["chapters"], characters=result["characters"],
                       failed_chapters=result["failed_chapters"])
        except Exception as e:          # build()가 failed를 남긴다
            row.update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
        logger.info(f"canon build_pending: {row}")
        report.append(row)
    return report
