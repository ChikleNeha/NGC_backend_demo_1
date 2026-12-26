# Constellation Civic: progress

Current phase: 1 (Foundations)
Current module: Redis, error format, logging (not started)

## Done
- Repository setup and config
- Database connection and first migration (extensions, departments, categories)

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
    app/db/__init__.py
    app/db/base.py
    app/db/session.py
    app/db/models/__init__.py
    app/db/models/reference.py
    migrations/env.py
    migrations/script.py.mako
    migrations/versions/0001_reference_tables.py
    tests/test_config.py
    tests/test_db.py
    tests/test_migrations.py
    tests/test_models.py

## Key names (functions, classes, tables)
- app.config.Settings, app.config.Environment, app.config.get_settings()
- app.db.session.create_db_engine(), app.db.session.create_session_factory()
- app.db.base.Base, app.db.models.Department, app.db.models.Category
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

## Open problems
- The gitleaks pre-commit hook has not been run as a hook (only the gitleaks program was run).
- get_settings() must be called by the API entry point so that startup fails on bad config.
- The engine's PgBouncer settings are not tested against PgBouncer.

## Next
1. Redis, error format, logging
2. Health checks and CI