"""구조화 로깅 + 요청 관측 (Cloud Logging / Cloud Trace 상관).

Cloud Run은 stdout 한 줄을 로그 한 건으로 읽는다. 평문으로 내보내면 모든 줄이
severity=DEFAULT로 들어가 Error Reporting이 오류를 묶지 못하고, 요청 로그(지연·상태
코드)와 애플리케이션 로그가 서로 이어지지 않는다. JSON으로 내보내면서 요청마다
request id와 trace를 붙이면 그 둘이 해결된다 — 별도 에이전트나 SDK 없이.
"""
import json
import logging
import time
import uuid
from contextvars import ContextVar

from fastapi import FastAPI, Request

request_id_var: ContextVar[str] = ContextVar("request_id", default="")
trace_var: ContextVar[str] = ContextVar("trace", default="")

# LogRecord가 항상 갖는 필드. 이 외의 것은 호출부가 extra=로 넘긴 값이므로 그대로 싣는다.
_RESERVED = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
        "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
        "pathname", "process", "processName", "relativeCreated", "stack_info",
        "taskName", "thread", "threadName",
    }
)


class CloudLoggingFormatter(logging.Formatter):
    """로그 한 건 = JSON 한 줄. Cloud Logging이 severity/trace를 그대로 인식한다."""

    def __init__(self, service: str, project_id: str = ""):
        super().__init__()
        self.service = service
        self.project_id = project_id

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "service": self.service,
        }
        request_id = request_id_var.get()
        if request_id:
            payload["requestId"] = request_id
        trace = trace_var.get()
        if trace and self.project_id:
            payload["logging.googleapis.com/trace"] = f"projects/{self.project_id}/traces/{trace}"
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(service: str, *, debug: bool = False, project_id: str = "") -> None:
    """루트 로거를 이 서비스용으로 설정. debug일 때는 사람이 읽는 평문을 쓴다."""
    handler = logging.StreamHandler()
    if debug:
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    else:
        handler.setFormatter(CloudLoggingFormatter(service, project_id))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.DEBUG if debug else logging.INFO)


def _severity_for(status: int) -> int:
    if status >= 500:
        return logging.ERROR
    if status >= 400:
        return logging.WARNING
    return logging.INFO


def install_request_observability(app: FastAPI, service: str, *, skip_paths: frozenset[str] = frozenset({"/health"})) -> None:
    """요청마다 id·지연을 남기고 응답에 X-Request-Id를 붙인다.

    클라이언트가 보낸 X-Request-Id는 그대로 이어받는다 — 앱에서 보고한 오류와
    서버 로그를 같은 id로 맞추기 위해서다.
    """
    logger = logging.getLogger(f"{service}.request")

    @app.middleware("http")
    async def observe_request(request: Request, call_next):
        trace_header = request.headers.get("X-Cloud-Trace-Context", "")
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        id_token = request_id_var.set(request_id)
        trace_token = trace_var.set(trace_header.split("/")[0] if trace_header else "")
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-Id"] = request_id
            return response
        finally:
            if request.url.path not in skip_paths:
                logger.log(
                    _severity_for(status),
                    f"{request.method} {request.url.path} {status}",
                    extra={
                        "httpRequest": {
                            "requestMethod": request.method,
                            "requestUrl": str(request.url),
                            "status": status,
                            "userAgent": request.headers.get("User-Agent", ""),
                        },
                        "durationMs": round((time.perf_counter() - started) * 1000, 1),
                    },
                )
            request_id_var.reset(id_token)
            trace_var.reset(trace_token)
