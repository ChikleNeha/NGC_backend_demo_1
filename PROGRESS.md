# Constellation Civic: progress

Current phase: 1 (Foundations)
Current module: database connection and first migration (not started)

## Done
- Repository setup and config

## File structure
    .env.example
    .gitignore
    .pre-commit-config.yaml
    .python-version
    Makefile
    PROGRESS.md
    pyproject.toml
    uv.lock              (created by `uv sync`)
    app/__init__.py
    app/config.py
    tests/test_config.py

## Key names (functions, classes, tables)
- app.config.Settings, app.config.Environment, app.config.get_settings()

## Decisions made while building
- Settings live in app/config.py (the 18.1 layout names no place for them).
- Only Core, Data and Security variables are required. Each later module makes its own required.
- Staging and production reject OTP test mode, wildcard CORS, and placeholder or short secrets.
- FIELD_ENCRYPTION_KEYS is comma separated key_id:base64, 32 bytes per key.
- OTP_TEST_MODE and both feature flags default to false.
- Docker compose grows across modules 2 to 4: Postgres, then Redis, then Dockerfile and API.

## Open problems
- The gitleaks pre-commit hook has not been run as a hook (only the gitleaks program was run).
- get_settings() must be called by the API entry point so that startup fails on bad config.

## Next
1. Database connection and first migration
2. Redis, error format, logging
3. Health checks and CI