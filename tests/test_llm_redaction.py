"""Secrets never appear in LLM errors, logs or default pytest tracebacks."""

import io
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from pydantic import SecretStr

from app.config import Settings
from app.llm.providers.nim import NimProvider
from app.llm.types import (
    ChatMessage,
    ContentBlocked,
    InvalidRequest,
    LLMError,
    ProviderRequest,
    QuotaExhausted,
    RateLimited,
    Timeout,
    Unavailable,
)
from app.observability.logging import configure_logging
from app.observability.masking import mask_event, mask_text
from app.observability.redaction import REDACTED, redact_headers, redact_secrets

ROOT = Path(__file__).resolve().parents[1]
NIM_SECRET = "nvapi-" + "A" * 24
OPENROUTER_SECRET = "sk-or-v1-" + "B" * 24


@pytest.mark.parametrize(
    "raw",
    [
        f"Authorization: Bearer {NIM_SECRET}",
        f"authorization: bearer {NIM_SECRET}",
        f"{{'Authorization': 'Bearer {OPENROUTER_SECRET}'}}",
        f'{{"Authorization": "Bearer {NIM_SECRET}"}}',
        f"X-Api-Key: {NIM_SECRET}",
        f"api_key={NIM_SECRET}",
        f"token={OPENROUTER_SECRET}",
        f"failed with {NIM_SECRET} in body",
        f"failed with {OPENROUTER_SECRET} in body",
    ],
)
def test_secret_text_is_redacted(raw: str) -> None:
    for value in (redact_secrets(raw), mask_text(raw)):
        assert NIM_SECRET not in value
        assert OPENROUTER_SECRET not in value
        assert REDACTED in value


@pytest.mark.parametrize(
    "error_type",
    [RateLimited, Timeout, ContentBlocked, InvalidRequest, Unavailable, QuotaExhausted],
)
def test_llm_errors_redact_secrets_in_messages(error_type: type[LLMError]) -> None:
    error = error_type(f"provider said Authorization: Bearer {NIM_SECRET} and {OPENROUTER_SECRET}")
    message = str(error)
    assert NIM_SECRET not in message
    assert OPENROUTER_SECRET not in message
    assert REDACTED in message


def test_redact_headers_masks_auth_and_api_key_headers() -> None:
    headers = {
        "Authorization": f"Bearer {NIM_SECRET}",
        "X-Api-Key": NIM_SECRET,
        "Content-Type": "application/json",
    }
    redacted = redact_headers(headers)
    assert redacted["Authorization"] == REDACTED
    assert redacted["X-Api-Key"] == REDACTED
    assert redacted["Content-Type"] == "application/json"
    assert NIM_SECRET not in "\n".join(redacted.values())


async def test_provider_http_error_body_never_echoes_secrets() -> None:
    leaked = f"Authorization: Bearer {NIM_SECRET} api_key={OPENROUTER_SECRET}"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": leaked})

    provider = NimProvider(
        api_key=NIM_SECRET,
        model="configured-model",
        base_url="http://nim.test/v1",
        transport=httpx.MockTransport(handler),
    )
    request = ProviderRequest(
        model="configured-model",
        system=None,
        messages=(ChatMessage(role="user", content="hello"),),
        response_schema=None,
        tools=None,
        temperature=0.0,
        max_output_tokens=10,
        timeout_ms=1000,
        cache_prefix_id=None,
        metadata={},
    )
    with pytest.raises(Unavailable) as info:
        await provider.generate(request)
    message = str(info.value)
    assert NIM_SECRET not in message
    assert OPENROUTER_SECRET not in message
    assert "detail" not in message


def test_mask_event_redacts_authorization_headers() -> None:
    event: dict[str, Any] = {
        "event": "provider_call",
        "headers": {"Authorization": f"Bearer {NIM_SECRET}", "X-Api-Key": NIM_SECRET},
        "detail": f"Authorization: Bearer {OPENROUTER_SECRET}",
    }
    masked = mask_event(None, "info", event)
    rendered = json.dumps(masked)
    assert NIM_SECRET not in rendered
    assert OPENROUTER_SECRET not in rendered
    assert masked["headers"]["Authorization"] == REDACTED


def test_logs_and_tracebacks_redact_provider_keys() -> None:
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    stream = io.StringIO()
    configure_logging(stream=stream)
    try:
        try:
            raise ValueError(f"provider failed: Authorization: Bearer {NIM_SECRET}")
        except ValueError:
            logging.getLogger("uvicorn.error").exception("provider_failed")
        structlog.get_logger("app.test").info(
            "provider_headers",
            headers={"Authorization": f"Bearer {OPENROUTER_SECRET}"},
        )
    finally:
        root.handlers = handlers
        root.setLevel(level)
        structlog.reset_defaults()
    output = stream.getvalue()
    assert NIM_SECRET not in output
    assert OPENROUTER_SECRET not in output
    assert REDACTED in output


def test_default_pytest_tracebacks_do_not_print_secret_locals(tmp_path: Path) -> None:
    test_file = tmp_path / "test_secret_traceback.py"
    test_file.write_text(
        "def _fail(headers):\n"
        "    raise RuntimeError('boom')\n\n"
        "def test_traceback_redaction():\n"
        "    key = 'nvapi-' + 'Z' * 24\n"
        "    headers = {'Authorization': 'Bearer ' + key}\n"
        "    _fail(headers)\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(  # noqa: S603 - fixed interpreter and path, no shell
        [
            sys.executable,
            "-m",
            "pytest",
            str(test_file),
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(ROOT / "pyproject.toml"),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "nvapi-" + "Z" * 24 not in output
    assert "Bearer" not in output


def test_settings_repr_hides_provider_keys() -> None:
    settings = Settings.model_construct(
        nim_api_key=SecretStr(NIM_SECRET),
        openrouter_api_key=SecretStr(OPENROUTER_SECRET),
    )
    rendered = repr(settings)
    assert NIM_SECRET not in rendered
    assert OPENROUTER_SECRET not in rendered
