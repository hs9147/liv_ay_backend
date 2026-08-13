"""세계 레지스트리 — 목록·소유·위임·계보의 런타임 레코드 (liv_ay_world D-3).

**커널은 월드 1개만 안다.** 세계가 여럿이라는 사실과 그 사이의 관계(소유·위임·계보·
하역 여부)는 커널이 강제할 수 없으므로 여기가 그 자리다.

studio의 `world` 노드가 `worldId`의 원본이고, 여기 레코드는 **런타임 상태**다 — 둘은
같은 목록이 아니다. 그래서 등록은 최초 사용 시점의 upsert로 두고 studio 연계를
전제하지 않는다.

레이아웃: `worlds/{worldId}`
"""
import logging

from app.models.world import WorldLifecycle, WorldRecord, WorldVisibility

logger = logging.getLogger(__name__)

COLLECTION = "worlds"


class WorldNotFound(Exception):
    code = "WORLD_NOT_FOUND"


class WorldForbidden(Exception):
    code = "WORLD_FORBIDDEN"


class WorldRegistryService:
    def __init__(self, db):
        self._db = db

    # ── 조회·등록 ──

    def get(self, world_id: str) -> WorldRecord:
        doc = self._db.collection(COLLECTION).document(world_id).get()
        if not doc.exists:
            raise WorldNotFound(world_id)
        return WorldRecord(**(doc.to_dict() or {}))

    def register(self, world_id: str, owner_uid: str, visibility: str,
                 parent_world_id: str | None) -> WorldRecord:
        """최초 등록. 이미 있으면 소유자만 설정을 갱신할 수 있다."""
        if visibility not in WorldVisibility.ALL:
            raise WorldForbidden(f"unknown visibility: {visibility}")

        ref = self._db.collection(COLLECTION).document(world_id)
        existing = ref.get()
        if existing.exists:
            record = WorldRecord(**(existing.to_dict() or {}))
            if record.ownerUid != owner_uid:
                raise WorldForbidden(world_id)
            record.visibility = visibility
        else:
            record = WorldRecord(
                worldId=world_id, ownerUid=owner_uid, visibility=visibility,
                lifecycle=WorldLifecycle.LIVE, parentWorldId=parent_world_id,
            )
        ref.set(record.model_dump())
        return record

    # ── 접근 판정 (D-3 ③) ──

    @staticmethod
    def may_enter(record: WorldRecord, uid: str) -> bool:
        """그 세계 안에 있을 수 있는가.

        도미너스는 자기 세계에, 미니스터는 위임받은 세계에, 비아토레는 공개된 세계에.
        **이벤트 보고 권한도 같은 판정이다** — 세계 안에 있는 자만 그 세계의 사건을
        보고할 수 있다.
        """
        if record.ownerUid == uid or uid in record.ministers:
            return True
        return record.visibility == WorldVisibility.PUBLIC

    def require_may_enter(self, world_id: str, uid: str) -> WorldRecord:
        record = self.get(world_id)
        if not self.may_enter(record, uid):
            raise WorldForbidden(world_id)
        return record
