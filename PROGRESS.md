# Constellation Civic: progress

Current phase: 1 (Foundations)
Current module: Health checks and CI (not started)

## Done
- Repository setup and config
- Database connection and first migration (extensions, departments, categories)
- Redis, error format, logging

## File structure
    .env.example
    .gitignore
    .pre-commit-config.yaml
    .python-version
    Makefile
    PROGRESS.md
    pyproject.toml
    uv.lock
    docker-compose.yml
    alembic.ini
    app/__init__.py
    app/config.py
    app/redis_client.py
    app/api/__init__.py
    app/api/errors.py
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
    tests/test_logging.py
    tests/test_masking.py
    tests/test_migrations.py
    tests/test_models.py
    tests/test_redis.py

## Key names (functions, classes, tables)
- app.config.Settings, app.config.Environment, app.config.get_settings()
- app.db.session.create_db_engine(), app.db.session.create_session_factory()
- app.db.base.Base, app.db.models.Department, app.db.models.Category
- app.redis_client.create_redis_client()
- app.api.errors.AppError, ErrorCode, register_error_handlers()
- app.observability.logging.configure_logging()
- app.observability.masking.mask_event(), mask_text()
- app.observability.trace.TraceIdMiddleware, get_trace_id(), new_trace_id()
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

## Open problems
- The gitleaks pre-commit hook has not been run as a hook (only the gitleaks program was run).
- get_settings() must be called by the API entry point so that startup fails on bad config.
- The API entry point must call configure_logging(), add TraceIdMiddleware and call register_error_handlers().
- The engine's PgBouncer settings are not tested against PgBouncer.
- Names and addresses in free text (including exception messages) are not masked.
- Celery tasks do not carry trace_id yet.

## Next
1. Health checks and CI