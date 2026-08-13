"""이벤트 보고 라우트가 접근 판정을 실제로 건다 (D-3 ③).

슬라이스 1에서는 인증만 확인해 **누구든 아무 worldId로 보고할 수 있었다.** 레지스트리가
생겼으므로 그 구멍을 닫았고, 여기서 그것을 고정한다.
"""
from fastapi.testclient import TestClient

from app.core.dependencies import AuthenticatedUser
from app.domains.world.deps import require_world_actor
from app.domains.world.routes.events import get_event_report_service
from app.domains.world.routes.worlds import get_registry_service
from app.domains.world.services.event_report_service import WorldEventReportService
from app.domains.world.services.registry_service import WorldRegistryService
from app.entrypoints.world_api import app
from app.models.world import WorldVisibility

from tests.test_world_registry_service import _FakeDb as _RegistryDb
from tests.test_world_event_report_service import _FakeDb as _ReportDb

_REPORT = {
    "worldId": "H-830512", "fromSeq": 0, "toSeq": 10,
    "events": [{"seq": 10, "tick": 1, "type": "REGION_ENTERED"}],
    "summary": {},
}


def _client(uid: str, visibility: str = WorldVisibility.PRIVATE):
    registry_db = _RegistryDb()
    WorldRegistryService(registry_db).register("H-830512", "dominus", visibility, None)
    report_db = _ReportDb()

    app.dependency_overrides[require_world_actor] = lambda: AuthenticatedUser(uid, None)
    app.dependency_overrides[get_registry_service] = lambda: WorldRegistryService(registry_db)
    app.dependency_overrides[get_event_report_service] = lambda: WorldEventReportService(report_db)
    return TestClient(app), report_db


def _clear():
    app.dependency_overrides.clear()


def test_owner_may_report():
    client, report_db = _client("dominus")
    try:
        r = client.post("/api/v1/world/event-reports", json=_REPORT)
        assert r.status_code == 200, r.text
        assert r.json()["storedToSeq"] == 10
    finally:
        _clear()


def test_outsider_is_rejected_on_private_world():
    client, report_db = _client("viatore")
    try:
        r = client.post("/api/v1/world/event-reports", json=_REPORT)
        assert r.status_code == 403, r.text
        assert not report_db.store, "거절된 보고는 적재되지 않아야 한다"
    finally:
        _clear()


def test_viatore_may_report_on_public_world():
    client, _ = _client("viatore", visibility=WorldVisibility.PUBLIC)
    try:
        assert client.post("/api/v1/world/event-reports", json=_REPORT).status_code == 200
    finally:
        _clear()


def test_unknown_world_is_404():
    client, _ = _client("dominus")
    try:
        r = client.post("/api/v1/world/event-reports",
                        json={**_REPORT, "worldId": "no-such-world"})
        assert r.status_code == 404, r.text
    finally:
        _clear()


def test_invalid_range_is_400_before_any_lookup():
    client, report_db = _client("dominus")
    try:
        r = client.post("/api/v1/world/event-reports",
                        json={**_REPORT, "fromSeq": 20, "toSeq": 10})
        assert r.status_code == 400, r.text
        assert not report_db.store
    finally:
        _clear()
