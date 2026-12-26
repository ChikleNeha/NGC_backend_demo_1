"""One trace_id per request (spec 16.1), bound to every log line and returned as X-Trace-Id."""

import secrets

import structlog
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

TRACE_HEADER = "X-Trace-Id"


def new_trace_id() -> str:
    """32 hex characters, the OpenTelemetry trace id format."""
    return secrets.token_hex(16)


def get_trace_id() -> str | None:
    value = structlog.contextvars.get_contextvars().get("trace_id")
    return value if isinstance(value, str) else None


class TraceIdMiddleware:
    """Plain ASGI, so streamed responses are not buffered. Client trace ids are ignored."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        trace_id = new_trace_id()
        # Also on the scope: the 500 handler runs after the log context is reset.
        scope.setdefault("state", {})["trace_id"] = trace_id

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[TRACE_HEADER] = trace_id
            await send(message)

        with structlog.contextvars.bound_contextvars(trace_id=trace_id):
            await self.app(scope, receive, send_with_header)
