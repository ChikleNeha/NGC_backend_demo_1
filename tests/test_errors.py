import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.observability.trace import TRACE_HEADER, TraceIdMiddleware


class Body(BaseModel):
    taluka: str


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(TraceIdMiddleware)
    register_error_handlers(app)

    @app.get("/fail/{code}")
    async def fail(code: ErrorCode) -> None:
        raise AppError(code)

    @app.get("/crash")
    async def crash() -> None:
        raise RuntimeError("SELECT secret FROM citizens")

    @app.post("/submit")
    async def submit(body: Body) -> None:
        return None

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("UNAUTHENTICATED", 401),
        ("FORBIDDEN", 403),
        ("NOT_FOUND", 404),
        ("CONFLICT", 409),
        ("VALIDATION_ERROR", 422),
        ("RATE_LIMITED", 429),
        ("INTERNAL_ERROR", 500),
        ("DEPENDENCY_UNAVAILABLE", 503),
    ],
)
def test_problem_format(client: TestClient, code: str, status: int) -> None:
    response = client.get(f"/fail/{code}?token=abc")
    body = response.json()

    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert body["code"] == code
    assert body["status"] == status
    assert body["instance"] == f"/fail/{code}"
    assert body["trace_id"] == response.headers[TRACE_HEADER]
    assert "errors" not in body
    assert ("Retry-After" in response.headers) == (status in (429, 503))


def test_validation_errors_list_fields(client: TestClient) -> None:
    body = client.post("/submit", json={}).json()
    assert body["title"] == "Unprocessable Content"
    assert body["errors"] == [{"field": "taluka", "message": "Field required"}]


def test_crash_hides_internal_text(client: TestClient) -> None:
    response = client.get("/crash")
    assert response.status_code == 500
    assert "SELECT" not in response.text
    assert response.json()["trace_id"] == response.headers[TRACE_HEADER]


def test_framework_errors_use_the_same_format(client: TestClient) -> None:
    assert client.get("/missing").json()["code"] == "NOT_FOUND"
    response = client.delete("/submit")
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"
    assert response.json()["code"] == "VALIDATION_ERROR"
