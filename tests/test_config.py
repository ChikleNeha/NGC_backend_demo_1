import base64
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

KEY = base64.b64encode(bytes(range(32))).decode()
SECRET = "k7Qm2vXp9RtL4wNs8BhY3cJd6FgZ1aUe"  # gitleaks:allow (fake test value)


VALID = {
    "ENV": "production",
    "API_BASE_URL": "https://api.civic.test",
    "CORS_ORIGINS": "https://citizen.civic.test, https://staff.civic.test",
    "COOKIE_DOMAIN": "civic.test",
    "DATABASE_URL": "postgresql+asyncpg://app:pw@db/civic",
    "MIGRATION_DATABASE_URL": "postgresql+asyncpg://owner:pw@db/civic",
    "REDIS_BROKER_URL": "redis://redis:6379/0",
    "REDIS_CACHE_URL": "redis://redis:6379/1",
    "SESSION_SECRET": SECRET,
    "OTP_HMAC_SECRET": SECRET,
    "PHONE_PEPPER": SECRET,
    "FIELD_ENCRYPTION_KEYS": f"k1:{KEY}",
    "INTERNAL_TOKEN_SECRET": SECRET,
    "STAFF_EMAIL_DOMAINS": "civic.test",
}


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for name, value in VALID.items():
        monkeypatch.setenv(name, value)


def load() -> Settings:
    return Settings(_env_file=None)


def test_valid_settings_load_without_later_phase_values() -> None:
    settings = load()
    assert settings.cors_origins == ["https://citizen.civic.test", "https://staff.civic.test"]
    assert settings.otp_test_mode is False
    assert settings.nim_api_key is None


@pytest.mark.parametrize("name", sorted(VALID))
def test_missing_required_value_fails(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.delenv(name)
    with pytest.raises(ValidationError, match=name.lower()):
        load()


def test_blank_value_counts_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SESSION_SECRET", "")
    with pytest.raises(ValidationError, match="session_secret"):
        load()


@pytest.mark.parametrize("env", ["staging", "production"])
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("OTP_TEST_MODE", "true"),
        ("CORS_ORIGINS", "*"),
        ("SESSION_SECRET", "short"),
        ("PHONE_PEPPER", "changeme" * 5),
        ("WEBHOOK_SIGNING_SECRET", "short"),
        ("FIELD_ENCRYPTION_KEYS", "k1:" + base64.b64encode(bytes(32)).decode()),
    ],
)
def test_unsafe_value_fails_when_deployed(
    monkeypatch: pytest.MonkeyPatch, env: str, name: str, value: str
) -> None:
    monkeypatch.setenv("ENV", env)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=name):
        load()


def test_local_allows_development_shortcuts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENV", "local")
    monkeypatch.setenv("OTP_TEST_MODE", "true")
    monkeypatch.setenv("SESSION_SECRET", "short")
    assert load().otp_test_mode is True


@pytest.mark.parametrize(
    "value",
    ["no-separator", "k1:not base64!", "k1:c2hvcnQ=", f"k1:{KEY},k1:{KEY}"],
)
def test_bad_field_keys_fail_everywhere(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("ENV", "local")
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", value)
    with pytest.raises(ValidationError, match="field_encryption_keys"):
        load()


def test_secrets_never_appear_in_errors_or_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    assert SECRET not in repr(load())
    monkeypatch.setenv("SESSION_SECRET", "leaky-value")
    with pytest.raises(ValidationError) as error:
        load()
    assert "leaky-value" not in str(error.value)
    assert SECRET not in str(error.value)


def test_env_example_lists_every_setting_and_no_secrets() -> None:
    lines = (Path(__file__).parents[1] / ".env.example").read_text(encoding="utf-8").splitlines()
    example = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))

    assert set(example) == {name.upper() for name in Settings.model_fields}
    secret_names = [n for n in example if n.endswith(("_SECRET", "_KEY", "_KEYS", "_PEPPER"))]
    assert all(example[name] == "" for name in secret_names)
