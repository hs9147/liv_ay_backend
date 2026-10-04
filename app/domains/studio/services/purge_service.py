"""한 작가의 Studio 데이터를 통째로 지운다 (A-2 수명주기 — 즉시 삭제·영구 삭제).

**왜 여기(studio-api)에 있는가.** 탈퇴는 app-api가 실행한다(`/admin/execute-withdrawals`).
그런데 거기서 이 삭제를 부를 수가 없다:

- `execute_withdraw`는 `app/shared/user_service.py`에 있고, import 계약이
  `app.shared → app.domains`를 금지한다(.importlinter 계약 2).
- app-api에 studio를 실어서 우회할 수도 없다 — 분산 체제상 별개 배포 단위다.
- 서비스 간 동기 HTTP도 같은 규칙이 막는다.

그 규칙이 답까지 말한다: **공유 데이터 계층에 쓰고 소비 측이 읽는다**
(`world/services/event_report_service`가 같은 이유로 같은 모양이다). app-api는
users 문서에 표식만 남기고, 여기가 그것을 읽어 지운다.

**노드를 하나씩 지우지 않는다.** `delete_node`는 참조 중인 노드를 거절하는데
(`_find_referrers`), 계정 전체를 지울 때는 노드들이 서로를 참조하므로 아무것도
지워지지 않는다. 순서를 맞춰 돌더라도 그 검사가 노드마다 owner 전체를 훑어
비용이 제곱으로 붙는다(`_node_count` 주석의 실측: 90초 → 291초). owner 스코프
일괄이면 세 저장소가 uid 하나로 잡힌다.

**발행물은 지우지 않는다.** A-2는 "발행되어 서비스 중인 콘텐츠는 대상이 아니다"라고
못박는다. 그래서 `contents/` 아래는 건드리지 않는다 — 웹툰·쇼츠 발행 바이트가 거기
있는 것이 그 규칙의 이행이다(업로드 스키마 §3).
"""
import logging

from google.cloud.firestore import DELETE_FIELD
from google.cloud.firestore_v1.base_query import FieldFilter

from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.shared.vn_preview import delete_owner_preview_data

logger = logging.getLogger(__name__)

# app-api가 남기는 표식. 이 필드가 있으면 이 작가의 Studio 데이터를 지울 때가 된 것이다.
PURGE_FLAG = "studio_purge_requested_at"

# 한 번에 처리할 사람 수. Cloud Scheduler가 매시간 부르므로 남으면 다음 시간에 잇는다 —
# 한 번에 다 하려다 요청이 끊기면 어디까지 했는지가 표식에만 남는다(그래서 멱등이다).
COHORT_LIMIT = 50

# 본문·번역·임베딩. 셋 다 owner_uid를 들고 있어 사람 단위로 한 번에 지운다.
_OWNER_TABLES = ("studio_scene_nodes", "studio_work_translations", "studio_rag")


class StudioPurgeService:
    def __init__(self, db, sb=None):
        self.db = db
        self.graph = StudioNodeGraphService(db, sb)
        self.sb = self.graph.sb

    def purge_owner(self, uid: str) -> dict:
        """이 작가의 노드·본문·번역·임베딩·에셋을 지운다. 지운 수를 돌려준다."""
        from app.domains.studio.services.node_publish_service import (
            StudioNodePublishService,
        )
        from app.shared.media_storage import delete_prefix

        delete_owner_preview_data(self.db, uid)

        col = self.db.collection("studio_nodes")
        docs = [d.to_dict() or {}
                for d in col.where(filter=FieldFilter("owner_uid", "==", uid)).stream()]

        # 마커부터 내린다 (결정 5). Work를 지운 뒤에는 내릴 주체가 없다 — 발행물은
        # 남아서 서비스되는데 관할만 사라진 상태가 된다.
        publish = StudioNodePublishService(self.db)
        for node in docs:
            if node.get("type") != "work":
                continue
            try:
                publish.release_if_linked(uid, node["node_id"])
            except Exception as e:
                # 발행물 쪽 사정으로 못 내렸다고 삭제를 멈추지 않는다 — 그러면 산문이
                # 계속 남는다. 못 내린 것은 로그로 남긴다.
                logger.warning(f"purge: release failed for {node.get('node_id')}: {e}")

        for node in docs:
            node_id = node["node_id"]
            ref = col.document(node_id)
            for snap in ref.collection("versions").stream():
                ref.collection("versions").document(snap.to_dict()["version_no"]).delete()
            ref.delete()

        for table in _OWNER_TABLES:
            self.sb.table(table).delete().eq("owner_uid", uid).execute()

        try:
            assets = delete_prefix(f"studio_assets/{uid}/")
            # 이관본도 함께. 남기면 지운 산문이 그 JSON 안에 그대로 남는다.
            delete_prefix(f"studio_archive/{uid}/")
        except Exception as e:
            logger.warning(f"purge: asset delete failed for {uid}: {e}")
            assets = 0

        logger.info(f"studio purged: {len(docs)} node(s), {assets} asset(s) for {uid}",
                    extra={"op": "studio.purge", "uid": uid})
        return {"nodes": len(docs), "assets": assets}

    def run_withdrawn_cohort(self) -> dict:
        """표식이 붙은 사람들을 지운다 (Cloud Scheduler 매시간).

        **표식은 마지막에 지운다.** 중간에 끊기면 다음 시간에 같은 사람을 다시 잡고,
        이미 없는 것을 지우는 일은 전부 무해하다.

        조회는 `!= None`이고 Firestore는 그것을 IS_NOT_NULL로 바꾼다 — 표식이 붙은
        적 없는 사용자는 필드 자체가 없어 애초에 걸리지 않는다.
        """
        users = self.db.collection("users")
        pending = list(users.where(filter=FieldFilter(PURGE_FLAG, "!=", None)).stream())

        purged, nodes = 0, 0
        for doc in pending[:COHORT_LIMIT]:
            result = self.purge_owner(doc.id)   # users 문서 ID가 uid다
            users.document(doc.id).update({PURGE_FLAG: DELETE_FIELD})
            purged += 1
            nodes += result["nodes"]

        return {"purged_users": purged, "purged_nodes": nodes,
                "remaining": max(len(pending) - COHORT_LIMIT, 0)}
