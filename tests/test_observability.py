"""구조화 로깅 + 요청 관측 미들웨어."""
import json
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.observability import (
    CloudLoggingFormatter,
    configure_logging,
    install_request_observability,
    request_id_var,
    trace_var,
)


@pytest.fixture
def app_client():
    app = FastAPI()
    install_request_observability(app, "test-api")

    @app.get("/ok")
    async def ok():
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"status": "healthy"}

    @app.get("/boom")
    async def boom():
        raise HTTPException(status_code=503, detail="nope")

    @app.get("/denied")
    async def denied():
        raise HTTPException(status_code=403, detail="no")

    return TestClient(app, raise_server_exceptions=False)


def _record(**extra) -> logging.LogRecord:
    record = logging.LogRecord("svc.request", logging.INFO, "f.py", 1, "hello", None, None)
    record.__dict__.update(extra)
    return record


def test_formatter_emits_one_json_line_with_severity():
    line = CloudLoggingFormatter("studio-api").format(_record())
    payload = json.loads(line)
    assert payload["severity"] == "INFO"
    assert payload["message"] == "hello"
    assert payload["service"] == "studio-api"
    assert "\n" not in line  # Cloud Run reads one line per log entry


def test_formatter_carries_request_id_and_trace():
    id_token = request_id_var.set("req-123")
    trace_token = trace_var.set("abc123")
    try:
        payload = json.loads(CloudLoggingFormatter("studio-api", "liv-ay").format(_record()))
    finally:
        request_id_var.reset(id_token)
        trace_var.reset(trace_token)
    assert payload["requestId"] == "req-123"
    assert payload["logging.googleapis.com/trace"] == "projects/liv-ay/traces/abc123"


def test_formatter_passes_through_extra_fields():
    payload = json.loads(CloudLoggingFormatter("s").format(_record(node_id="n1", durationMs=12.5)))
    assert payload["node_id"] == "n1"
    assert payload["durationMs"] == 12.5


def test_formatter_includes_the_traceback_on_exception():
    try:
        raise ValueError("bad")
    except ValueError:
        import sys

        record = _record()
        record.exc_info = sys.exc_info()
    payload = json.loads(CloudLoggingFormatter("s").format(record))
    assert "ValueError: bad" in payload["exception"]


def test_debug_logging_stays_human_readable():
    configure_logging("test-api", debug=True)
    handler = logging.getLogger().handlers[0]
    assert not isinstance(handler.formatter, CloudLoggingFormatter)
    configure_logging("test-api", debug=False, project_id="p")  # restore structured mode
    assert isinstance(logging.getLogger().handlers[0].formatter, CloudLoggingFormatter)


def test_response_carries_a_request_id(app_client):
    res = app_client.get("/ok")
    assert res.status_code == 200
    assert len(res.headers["X-Request-Id"]) == 32  # generated


def test_client_request_id_is_kept(app_client):
    res = app_client.get("/ok", headers={"X-Request-Id": "from-client"})
    assert res.headers["X-Request-Id"] == "from-client"


def test_request_is_logged_once_with_duration(app_client, caplog):
    with caplog.at_level(logging.INFO, logger="test-api.request"):
        app_client.get("/ok", headers={"X-Request-Id": "req-9"})
    records = [r for r in caplog.records if r.name == "test-api.request"]
    assert len(records) == 1
    assert records[0].httpRequest["status"] == 200
    assert records[0].httpRequest["requestMethod"] == "GET"
    assert records[0].durationMs >= 0


def test_server_failures_are_logged_at_a_severity_error_reporting_picks_up(app_client, caplog):
    with caplog.at_level(logging.INFO, logger="test-api.request"):
        app_client.get("/boom")
    record = next(r for r in caplog.records if r.name == "test-api.request")
    assert record.levelname == "ERROR"  # 5xx is ours: it should page, and Error Reporting groups it
    assert record.httpRequest["status"] == 503


def test_client_errors_are_logged_below_error(app_client, caplog):
    with caplog.at_level(logging.INFO, logger="test-api.request"):
        app_client.get("/denied")
    record = next(r for r in caplog.records if r.name == "test-api.request")
    assert record.levelname == "WARNING"  # 4xx is the caller's problem, not an incident
    assert record.httpRequest["status"] == 403


def test_health_checks_do_not_fill_the_log(app_client, caplog):
    with caplog.at_level(logging.INFO, logger="test-api.request"):
        app_client.get("/health")
    assert [r for r in caplog.records if r.name == "test-api.request"] == []


# ── 턴 구간 계측 (PhaseTimer) ────────────────────────────────


def test_phase_timer_emits_numbers_as_queryable_fields():
    """수치가 필드로 나가야 Logs Explorer에서 집계·알림을 붙일 수 있다.
    메시지 문자열에만 있으면 필터링만 가능하다."""
    from app.domains.game.services.game_service import PhaseTimer

    timer = PhaseTimer()
    timer.mark("prepare")
    timer.mark("ai")
    fields = timer.fields()

    assert set(fields) == {"totalMs", "phaseMs"}
    assert list(fields["phaseMs"]) == ["prepare", "ai"]  # mark 순서 유지
    assert all(isinstance(v, int) for v in fields["phaseMs"].values())
    assert isinstance(fields["totalMs"], int)


def test_phase_timer_message_and_fields_agree():
    """render()는 fields()와 같은 dict에서 만들어 메시지와 필드의 수치가
    어긋나지 않는다."""
    from app.domains.game.services.game_service import PhaseTimer

    timer = PhaseTimer()
    timer.mark("rag")
    fields = timer.fields()
    rendered = PhaseTimer.render(fields)

    assert rendered.startswith(f"total={fields['totalMs']}ms ")
    assert f"rag={fields['phaseMs']['rag']}" in rendered


def test_phase_timer_fields_survive_the_formatter():
    """extra=로 넘긴 계측 필드가 LogRecord 예약어와 충돌하지 않고 JSON에 실린다."""
    from app.domains.game.services.game_service import PhaseTimer

    timer = PhaseTimer()
    timer.mark("ai")
    record = logging.LogRecord("game", logging.INFO, "p", 1, "next_scene timing", None, None)
    for key, value in {"sessionId": "s1", "turnMode": "single", **timer.fields()}.items():
        setattr(record, key, value)

    payload = json.loads(CloudLoggingFormatter("app-api").format(record))
    assert payload["sessionId"] == "s1"
    assert payload["turnMode"] == "single"
    assert "ai" in payload["phaseMs"]


def test_every_turn_path_is_instrumented():
    """턴을 처리하는 경로는 모두 계측돼 있어야 한다.

    실제로 겪은 실패: 멀티 턴 경로가 셋(async/sync/solo)인데 async 하나에만
    PhaseTimer가 있었다. game_mode 기본값이 sync라 정작 기본 경로는 로그가
    한 건도 안 나왔고, 그걸 배포 후에야 알았다. 새 턴 경로를 추가하면서
    계측을 빠뜨리면 여기서 걸린다."""
    import ast

    turn_paths = {
        "app/domains/game/services/game_service.py": ["next_scene"],
        "app/domains/game/services/party_service.py": [
            "_process_async_turn",
            "_process_solo_turn",
            "_maybe_trigger_sync",
        ],
    }
    for path, names in turn_paths.items():
        tree = ast.parse(Path(path).read_text())
        found = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
        }
        for name in names:
            assert name in found, f"{path}: {name} 이 없다 — 이름이 바뀌었으면 목록을 갱신할 것"
            starts_timer = any(
                isinstance(call.func, ast.Name) and call.func.id == "PhaseTimer"
                for call in ast.walk(found[name])
                if isinstance(call, ast.Call)
            )
            assert starts_timer, f"{path}:{name} 에 PhaseTimer가 없다 — 이 경로는 성능 로그를 남기지 않는다"
