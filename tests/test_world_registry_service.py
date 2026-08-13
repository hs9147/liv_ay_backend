"""세계 레지스트리 — 등록·소유·접근 판정 (liv_ay_world D-3 ③).

판정은 하나다: **세계 안에 있을 수 있는 자**. 진입 허용과 이벤트 보고 권한이 같은
술어를 쓴다 — 세계 안에 있는 자만 그 세계의 사건을 보고할 수 있다.
"""
import pytest

from app.domains.world.services.registry_service import (
    WorldForbidden,
    WorldNotFound,
    WorldRegistryService,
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


class _FakeCollection:
    def __init__(self, store, prefix):
        self._store, self._prefix = store, prefix

    def document(self, key):
        return _FakeDoc(self._store, f"{self._prefix}/{key}")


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
