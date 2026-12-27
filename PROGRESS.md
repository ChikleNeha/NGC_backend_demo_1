# Constellation Civic: progress

Current phase: 3 (Complaint core)
Current module: not started

## Done
- Phase 1: config, database, Redis, errors, logging, health checks, CI
- Phase 2: sign in, sessions, permissions, invitations, first admin command,
  last admin guard

## File structure (added in Phase 2)
    app/api/auth.py
    app/api/admin_invitations.py
    app/api/deps.py
    app/auth/__init__.py
    app/auth/admin_guard.py
    app/auth/crypto.py
    app/auth/delivery.py
    app/auth/invitations.py
    app/auth/otp.py
    app/auth/permissions.py
    app/auth/rate_limit.py
    app/auth/sessions.py
    app/cli.py
    app/db/models/identity.py
    migrations/versions/0002_identity.py
    migrations/versions/0003_session_transport.py
    migrations/versions/0004_invitations.py
    tests/conftest.py
    tests/test_admin_guard.py
    tests/test_invitations.py
    tests/test_invitations_api.py
    tests/test_auth_{api,crypto,delivery,otp,permissions,rate_limit,sessions}.py

## Key names
- app.auth.crypto.FieldCipher, keyed_hash(), email_hash(), new_ulid()
- app.auth.otp.OtpService; app.auth.sessions.SessionService, Principal
- app.auth.rate_limit.RateLimiter, Rule
- app.auth.permissions.Permission, check(), department_scope()
- app.auth.admin_guard.lock_admin_changes(), count_active_admins(), add_staff(), audit()
- app.auth.invitations.InvitationService
- app.api.deps.CurrentPrincipal, require()
- Tables: citizens, staff_users, staff_departments, staff_invitations,
  otp_challenges, sessions
- Endpoints under /v1/auth: citizen and staff otp/request and otp/verify,
  staff/accept_invitation, step_up, logout, me, sessions (GET, DELETE)
- Endpoints: POST and GET /v1/admin/staff/invitations
- Command: uv run python -m app.cli create-first-admin --email <address>

## Decisions made while building
- Token in the body only with X-Session-Transport: bearer, no Origin and no session
  cookie; such a session sets no cookie. Otherwise cookies.
- A session stores its transport. Rotation keeps it, and the other transport gets 401.
- Step up: staff only, one path (empty body sends, challenge_id and code confirm),
  CSRF for cookie sessions, OTP rate limits, step_up purpose bound to the staff member,
  token rotated on success.
- DELETE /v1/auth/sessions revokes all other sessions.
- Codes and invites are sent after the response, without a queue. The test code is 000000.
- Staff email is encrypted and looked up by HMAC. The first field key encrypts.
- Device id comes in X-Device-Id; remember is in the citizen verify body.
- SMS adapter is noop and rejected in production. Sender is no-reply@ first staff domain.
- Session cache lasts 30 s; revocation writes a marker over it.
- A sole active admin may invite a second admin (step up and audit, no approval);
  only one admin invitation may be pending. With two or more, admin invites are rejected.
- One department per invitation: required for officers, optional for admins.
- Every path that changes the admin count or admin invitations takes
  pg_advisory_xact_lock before any row lock and counts afterwards (CLI and the
  Phase 7 staff update included). The last admin trigger takes it too.
- PATCH and GET /v1/admin/staff move to Phase 7.
- Audit events go through one function (logs now; Phase 3 writes complaint_events).
- Invite tokens are single use, hashed, valid 24 hours, never logged. Re-inviting
  replaces the pending invite in one locked, audited transaction.
- Invite emails are sent from process memory. If queued later, encrypt the body and
  erase it after sending or on expiry.
- accept_invitation creates no session. Limit: 10 per 10 minutes per IP, 429 with
  Retry-After, fails closed without Redis.
- X-Forwarded-For is honoured only from FORWARDED_ALLOW_IPS (the trusted proxy).

## Open problems
- No admin approval endpoint in spec 12.2, so dual control for new admins is not built.
- Spec 5.4: the email to all admins on a role change is not built.
- Optional STAFF_APP_URL to email a link (token in the URL fragment).
- Earlier Phase 1 items: gitleaks hook, PgBouncer test, name and address masking,
  Celery trace_id, deployment (O3), staff domains (O5).
- No SMS provider (O4), so production cannot start.
- Idempotency-Key and the internal service token are not built.
- Security headers and the 64 KB body limit (5.11) are not built.
- Non-auth routes need the fail-open in-process limiter; current_principal fails closed.
- Row level security is not set up (no complaint tables yet).
- Behind a proxy, set FORWARDED_ALLOW_IPS or per IP limits see one address.

## Next
1. Settle the related items in spec 20.2 (C1 to C7, C11, C14).
2. Phase 3, complaint core: ingest, intake, submit, state machine, audit,
   promises, outbox.