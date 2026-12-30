"""HTTP errors as RFC 9457 problem details. No stack traces, SQL or provider text reach clients."""

from enum import StrEnum

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from starlette.exceptions import HTTPException

from app.observability.trace import TRACE_HEADER, new_trace_id

PROBLEM_MEDIA_TYPE = "application/problem+json"
DEFAULT_RETRY_AFTER_SECONDS = 5


class ErrorCode(StrEnum):
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    BAD_REQUEST = "BAD_REQUEST"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"


# code: (status, default detail)
ERRORS: dict[ErrorCode, tuple[int, str]] = {
    ErrorCode.UNAUTHENTICATED: (401, "Sign in to continue."),
    ErrorCode.FORBIDDEN: (403, "You are not allowed to do this."),
    ErrorCode.NOT_FOUND: (404, "Not found."),
    ErrorCode.CONFLICT: (409, "The record changed or is in the wrong state."),
    ErrorCode.BAD_REQUEST: (400, "The request could not be understood."),
    ErrorCode.VALIDATION_ERROR: (422, "Some fields are invalid."),
    ErrorCode.RATE_LIMITED: (429, "Too many requests."),
    ErrorCode.INTERNAL_ERROR: (500, "Something went wrong."),
    ErrorCode.DEPENDENCY_UNAVAILABLE: (503, "A required service is unavailable."),
}
TITLES = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    422: "Unprocessable Content",
    429: "Too Many Requests",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


class AppError(Exception):
    """Raise for expected failures. `detail` is shown to the client, so keep it free of data."""

    def __init__(
        self,
        code: ErrorCode,
        detail: str | None = None,
        retry_after: int | None = None,
        headers: dict[str, str] | None = None,
        extra: dict[str, object] | None = None,
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.detail = detail
        self.retry_after = retry_after
        self.headers = headers
        self.extra = extra


def _problem(
    request: Request,
    code: ErrorCode,
    *,
    status: int | None = None,
    detail: str | None = None,
    retry_after: int | None = None,
    errors: list[dict[str, str]] | None = None,
    headers: dict[str, str] | None = None,
    extra: dict[str, object] | None = None,
) -> JSONResponse:
    default_status, default_detail = ERRORS[code]
    status = status or default_status
    trace_id = getattr(request.state, "trace_id", None) or new_trace_id()
    body: dict[str, object] = {
        "type": "about:blank",
        "title": TITLES.get(status, "Error"),
        "status": status,
        "detail": detail or default_detail,
        "instance": request.url.path,  # never the query string
        "code": code.value,
        "trace_id": trace_id,
    }
    if errors is not None:
        body["errors"] = errors
    if extra:
        body.update(extra)

    response_headers = {**(headers or {}), TRACE_HEADER: trace_id}
    if status in (429, 503):
        response_headers["Retry-After"] = str(retry_after or DEFAULT_RETRY_AFTER_SECONDS)
    return JSONResponse(
        body, status_code=status, headers=response_headers, media_type=PROBLEM_MEDIA_TYPE
    )


def _field_name(location: tuple[int | str, ...]) -> str:
    parts = location[1:] if len(location) > 1 else location  # drop "body", "query", ...
    return ".".join(str(part) for part in parts)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError) -> JSONResponse:
        return _problem(
            request,
            exc.code,
            detail=exc.detail,
            retry_after=exc.retry_after,
            headers=exc.headers,
            extra=exc.extra,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "field": _field_name(error["loc"]),
                # Custom validator messages can echo the input, so replace them.
                "message": "Invalid value" if error["type"] == "value_error" else error["msg"],
            }
            for error in exc.errors()
        ]
        return _problem(request, ErrorCode.VALIDATION_ERROR, errors=errors)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        """Errors raised by the framework itself, such as an unknown route."""
        by_status = {status: code for code, (status, _) in ERRORS.items()}
        code = by_status.get(exc.status_code)
        status = exc.status_code
        detail = None
        if code is None and status < 500:  # for example 405: keep the status
            code, detail = ErrorCode.VALIDATION_ERROR, "The request is not valid."
        elif code is None:
            code, status = ErrorCode.INTERNAL_ERROR, 500
        headers = dict(exc.headers) if exc.headers else None
        return _problem(request, code, status=status, detail=detail, headers=headers)

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
        """Postgres down: 503 with Retry-After so the load balancer drains traffic."""
        return _problem(request, ErrorCode.DEPENDENCY_UNAVAILABLE)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        response = _problem(request, ErrorCode.INTERNAL_ERROR)
        structlog.get_logger(__name__).error(
            "unhandled_error", trace_id=response.headers[TRACE_HEADER], exc_info=exc
        )
        return response
