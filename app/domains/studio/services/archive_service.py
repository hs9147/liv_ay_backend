"""만료 작가의 Studio 데이터를 재워 두고, 재구독하면 되살린다 (A-2 ②).

수명주기의 가운데 단계다. ①(읽기 전용)은 게이트가 이미 하고 있고(`deps.require_pro`),
③(영구 삭제)은 `storage.lifecycle.json`의 `studio_archive/` 365일 규칙이 한다.
즉 여기가 그 규칙이 지울 **대상을 만드는 자리**다 — 지금까지 그 규칙은 아무것도
가리키지 않고 있었다.

**Firestore와 Supabase는 지우고, 그림은 지우지 않는다.** 되살릴 때 문서는 JSON에서
다시 세울 수 있지만 그림은 그럴 수 없다. 대신 Archive 클래스로 내려 재워 둔다(A-2 ②).
그래서 이 단계는 "삭제"가 아니라 "이관"이고, 진짜 삭제는 1년 뒤 lifecycle이 한다.

**아카이브 본문에는 번역이 따로 들어간다.** 노드 응답에는 없기 때문이다(007) —
`get_node`만 담으면 되살린 작품에서 번역이 통째로 사라진다.
"""
import logging
from datetime import datetime, timedelta, timezone

from google.cloud.firestore import DELETE_FIELD
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError
from app.shared.vn_preview import delete_owner_preview_data, delete_expired_preview_data
from app.domains.studio.services.node_graph_service import (
    _SCENE_SUPABASE_FIELDS,
    _TRANSLATIONS_TABLE,
    StudioNodeGraphService,
)

logger = logging.getLogger(__name__)

ARCHIVE_ROOT = "studio_archive"
# A-2 ②: 만료 +1개월. 그 전까지는 읽기 전용으로 그대로 둔다(①).
ARCHIVE_AFTER = timedelta(days=30)
# 아카이브가 끝난 사람. 다시 잡지 않으려고 남긴다.
ARCHIVED_FLAG = "studio_archived_at"
COHORT_LIMIT = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


def archive_path(uid: str) -> str:
    """사람마다 한 벌. 여러 벌을 남기면 어느 것이 최신인지를 또 정해야 한다."""
    return f"{ARCHIVE_ROOT}/{uid}/project.json"


class StudioArchiveService:
    def __init__(self, db, sb=None):
        self.db = db
        self.graph = StudioNodeGraphService(db, sb)
        self.sb = self.graph.sb

    # ── ② 이관 ───────────────────────────────────────────────

    def archive_owner(self, uid: str) -> dict:
        from app.shared.media_storage import (
            set_prefix_storage_class,
            upload_json,
        )

        col = self.db.collection("studio_nodes")
        raw = [d.to_dict() or {}
               for d in col.where(filter=FieldFilter("owner_uid", "==", uid)).stream()]
        if not raw:
            return {"nodes": 0, "assets": 0}

        # 씬 본문이 합쳐진 모양으로 담는다 — 버전 스냅샷과 같은 직렬화다(§3).
        nodes = [self.graph.get_node(uid, n["node_id"]) for n in raw]
        translations = {
            n["node_id"]: {
                loc: self.graph.work_translation(uid, n["node_id"], loc)
                for loc in (n.get("translations_locales") or [])
            }
            for n in raw if n.get("type") == "work" and n.get("translations_locales")
        }
        payload = {"uid": uid, "archived_at": _now().isoformat(),
                   "nodes": nodes, "translations": translations}
        upload_json(payload, archive_path(uid))
        delete_owner_preview_data(self.db, uid)

        for node in raw:
            ref = col.document(node["node_id"])
            for snap in ref.collection("versions").stream():
                ref.collection("versions").document(snap.to_dict()["version_no"]).delete()
            ref.delete()
        for table in ("studio_scene_nodes", _TRANSLATIONS_TABLE, "studio_rag"):
            self.sb.table(table).delete().eq("owner_uid", uid).execute()

        try:
            assets = set_prefix_storage_class(f"studio_assets/{uid}/", "ARCHIVE")
        except Exception as e:
            # 클래스 전환은 요금 최적화다. 실패했다고 이관을 되돌리면 JSON은 이미 나가
            # 있고 문서는 지워진 어중간한 상태가 된다.
            logger.warning(f"archive: storage class change failed for {uid}: {e}")
            assets = 0

        logger.info(f"studio archived: {len(nodes)} node(s) for {uid}",
                    extra={"op": "studio.archive", "uid": uid})
        return {"nodes": len(nodes), "assets": assets}

    def run_expired_cohort(self) -> dict:
        """만료 +1개월이 지난 작가를 이관한다 (Cloud Scheduler 매시간).

        `pro_creator`는 제외한다 — 등급은 만료가 없는 다른 축이고(`deps._is_pro_plan`),
        그 사람의 작업물은 만료 사용자의 것이 아니다.
        """
        users = self.db.collection("users")
        delete_expired_preview_data(self.db, _now())
        cutoff = _now() - ARCHIVE_AFTER
        candidates = users.where(
            filter=FieldFilter("subscription.expires_at", "<", cutoff)).stream()

        archived, nodes = 0, 0
        for doc in candidates:
            if archived >= COHORT_LIMIT:
                break
            data = doc.to_dict() or {}
            if data.get(ARCHIVED_FLAG) or data.get("is_withdrawn"):
                continue
            grade = data.get("creator_grade")
            if isinstance(grade, dict) and grade.get("grade") == "pro_creator":
                continue
            result = self.archive_owner(doc.id)
            if result["nodes"] == 0:
                continue    # 지울 것이 없던 사람에게 표식을 남기지 않는다
            users.document(doc.id).update({ARCHIVED_FLAG: _now()})
            archived += 1
            nodes += result["nodes"]

        return {"archived_users": archived, "archived_nodes": nodes}

    # ── 재구독 복원 ──────────────────────────────────────────

    def restore_owner(self, uid: str) -> dict:
        """이관본을 되살린다. 재구독한 본인이 부른다 (A-2 ② "재구독 시 복원 제공").

        **지금 노드가 하나라도 있으면 거절한다.** 되살리기는 통째로 덮어쓰는 동작이라,
        이관 뒤에 새로 만든 작업이 있으면 그것이 소리 없이 사라진다.
        """
        from app.shared.media_storage import download_json, set_prefix_storage_class

        col = self.db.collection("studio_nodes")
        existing = list(col.where(filter=FieldFilter("owner_uid", "==", uid)).stream())
        if existing:
            raise AppError("STUDIO_ARCHIVE_RESTORE_NOT_EMPTY", nodes=len(existing))

        payload = download_json(archive_path(uid))
        if payload is None:
            raise AppError("STUDIO_ARCHIVE_NOT_FOUND")

        for node in payload.get("nodes") or []:
            body = {k: node.pop(k) for k in list(_SCENE_SUPABASE_FIELDS) if k in node}
            col.document(node["node_id"]).set(node)
            if node.get("type") == "scene" and body:
                self.graph._write_scene_body(uid, node["node_id"], body)
        for work_id, by_locale in (payload.get("translations") or {}).items():
            for locale, entries in by_locale.items():
                self.graph.write_work_translation(uid, work_id, locale, entries)

        try:
            set_prefix_storage_class(f"studio_assets/{uid}/", "STANDARD")
        except Exception as e:
            logger.warning(f"restore: storage class change failed for {uid}: {e}")

        try:
            self.db.collection("users").document(uid).update({ARCHIVED_FLAG: DELETE_FIELD})
        except Exception as e:
            # 표식은 장부일 뿐이다. 이미 되살아난 것을 이것 때문에 실패로 돌리면
            # 작가는 복원이 안 됐다고 듣는데 노드는 서 있다.
            logger.warning(f"restore: could not clear {ARCHIVED_FLAG} for {uid}: {e}")
        count = len(payload.get("nodes") or [])
        logger.info(f"studio restored: {count} node(s) for {uid}",
                    extra={"op": "studio.restore", "uid": uid})
        return {"nodes": count}

    def has_archive(self, uid: str) -> dict:
        """되살릴 것이 있는가 — 화면이 복원 버튼을 그릴지 정하는 값."""
        from app.shared.media_storage import download_json

        payload = download_json(archive_path(uid))
        if payload is None:
            return {"exists": False}
        return {"exists": True, "archived_at": payload.get("archived_at"),
                "nodes": len(payload.get("nodes") or [])}
