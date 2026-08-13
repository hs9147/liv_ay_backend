"""세계 레지스트리 — 등록·소유·접근 판정 (liv_ay_world D-3 ③).

판정은 하나다: **세계 안에 있을 수 있는 자**. 진입 허용과 이벤트 보고 권한이 같은
술어를 쓴다 — 세계 안에 있는 자만 그 세계의 사건을 보고할 수 있다.
"""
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
                yield _FakeSnapshot(key.rsplit("/", 1)[-1])


class _FakeSnapshot:
    def __init__(self, doc_id):
        self.id = doc_id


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
