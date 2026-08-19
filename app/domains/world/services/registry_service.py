"""세계 레지스트리 — 목록·소유·위임·계보의 런타임 레코드 (liv_ay_world D-3).

**커널은 월드 1개만 안다.** 세계가 여럿이라는 사실과 그 사이의 관계(소유·위임·계보·
하역 여부)는 커널이 강제할 수 없으므로 여기가 그 자리다.

studio의 `world` 노드가 `worldId`의 원본이고, 여기 레코드는 **런타임 상태**다 — 둘은
같은 목록이 아니다. 그래서 등록은 최초 사용 시점의 upsert로 두고 studio 연계를
전제하지 않는다.

레이아웃: `worlds/{worldId}`
"""
import logging
from datetime import datetime, timezone

from google.cloud.firestore_v1.base_query import FieldFilter

from app.models.world import (
    WorldEnterResult,
    WorldLifecycle,
    WorldRecord,
    WorldUnloadCandidate,
    WorldUnloadPlan,
    WorldVisibility,
)

logger = logging.getLogger(__name__)

COLLECTION = "worlds"
OCCUPANCY = "world_occupancy"
REPORTS = "world_event_reports"


class WorldNotFound(Exception):
    code = "WORLD_NOT_FOUND"


class WorldForbidden(Exception):
    code = "WORLD_FORBIDDEN"


class WorldUnloaded(Exception):
    """하역된 세계에는 바로 들어갈 수 없다 — 부활이 먼저다 (D-3 ②)."""
    code = "WORLD_UNLOADED"


class WorldOccupied(Exception):
    """재실자가 있는 세계는 하역할 수 없다 — 유일한 존재가 함께 사라진다."""
    code = "WORLD_OCCUPIED"


class WorldOccupancyMismatch(Exception):
    """나가려는 세계와 서버가 아는 재실이 다르다 — 낡은 클라이언트의 요청이다."""
    code = "WORLD_OCCUPANCY_MISMATCH"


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

    # ── 재실 (occupancy) ──
    #
    # 저장 구조가 R-13을 강제한다: 문서 ID가 uid이므로 한 사용자의 재실은 한 세계뿐이다.
    # 진입은 **문서 1건 덮어쓰기**이므로 "A에서 빠졌지만 B에 아직 없는" 창도, "두 세계에
    # 동시에 있는" 창도 생기지 않는다 — D-3 ①(B 진입 성공 → A 제거)이 구조로 성립한다.

    def where_is(self, uid: str) -> str | None:
        doc = self._db.collection(OCCUPANCY).document(uid).get()
        return (doc.to_dict() or {}).get("worldId") if doc.exists else None

    def occupants(self, world_id: str) -> list[str]:
        query = self._db.collection(OCCUPANCY).where(
            filter=FieldFilter("worldId", "==", world_id))
        return [d.id for d in query.stream()]

    def _fresh_occupants(self, world_id: str, now, stale_after_seconds: int) -> list[str]:
        """지금도 안에 있다고 믿을 만한 재실자.

        퇴장 신고 없이 죽은 클라이언트의 기록은 영원히 남는다. 그것을 그대로 믿으면
        **아무도 없는 세계가 영원히 하역되지 않는다.** 유휴 문턱과 같은 잣대로 낡은
        기록을 무시한다 — 그만큼 조용했다면 안에 있다고 볼 근거도 같이 사라진다.
        """
        query = self._db.collection(OCCUPANCY).where(
            filter=FieldFilter("worldId", "==", world_id))
        fresh = []
        for doc in query.stream():
            entered = (doc.to_dict() or {}).get("enteredAt")
            if entered is None:
                # 시각을 남기지 않던 시절의 기록. 낡았다고 단정할 근거가 없으므로 믿는다.
                fresh.append(doc.id)
            elif (now - entered).total_seconds() < stale_after_seconds:
                fresh.append(doc.id)
        return fresh

    def enter(self, world_id: str, uid: str) -> WorldEnterResult:
        """세계에 들어간다. 다른 세계에 있었으면 그 세계에서 빠진다 (= 이동).

        판정·하역 확인을 **먼저** 하므로 실패하면 이전 재실이 그대로 남는다 —
        되돌릴 수 없는 쪽을 나중에 두는 순서다.
        """
        record = self.require_may_enter(world_id, uid)
        if record.lifecycle != WorldLifecycle.LIVE:
            raise WorldUnloaded(world_id)

        previous = self.where_is(uid)
        if previous == world_id:
            return WorldEnterResult(worldId=world_id, leftWorldId=None)

        # `enteredAt`은 하역 정책이 **낡은 재실 기록**을 걸러 내는 근거다. 클라이언트가
        # 강제 종료되면 퇴장 신고가 오지 않고, 그 기록이 남아 그 세계를 영원히 하역
        # 후보에서 빼 놓는다 — 아무도 없는 세계가 계속 자리를 차지한다.
        self._db.collection(OCCUPANCY).document(uid).set(
            {"uid": uid, "worldId": world_id,
             "enteredAt": datetime.now(timezone.utc)})
        return WorldEnterResult(worldId=world_id, leftWorldId=previous)

    def leave(self, world_id: str, uid: str) -> str | None:
        """세계에서 나간다. 이미 없으면 아무 일도 하지 않는다 (멱등).

        나가려는 세계와 서버가 아는 재실이 다르면 거절한다 — 낡은 클라이언트가 A를
        떠난다고 보고했는데 실제로는 이미 B에 들어가 있는 경우, 그 요청대로 B에서
        빼면 잘못된 믿음에 따라 행동하는 것이 된다.
        """
        previous = self.where_is(uid)
        if previous is None:
            return None
        if previous != world_id:
            raise WorldOccupancyMismatch(f"{uid}: in {previous}, asked to leave {world_id}")
        self._db.collection(OCCUPANCY).document(uid).delete()
        return previous

    # ── lifecycle 전이 (하역·부활) ──
    #
    # 결정은 서버가 주관하지만 **실행은 런타임**이다 — 스냅샷을 들고 있는 쪽이 클라이언트다
    # (WorldArchive.Unload/Revive). 그래서 이 전이는 클라이언트가 보고하고 서버가 불변식을
    # 검증하는 형태다. 서버가 "무엇을 내릴지" 고르는 정책은 별건이다 (K-11 예산).

    def unload(self, world_id: str, uid: str) -> WorldRecord:
        record = self.get(world_id)
        if record.ownerUid != uid and uid not in record.ministers:
            raise WorldForbidden(world_id)
        occupants = self.occupants(world_id)
        if occupants:
            # 안에 있는 비아토레가 함께 사라진다 — 먼저 내보내야 한다
            raise WorldOccupied(f"{world_id}: {len(occupants)} occupant(s)")
        record.lifecycle = WorldLifecycle.UNLOADED
        self._db.collection(COLLECTION).document(world_id).set(record.model_dump())
        return record

    def revive(self, world_id: str, uid: str) -> WorldRecord:
        record = self.get(world_id)
        if not self.may_enter(record, uid):
            raise WorldForbidden(world_id)
        record.lifecycle = WorldLifecycle.LIVE
        self._db.collection(COLLECTION).document(world_id).set(record.model_dump())
        return record

    # ── 하역 정책 (K-11) ──
    #
    # "서버 최적화가 월드의 소멸을 주관한다"의 서버 측 구현이다. **고르기만 한다** —
    # 스냅샷을 들고 있는 쪽이 런타임이므로 실행은 클라이언트다.
    #
    # 정렬 기준은 **유휴 시간**이고 메모리 예산은 여기에 들어오지 않는다. K-11(월드당
    # 529KB)은 "몇 개까지 살릴 수 있는가"를 계산하는 입력이고, 그 상한은 런타임의
    # 가용 메모리를 아는 쪽이 정한다 — 서버는 그 값을 모른다. 상한이 정해지면
    # 호출자가 앞에서부터 필요한 만큼 자르면 된다.

    def unload_candidates(self, now, idle_after_seconds: int,
                          limit: int = 50) -> WorldUnloadPlan:
        """지금 내려도 되는 세계를 유휴가 긴 순서로 고른다.

        세 가지를 모두 만족해야 후보다:

        1. `lifecycle == LIVE` — 이미 내려간 것을 또 내리지 않는다.
        2. **재실자가 없다** — 안에 비아토레가 있는 세계를 내리면 유일한 존재가 함께
           사라진다. `unload`도 같은 검사를 하므로 이중이지만, 후보 목록에 올려 두면
           런타임이 시도했다가 거절당하는 왕복이 생긴다.
        3. **활동 기록이 있고 그것이 충분히 오래됐다.** 보고가 한 번도 없던 세계는
           건너뛴다 — 등록만 되고 런타임이 들고 있지 않다는 뜻이므로 내릴 것이 없다.
        4. **살아 있는 자식이 없다 — 계보의 잎부터 지운다.** 자식은 부모의
           `CommandEnvelope`를 공유하므로 부모를 먼저 내려도 메모리가 돌아오지 않는다
           (liv_ay_world 설정 분석 §12). 잎이 내려가면 다음 회차에 부모가 잎이 된다.
        """
        query = self._db.collection(COLLECTION).where(
            filter=FieldFilter("lifecycle", "==", WorldLifecycle.LIVE))

        live = [WorldRecord(**(doc.to_dict() or {})) for doc in query.stream()]
        live_parents = {r.parentWorldId for r in live if r.parentWorldId}

        scanned = 0
        candidates: list[WorldUnloadCandidate] = []
        for record in live:
            scanned += 1
            if record.worldId in live_parents:
                continue
            if self._fresh_occupants(record.worldId, now, idle_after_seconds):
                continue
            last = self._last_report_at(record.worldId)
            if last is None:
                continue
            idle = int((now - last).total_seconds())
            if idle < idle_after_seconds:
                continue
            candidates.append(WorldUnloadCandidate(
                worldId=record.worldId, ownerUid=record.ownerUid,
                lastReportAt=last, idleSeconds=idle))

        candidates.sort(key=lambda c: (-c.idleSeconds, c.worldId))
        return WorldUnloadPlan(
            idleAfterSeconds=idle_after_seconds, scanned=scanned,
            candidates=candidates[:limit])

    def _last_report_at(self, world_id: str):
        doc = self._db.collection(REPORTS).document(world_id).get()
        return (doc.to_dict() or {}).get("lastReportAt") if doc.exists else None
