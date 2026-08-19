"""세계 레지스트리 — 등록·소유·접근 판정 (liv_ay_world D-3 ③).

판정은 하나다: **세계 안에 있을 수 있는 자**. 진입 허용과 이벤트 보고 권한이 같은
술어를 쓴다 — 세계 안에 있는 자만 그 세계의 사건을 보고할 수 있다.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.domains.world.services.registry_service import (
    WorldForbidden,
    WorldNotFound,
    WorldOccupancyMismatch,
    WorldOccupied,
    WorldRegistryService,
    WorldUnloaded,
)
from app.models.world import WorldRecord, WorldVisibility


class _FakeDoc:
    def __init__(self, store, key):
        self._store, self._key = store, key

    @property
    def exists(self):
        return self._key in self._store

    def to_dict(self):
        return self._store.get(self._key)

    def get(self):
        return self

    def set(self, data, merge=False):
        if merge and self._key in self._store:
            self._store[self._key].update(data)
        else:
            self._store[self._key] = dict(data)

    def delete(self):
        self._store.pop(self._key, None)


class _FakeQuery:
    def __init__(self, store, prefix, field, value):
        self._store, self._prefix = store, prefix
        self._field, self._value = field, value

    def stream(self):
        for key, data in list(self._store.items()):
            if key.startswith(f"{self._prefix}/") and data.get(self._field) == self._value:
                yield _FakeSnapshot(key.rsplit("/", 1)[-1], data)


class _FakeSnapshot:
    def __init__(self, doc_id, data=None):
        self.id = doc_id
        self._data = data

    def to_dict(self):
        return self._data


class _FakeCollection:
    def __init__(self, store, prefix):
        self._store, self._prefix = store, prefix

    def document(self, key):
        return _FakeDoc(self._store, f"{self._prefix}/{key}")

    def where(self, filter=None):
        return _FakeQuery(self._store, self._prefix, filter.field_path, filter.value)


class _FakeDb:
    def __init__(self):
        self.store = {}

    def collection(self, name):
        return _FakeCollection(self.store, name)


def _service():
    return WorldRegistryService(_FakeDb())


def test_register_creates_owner_record():
    s = _service()
    record = s.register("H-830512", "dominus", WorldVisibility.PRIVATE, None)

    assert record.ownerUid == "dominus"
    assert record.visibility == WorldVisibility.PRIVATE
    assert record.lifecycle == "live"
    assert record.parentWorldId is None


def test_register_keeps_lineage_of_branch():
    s = _service()
    record = s.register("H-830512-b1", "dominus", WorldVisibility.PRIVATE, "H-830512")
    assert record.parentWorldId == "H-830512", "분기 계보가 남아야 한다 (R-5)"


def test_non_owner_cannot_reconfigure():
    s = _service()
    s.register("H-830512", "dominus", WorldVisibility.PRIVATE, None)

    with pytest.raises(WorldForbidden):
        s.register("H-830512", "someone-else", WorldVisibility.PUBLIC, None)


def test_get_unknown_world_raises():
    with pytest.raises(WorldNotFound):
        _service().get("nope")


def test_private_world_admits_owner_and_ministers_only():
    record = WorldRecord(
        worldId="w", ownerUid="dominus", ministers=["minister"],
        visibility=WorldVisibility.PRIVATE,
    )
    may = WorldRegistryService.may_enter

    assert may(record, "dominus"), "도미너스는 자기 세계에"
    assert may(record, "minister"), "미니스터는 위임받은 세계에"
    assert not may(record, "viatore"), "비공개 세계에 비아토레는 들어갈 수 없다"


def test_public_world_admits_viatore():
    record = WorldRecord(worldId="w", ownerUid="dominus", visibility=WorldVisibility.PUBLIC)
    assert WorldRegistryService.may_enter(record, "viatore")


def test_require_may_enter_rejects_outsider():
    s = _service()
    s.register("H-830512", "dominus", WorldVisibility.PRIVATE, None)

    assert s.require_may_enter("H-830512", "dominus").ownerUid == "dominus"
    with pytest.raises(WorldForbidden):
        s.require_may_enter("H-830512", "viatore")


# ── 재실·lifecycle (슬라이스 3) ──


def test_enter_records_occupancy():
    s = _service()
    s.register("A", "dominus", WorldVisibility.PRIVATE, None)

    result = s.enter("A", "dominus")

    assert result.worldId == "A"
    assert result.leftWorldId is None
    assert s.where_is("dominus") == "A"
    assert s.occupants("A") == ["dominus"]


def test_moving_leaves_previous_world_in_one_write():
    """D-3 ①: B 진입이 성공한 뒤에 A에서 빠진다.

    저장 구조가 그 순서를 강제한다 — 재실 문서 ID가 uid이므로 진입은 덮어쓰기 1건이고,
    "A에서 빠졌지만 B에 아직 없는" 창이 존재하지 않는다.
    """
    s = _service()
    s.register("A", "dominus", WorldVisibility.PUBLIC, None)
    s.register("B", "dominus", WorldVisibility.PUBLIC, None)
    s.enter("A", "viatore")

    result = s.enter("B", "viatore")

    assert result.leftWorldId == "A", "이동이면 떠난 세계를 알려 준다"
    assert s.where_is("viatore") == "B"
    assert s.occupants("A") == [], "A에는 남아 있지 않다"
    assert s.occupants("B") == ["viatore"]


def test_failed_enter_keeps_previous_occupancy():
    """진입이 거절되면 이전 재실이 그대로 남는다 — 유일한 존재가 사라지지 않는다."""
    s = _service()
    s.register("A", "dominus", WorldVisibility.PUBLIC, None)
    s.register("secret", "someone", WorldVisibility.PRIVATE, None)
    s.enter("A", "viatore")

    with pytest.raises(WorldForbidden):
        s.enter("secret", "viatore")

    assert s.where_is("viatore") == "A", "실패해도 A에 그대로 있어야 한다"


def test_enter_unloaded_world_is_rejected():
    """D-3 ②: 하역된 세계는 부활이 먼저다. 서버가 대신 부활시키지 않는다."""
    s = _service()
    s.register("A", "dominus", WorldVisibility.PRIVATE, None)
    s.unload("A", "dominus")

    with pytest.raises(WorldUnloaded):
        s.enter("A", "dominus")

    s.revive("A", "dominus")
    assert s.enter("A", "dominus").worldId == "A"


def test_unload_is_rejected_while_occupied():
    """안에 있는 비아토레가 함께 사라진다 — 먼저 내보내야 한다."""
    s = _service()
    s.register("A", "dominus", WorldVisibility.PUBLIC, None)
    s.enter("A", "viatore")

    with pytest.raises(WorldOccupied):
        s.unload("A", "dominus")

    s.leave("A", "viatore")
    assert s.unload("A", "dominus").lifecycle == "unloaded"


def test_unload_requires_owner_or_minister():
    s = _service()
    s.register("A", "dominus", WorldVisibility.PUBLIC, None)

    with pytest.raises(WorldForbidden):
        s.unload("A", "viatore")


def test_leave_is_idempotent():
    s = _service()
    s.register("A", "dominus", WorldVisibility.PUBLIC, None)
    s.enter("A", "viatore")

    assert s.leave("A", "viatore") == "A"
    assert s.leave("A", "viatore") is None
    assert s.occupants("A") == []


def test_leave_rejects_stale_world_id():
    """낡은 클라이언트가 A를 떠난다고 하는데 실제로는 B에 있다 — B에서 빼지 않는다."""
    s = _service()
    s.register("A", "dominus", WorldVisibility.PUBLIC, None)
    s.register("B", "dominus", WorldVisibility.PUBLIC, None)
    s.enter("A", "viatore")
    s.enter("B", "viatore")

    with pytest.raises(WorldOccupancyMismatch):
        s.leave("A", "viatore")

    assert s.where_is("viatore") == "B", "잘못된 믿음에 따라 B에서 빼지 않는다"


# ── 하역 후보 선정 (K-11) ────────────────────────────────

NOW = datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc)


def _live_world(svc, world_id, uid="dominus", last_report_minutes=None, parent=None):
    svc.register(world_id, uid, WorldVisibility.PRIVATE, parent)
    if last_report_minutes is not None:
        svc._db.collection("world_event_reports").document(world_id).set(
            {"worldId": world_id,
             "lastReportAt": NOW - timedelta(minutes=last_report_minutes)})


def test_idle_world_is_a_candidate_and_busy_one_is_not():
    svc = _service()
    _live_world(svc, "idle", last_report_minutes=120)
    _live_world(svc, "busy", last_report_minutes=1)

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert [c.worldId for c in plan.candidates] == ["idle"]
    assert plan.candidates[0].idleSeconds == 7200
    assert plan.scanned == 2


def test_occupied_world_is_never_a_candidate():
    """안에 비아토레가 있는 세계를 내리면 유일한 존재가 함께 사라진다."""
    svc = _service()
    _live_world(svc, "w1", last_report_minutes=999)
    svc.enter("w1", "dominus")

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert plan.candidates == []


def test_world_without_activity_is_skipped():
    """보고가 한 번도 없으면 런타임이 들고 있지 않다 — 내릴 것이 없다."""
    svc = _service()
    _live_world(svc, "never-ran", last_report_minutes=None)

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert plan.candidates == []
    assert plan.scanned == 1


def test_already_unloaded_world_is_not_scanned():
    svc = _service()
    _live_world(svc, "w1", last_report_minutes=999)
    svc.unload("w1", "dominus")

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert plan.scanned == 0


def test_longest_idle_comes_first_and_limit_cuts_the_tail():
    """상한은 호출자가 정한다 — 앞에서부터 자르면 가장 오래 논 것부터 내려간다."""
    svc = _service()
    _live_world(svc, "a", last_report_minutes=70)
    _live_world(svc, "b", last_report_minutes=300)
    _live_world(svc, "c", last_report_minutes=180)

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600, limit=2)

    assert [c.worldId for c in plan.candidates] == ["b", "c"]
    assert plan.scanned == 3


def test_parent_with_a_live_child_is_not_a_candidate():
    """계보의 잎부터 지운다 — 자식이 부모의 이력을 공유하므로 부모를 먼저 내려도
    메모리가 돌아오지 않는다 (liv_ay_world 설정 분석 §12)."""
    svc = _service()
    _live_world(svc, "parent", last_report_minutes=999)
    _live_world(svc, "child", last_report_minutes=999, parent="parent")

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert [c.worldId for c in plan.candidates] == ["child"]


def test_parent_becomes_a_candidate_once_the_child_is_unloaded():
    """잎이 내려가면 다음 회차에 부모가 잎이 된다 — 계보가 위에서 아래로 정리된다."""
    svc = _service()
    _live_world(svc, "parent", last_report_minutes=999)
    _live_world(svc, "child", last_report_minutes=999, parent="parent")
    svc.unload("child", "dominus")

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert [c.worldId for c in plan.candidates] == ["parent"]


def test_stale_occupancy_does_not_pin_a_world_forever():
    """퇴장 신고 없이 죽은 클라이언트의 기록이 남으면 아무도 없는 세계가 영원히
    하역되지 않는다. 유휴 문턱과 같은 잣대로 낡은 기록을 무시한다."""
    svc = _service()
    _live_world(svc, "w1", last_report_minutes=999)
    svc.enter("w1", "dominus")   # 소유자가 들어가 있다
    # 진입 시각을 유휴 문턱보다 오래된 것으로 되돌린다 (클라이언트가 죽은 상황)
    svc._db.store["world_occupancy/dominus"]["enteredAt"] = NOW - timedelta(hours=5)

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert [c.worldId for c in plan.candidates] == ["w1"]


def test_fresh_occupancy_still_blocks():
    """살아 있는 재실은 여전히 막는다 — 낡음 판정이 가드를 무력화하면 안 된다."""
    svc = _service()
    _live_world(svc, "w1", last_report_minutes=999)
    svc.enter("w1", "dominus")
    svc._db.store["world_occupancy/dominus"]["enteredAt"] = NOW - timedelta(minutes=5)

    plan = svc.unload_candidates(NOW, idle_after_seconds=3600)

    assert plan.candidates == []


def test_enter_records_the_time():
    svc = _service()
    _live_world(svc, "w1")
    svc.enter("w1", "dominus")

    assert svc._db.store["world_occupancy/dominus"]["enteredAt"] is not None
