# Constellation Civic: progress

Current phase: 2 (Identity)
Current module: Invitations and first admin (not started)

## Done
- Phase 1: config, database, Redis, errors, logging, health checks, CI
- Sign in, sessions and permissions

## File structure (added in Phase 2)
    app/api/auth.py
    app/api/deps.py
    app/auth/__init__.py
    app/auth/crypto.py
    app/auth/delivery.py
    app/auth/otp.py
    app/auth/permissions.py
    app/auth/rate_limit.py
    app/auth/sessions.py
    app/db/models/identity.py
    migrations/versions/0002_identity.py
    migrations/versions/0003_session_transport.py
    tests/conftest.py
    tests/test_auth_{api,crypto,delivery,otp,permissions,rate_limit,sessions}.py

## Key names
- app.auth.crypto.FieldCipher, keyed_hash(), new_ulid()
- app.auth.otp.OtpService; app.auth.sessions.SessionService, Principal
- app.auth.rate_limit.RateLimiter, Rule
- app.auth.permissions.Permission, check(), department_scope()
- app.api.deps.CurrentPrincipal, require()
- Tables: citizens, staff_users, staff_departments, otp_challenges, sessions
- Endpoints under /v1/auth: citizen and staff otp/request and otp/verify, step_up,
  logout, me, sessions (GET, DELETE)

## Decisions made while building
- Token in the body only with X-Session-Transport: bearer, no Origin and no session
  cookie; such a session sets no cookie. Otherwise cookies.
- A session stores its transport. Rotation keeps it, and the other transport gets 401.
- Step up: staff only, one path (empty body sends, challenge_id and code confirm),
  CSRF for cookie sessions, OTP rate limits, step_up purpose bound to the staff member,
  token rotated on success.
- DELETE /v1/auth/sessions revokes all other sessions.
- Codes are sent after the response, without a queue. The test code is 000000.
- Staff email is encrypted and looked up by HMAC. The first field key encrypts.
- Device id comes in X-Device-Id; remember is in the citizen verify body.
- SMS adapter is noop and rejected in production. Sender is no-reply@ first staff domain.
- Session cache lasts 30 s; revocation writes a marker over it.

## Open problems
- Earlier Phase 1 items: gitleaks hook, PgBouncer test, name and address masking,
  Celery trace_id, deployment (O3), staff domains (O5).
- No SMS provider (O4), so production cannot start.
- Idempotency-Key and the internal service token are not built.
- Security headers and the 64 KB body limit (5.11) are not built.
- Non-auth routes need the fail-open in-process limiter; current_principal fails closed.
- Row level security is not set up (no complaint tables yet).
- Behind a proxy, forwarded-allow-ips must be set for per IP limits.

## Next
1. Invitations, first admin command, last admin guard (rest of Phase 2)