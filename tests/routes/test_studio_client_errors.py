"""웹 오류 수집 라우트 — 브라우저 오류를 서버 로그로 올린다."""
import logging
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.dependencies import AuthenticatedUser
from app.domains.studio.deps import require_studio_read
from app.entrypoints.studio_api import app


@pytest.fixture
def client():
    app.dependency_overrides[require_studio_read] = lambda: AuthenticatedUser(uid="u1", email="u@x.com")
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_reported_error_lands_in_the_log_at_error_severity(client, caplog):
    with caplog.at_level(logging.ERROR, logger="app.domains.studio.routes.client_errors"):
        res = client.post(
            "/api/v1/studio/client-errors",
            json={"message": "boom", "code": "NODE_SAVE_FAILED", "path": "/nodes/n1", "request_id": "req-7"},
        )
    assert res.status_code == 202
    record = caplog.records[-1]
    assert record.levelname == "ERROR"
    assert record.clientError["message"] == "boom"
    assert record.clientError["code"] == "NODE_SAVE_FAILED"
    assert record.uid == "u1"
    assert record.clientRequestId == "req-7"  # ties to the server's request log


def test_oversized_payloads_are_rejected(client):
    res = client.post("/api/v1/studio/client-errors", json={"message": "x" * 501})
    assert res.status_code == 422


def test_message_is_required(client):
    assert client.post("/api/v1/studio/client-errors", json={"stack": "only a stack"}).status_code == 422
