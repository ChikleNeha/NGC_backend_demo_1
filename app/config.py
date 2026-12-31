"""Typed settings (spec 18.2). Startup fails on a missing or unsafe value."""

import base64
import binascii
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Self

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MIN_SECRET_LENGTH = 32
FIELD_KEY_BYTES = 32
PLACEHOLDER_MARKERS = ("changeme", "change-me", "change_me", "placeholder", "example")


class Environment(StrEnum):
    LOCAL = "local"
    STAGING = "staging"
    PRODUCTION = "production"


CsvList = Annotated[list[str], NoDecode]


def parse_field_keys(raw: str) -> dict[str, bytes]:
    """Parse 'key_id:base64,key_id:base64', keeping order. Errors never contain key material."""
    keys: dict[str, bytes] = {}
    for entry in raw.split(","):
        key_id, separator, encoded = entry.strip().partition(":")
        if not (key_id and separator):
            raise ValueError("each entry must look like key_id:base64")
        if key_id in keys:
            raise ValueError("key ids must be unique")
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("a key is not valid base64") from None
        if len(key) != FIELD_KEY_BYTES:
            raise ValueError(f"each key must decode to {FIELD_KEY_BYTES} bytes")
        keys[key_id] = key
    return keys


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,  # a blank value counts as missing
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,  # keeps secrets out of startup errors
    )

    # Core
    env: Environment
    api_base_url: str
    cors_origins: CsvList
    cookie_domain: str

    # Data
    database_url: SecretStr
    migration_database_url: SecretStr
    redis_broker_url: SecretStr
    redis_cache_url: SecretStr

    # Security
    session_secret: SecretStr
    otp_hmac_secret: SecretStr
    phone_pepper: SecretStr
    field_encryption_keys: SecretStr
    internal_token_secret: SecretStr
    otp_test_mode: bool = False
    otp_allowed_prefixes: CsvList = ["+91"]
    otp_daily_budget: int = 1000

    # LLM (optional until the provider layer)
    llm_provider_order: CsvList | None = None
    embed_provider_order: CsvList | None = None
    nim_api_key: SecretStr | None = None
    nim_base_url: str | None = None
    openrouter_api_key: SecretStr | None = None
    ollama_base_url: str | None = None
    ollama_model: str | None = None
    ollama_embed_model: str | None = None
    model_fast: str | None = None
    model_standard: str | None = None
    model_deep: str | None = None
    model_embed: str | None = None
    embed_dim: int | None = None
    openrouter_model_fast: str | None = None
    openrouter_model_standard: str | None = None
    openrouter_model_deep: str | None = None
    daily_spend_cap: float | None = None

    # LLM routing/fallback, breaker, budgets, degraded mode, exporters (Phase 4 M2).
    llm_route_timeouts: str | None = None  # e.g. "intent=6000,guard_classifier=6000"
    llm_attempt_shares: str = "0.5,0.5"
    llm_timeout_floor_ms: int = 250
    llm_breaker_failures: int = 5
    llm_breaker_window_s: int = 30
    llm_breaker_open_s: int = 20
    llm_breaker_successes: int = 2
    llm_daily_tokens_citizen: int = 60_000
    llm_daily_tokens_staff: int = 400_000
    llm_global_daily_token_cap: int = 5_000_000
    llm_economy_percent: int = 80
    llm_essential_percent: int = 100
    llm_economy_output_factor: float = 0.5
    llm_budget_alert_percentages: str = "50,80,100"
    llm_degraded_ttl_s: int = 300
    openrouter_zdr: bool = True
    langfuse_timeout_ms: int = 10_000

    # Evidence verification (Ext 4) - deterministic checks only, no model
    evidence_max_bytes: int = 5 * 1024 * 1024  # 5 MiB max raw image size
    reuse_hamming_threshold: int = 80  # percent similarity for hash reuse
    crop_similarity_threshold: float = 0.25  # ORB inlier ratio for a reused crop
    crop_min_inliers: int = 20
    scene_min_inliers: int = 8  # below this, before/after share no fixed features
    aligned_pixel_diff_max: float = 10.0  # mean abs diff (0-255) for crop confirmation
    gps_max_meters: float = 50.0  # max distance between GPS points to count as same scene
    brightness_min: float = 0.2  # normalized min (0-1)
    brightness_max: float = 0.9  # normalized max (0-1)
    contrast_min: float = 0.2
    contrast_max: float = 0.9
    blur_laplacian_variance_threshold: float = 100.0

    # Closure verifier and Fix Watcher (Phase 7 Slice C, spec 14.5)
    closure_evidence_required_categories: CsvList = []
    confirmation_reminder_days: CsvList = ["3", "7"]
    fix_watcher_window_days: int = 30

    # Silent citizens (Ext5 / A7)
    draft_ttl_days: int = 30
    reminder_days: CsvList = ["3", "7"]

    # Recurring hotspots (Ext6 / A9)
    hotspot_incident_window_days: int = 14
    hotspot_recurrence_window_days: int = 180
    hotspot_similarity_min: float = 0.35
    hotspot_related_categories: CsvList = []

    # Knowledge document storage (local content-addressed fallback when S3 is absent)
    knowledge_storage_dir: str = "var/knowledge"
    # Daily promise ledger head hash export (disabled/noop when unset)
    promise_ledger_export_path: str | None = None

    # Storage
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None

    # Integrations
    sms_adapter: str | None = None
    smtp_url: SecretStr | None = None
    smtp_from_email: str | None = None
    n8n_base_url: str | None = None
    webhook_signing_secret: SecretStr | None = None

    # Observability
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_project_id: str | None = None
    otel_exporter_otlp_endpoint: str | None = None

    # Flags
    area_status_enabled: bool = False
    semantic_cache_enabled: bool = False
    # Assistant crisis lane (spec 9.2 escalate_to_human, §10 crisis row)
    crisis_helpline_en: str | None = None
    crisis_helpline_mr: str | None = None
    crisis_helpline_hi: str | None = None
    duty_contact_email: str | None = None

    @field_validator(
        "cors_origins",
        "llm_provider_order",
        "embed_provider_order",
        "otp_allowed_prefixes",
        "closure_evidence_required_categories",
        "confirmation_reminder_days",
        "reminder_days",
        "hotspot_related_categories",
        mode="before",
    )
    @classmethod
    def split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("cors_origins", "otp_allowed_prefixes")
    @classmethod
    def not_empty(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("needs at least one value")
        return value

    @field_validator("field_encryption_keys")
    @classmethod
    def valid_field_keys(cls, value: SecretStr) -> SecretStr:
        parse_field_keys(value.get_secret_value())
        return value

    @model_validator(mode="after")
    def reject_unsafe_deployment(self) -> Self:
        if self.env is Environment.LOCAL:
            return self

        problems: list[str] = []
        if self.otp_test_mode:
            problems.append("OTP_TEST_MODE must be false")
        if any("*" in origin for origin in self.cors_origins):
            problems.append("CORS_ORIGINS must not contain a wildcard")

        secrets = {
            "SESSION_SECRET": self.session_secret,
            "OTP_HMAC_SECRET": self.otp_hmac_secret,
            "PHONE_PEPPER": self.phone_pepper,
            "INTERNAL_TOKEN_SECRET": self.internal_token_secret,
            "WEBHOOK_SIGNING_SECRET": self.webhook_signing_secret,
        }
        for name, secret in secrets.items():
            if secret is None:
                continue
            text = secret.get_secret_value()
            if len(text) < MIN_SECRET_LENGTH or any(m in text.lower() for m in PLACEHOLDER_MARKERS):
                problems.append(f"{name} is too short or a placeholder")

        # A key made of one repeated byte is a placeholder.
        if any(
            len(set(k)) == 1
            for k in parse_field_keys(self.field_encryption_keys.get_secret_value()).values()
        ):
            problems.append("FIELD_ENCRYPTION_KEYS contains a placeholder key")

        if problems:
            raise ValueError(f"unsafe settings for {self.env}: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
