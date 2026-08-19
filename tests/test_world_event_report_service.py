"""이벤트 보고 수신 — 멱등·커서 전진·간극 감지.

계약: liv_ay_world `schemas/story-adapter/event-report.schema.json`.
"""
from unittest.mock import MagicMock

from app.domains.world.services.event_report_service import WorldEventReportService
from app.models.world import WorldEventReport, WorldReportedEvent


class _FakeDoc:
    def __init__(self, store, key):
        self._store, self._key = store, key
        self.written = None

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

    def collection(self, name):
        return _FakeCollection(self._store, f"{self._key}/{name}")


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


def _report(world="H-830512", frm=0, to=10, events=None, summary=None):
    return WorldEventReport(
        worldId=world, fromSeq=frm, toSeq=to,
        events=events or [WorldReportedEvent(seq=to, tick=1, type="REGION_ENTERED")],
        summary=summary or {},
    )


def test_first_report_advances_cursor():
    db = _FakeDb()
    result = WorldEventReportService(db).ingest(_report(frm=0, to=10), uid="u1")

    assert result.accepted
    assert result.storedToSeq == 10
    assert not result.gapDetected
    assert not result.duplicate
    assert db.store["world_event_reports/H-830512"]["lastToSeq"] == 10


def test_resend_is_idempotent_and_does_not_rewind_cursor():
    db = _FakeDb()
    service = WorldEventReportService(db)
    service.ingest(_report(frm=0, to=10), uid="u1")
    service.ingest(_report(frm=10, to=20), uid="u1")

    again = service.ingest(_report(frm=0, to=10), uid="u1")

    assert again.duplicate
    assert again.storedToSeq == 20, "늦게 도착한 재전송이 커서를 되돌리면 안 된다"
    # toSeq가 문서 ID이므로 중복 문서가 생기지 않는다
    reports = [k for k in db.store if k.startswith("world_event_reports/H-830512/reports/")]
    assert sorted(reports) == [
        "world_event_reports/H-830512/reports/10",
        "world_event_reports/H-830512/reports/20",
    ]


def test_gap_is_detected_not_silently_accepted():
    db = _FakeDb()
    service = WorldEventReportService(db)
    service.ingest(_report(frm=0, to=10), uid="u1")

    # 11~30 구간이 통째로 빠진 보고 (링버퍼가 한 바퀴 돌았거나 전송이 유실됐다)
    gapped = service.ingest(_report(frm=30, to=40), uid="u1")

    assert gapped.gapDetected, "서버 커서보다 앞서 시작하는 보고는 간극이다"
    assert gapped.accepted, "간극이라고 버리지는 않는다 — 있는 것은 받는다"
    assert gapped.storedToSeq == 40


def test_summary_is_stored_as_counts():
    db = _FakeDb()
    WorldEventReportService(db).ingest(
        _report(frm=0, to=5, summary={"ENTITY_MOVED": 137}), uid="u1")

    stored = db.store["world_event_reports/H-830512/reports/5"]
    assert stored["summary"] == {"ENTITY_MOVED": 137}
    assert all(e["type"] != "ENTITY_MOVED" for e in stored["events"])


def test_ingest_stamps_activity_for_the_unload_policy():
    """`lastReportAt`은 하역 정책의 유일한 활동 신호다 — 커서 쓰기에 얹혀 간다."""
    db = _FakeDb()
    WorldEventReportService(db).ingest(_report(frm=0, to=5), uid="u1")

    cursor = db.store["world_event_reports/H-830512"]
    assert cursor["lastToSeq"] == 5
    assert cursor["lastReportAt"] is not None


def test_duplicate_does_not_refresh_activity():
    """이미 반영된 구간의 재전송은 활동이 아니다 — 커서도 시각도 그대로 둔다."""
    db = _FakeDb()
    service = WorldEventReportService(db)
    service.ingest(_report(frm=0, to=5), uid="u1")
    stamped = db.store["world_event_reports/H-830512"]["lastReportAt"]

    service.ingest(_report(frm=0, to=5), uid="u1")

    assert db.store["world_event_reports/H-830512"]["lastReportAt"] == stamped
