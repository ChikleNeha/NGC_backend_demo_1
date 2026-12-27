import io
import json
import logging
from collections.abc import Iterator

import pytest
import structlog
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.observability.logging import configure_logging
from app.observability.trace import TRACE_HEADER, TraceIdMiddleware, get_trace_id


@pytest.fixture
def output() -> Iterator[io.StringIO]:
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    stream = io.StringIO()
    configure_logging(stream=stream)
    yield stream
    root.handlers = handlers
    root.setLevel(level)
    structlog.reset_defaults()


def _lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_structlog_output_is_masked_json(output: io.StringIO) -> None:
    structlog.get_logger("app.test").info("signin", phone="9876543210")
    (line,) = _lines(output)
    assert line["event"] == "signin"
    assert line["phone"] == "******3210"
    assert line["level"] == "info"
    assert "timestamp" in line


def test_standard_library_exceptions_are_masked(output: io.StringIO) -> None:
    try:
        raise ValueError("no user asha@example.com")
    except ValueError:
        logging.getLogger("uvicorn.error").exception("failed for %s", "9876543210")
    (line,) = _lines(output)
    assert line["event"] == "failed for ******3210"
    assert "a***@example.com" in str(line["exception"])
    assert "asha@" not in output.getvalue()


def test_request_trace_id_is_logged_and_returned(output: io.StringIO) -> None:
    async def endpoint(request: Request) -> PlainTextResponse:
        structlog.get_logger("app.test").info("handled")
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/", endpoint)])
    app.add_middleware(TraceIdMiddleware)
    response = TestClient(app).get("/", headers={TRACE_HEADER: "client-value"})

    trace_id = response.headers[TRACE_HEADER]
    assert len(trace_id) == 32
    (line,) = [item for item in _lines(output) if item["event"] == "handled"]
    assert line["trace_id"] == trace_id
    assert get_trace_id() is None
