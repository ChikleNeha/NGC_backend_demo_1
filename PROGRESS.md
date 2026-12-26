# Constellation Civic: progress

Current phase: 2 (Identity)
Current module: Sign in, sessions and permissions (not started)

## Done
- Repository setup and config
- Database connection and first migration (extensions, departments, categories)
- Redis, error format, logging
- Health checks and CI (Phase 1 exit criteria met)

## File structure
    .env.example
    .gitignore
    .dockerignore
    .pre-commit-config.yaml
    .python-version
    .github/workflows/ci.yml
    Dockerfile
    Makefile
    PROGRESS.md
    pyproject.toml
    uv.lock
    docker-compose.yml
    alembic.ini
    app/__init__.py
    app/main.py
    app/config.py
    app/redis_client.py
    app/api/__init__.py
    app/api/errors.py
    app/api/health.py
    app/db/__init__.py
    app/db/base.py
    app/db/session.py
    app/db/models/__init__.py
    app/db/models/reference.py
    app/observability/__init__.py
    app/observability/logging.py
    app/observability/masking.py
    app/observability/trace.py
    migrations/env.py
    migrations/script.py.mako
    migrations/versions/0001_reference_tables.py
    tests/test_config.py
    tests/test_db.py
    tests/test_errors.py
    tests/test_health.py
    tests/test_logging.py
    tests/test_masking.py
    tests/test_migrations.py
    tests/test_models.py
    tests/test_redis.py

## Key names (functions, classes, tables)
- app.main.create_app()
- app.config.Settings, app.config.Environment, app.config.get_settings()
- app.db.session.create_db_engine(), app.db.session.create_session_factory()
- app.db.base.Base, app.db.models.Department, app.db.models.Category
- app.redis_client.create_redis_client()
- app.api.errors.AppError, ErrorCode, register_error_handlers()
- app.api.health.router, load_revisions(), migrations_applied()
- app.observability.logging.configure_logging()
- app.observability.masking.mask_event(), mask_text()
- app.observability.trace.TraceIdMiddleware, get_trace_id(), new_trace_id()
- Endpoints: GET /healthz, /readyz, /startupz
- Compose services: postgres, redis, migrate, api
- Tables: departments, categories

## Decisions made while building
- Settings live in app/config.py (the 18.1 layout names no place for them).
- Only Core, Data and Security variables are required. Each later module makes its own required.
- Staging and production reject OTP test mode, wildcard CORS, and placeholder or short secrets.
- FIELD_ENCRYPTION_KEYS is comma separated key_id:base64, 32 bytes per key.
- OTP_TEST_MODE and both feature flags default to false.
- Docker compose grows across modules 2 to 4: Postgres, then Redis, then Dockerfile and API.
- Other tables are added by the phase that uses them.
- 0/1 flags stay INTEGER, as in schema.sql.
- departments.service_scope and contact_email_demo are nullable text.
- Redis has 2 s timeouts, no client retries and no persistence.
- HTTP errors are RFC 9457 problem+json. HTTP codes are separate from tool codes.
- Other framework 4xx errors keep their status with VALIDATION_ERROR. Default Retry-After is 5 s.
- trace_id is 32 hex characters, server generated, returned as X-Trace-Id.
- Logs are masked by one processor; a field that fails masking is dropped.
- /readyz returns 200 "degraded" if only Redis is down, and does not check LLM providers.
- A database ahead of the image's migrations counts as ready, so rollback works.
- orjson (spec 3) replaced by stdlib json: unpatched critical vulnerabilities, no fixed release.

## Open problems
- The gitleaks pre-commit hook has not been run as a hook (CI runs gitleaks).
- The engine's PgBouncer settings are not tested against PgBouncer.
- Names and addresses in free text (including exception messages) are not masked.
- Celery tasks do not carry trace_id yet.
- Deploy to staging and production is not set up (O3).
- STAFF_EMAIL_DOMAINS is a local stand-in (O5).

## Next
1. Phase 2: Identity