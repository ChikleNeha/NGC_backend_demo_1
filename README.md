# Constellation Civic

Constellation Civic is a production grade grievance redressal backend for municipal complaints. It gives citizens a multilingual intake and tracking experience, gives officers and administrators a scoped operations console API, and runs background agents for classification, duplicate clustering, evidence checks, escalation, reminders, hotspot detection, and evaluation.

## System Architecture

The platform is a stateless FastAPI service backed by PostgreSQL with pgvector, two Redis roles (broker and cache), Celery workers, and scheduled beat jobs. External providers for language models, embeddings, email, SMS, object storage, and tracing are configured through environment variables and can be replaced with local or fake adapters.

![System architecture](images/system_architecture.png)

## Agent Orchestration

Language model calls pass through a single gateway that enforces provider order, timeouts, circuit breakers, budget modes, quota limits, data classification rules, masking, and trace export. Deterministic domain services own every state change, so agents propose actions while validated domain logic and human review remain authoritative.

![Agent orchestration](images/agent_orchestration.png)

## Core Capabilities

* Public and citizen intake with encrypted draft fields, resume support, idempotent submission, and a 30 day business clock draft lifetime.
* Multilingual assistant with intent routing, tool planning, confirmations, retrieval over knowledge documents, crisis handling, and prompt injection guards.
* Complaint lifecycle with routing, promises, SLA tracking, status transitions, citizen confirmation, disputes, and reopening.
* Duplicate clusters, autonomy controls, risk scoring, closure verification, and recurring hotspot proposals with possible root causes.
* Evidence upload and deterministic verification using hashing, perceptual checks, and pixel analysis without paid vision models.
* Work order and task management with dependencies, transfers, loop blocking, and resolution guards.
* Escalation ladder with officer assignments, deadlines, human intervention flags, and admin alerts.
* Notifications and reminders over an outbox with localized citizen messages and staff alerts.
* Knowledge document upload, listing, deletion, reindexing, and job tracking for administrators.
* Admin APIs for reference data, policy versions, staff lifecycle, audit verification, usage, equity, evaluations, traces, cache purge, demo clock, and operational reporting.
* Hash chained audit events, RFC 9457 problem responses, request tracing, rate limiting, step up verification, and idempotency on writes.

## Technology Stack

* Python 3.12 with FastAPI, Pydantic, SQLAlchemy async, and Alembic.
* PostgreSQL 16 with pgvector for relational data, vector search, and trigram similarity.
* Redis for caching, sessions, rate limits, circuit state, and Celery broker.
* Celery for asynchronous and scheduled work.
* uv for dependency management and command execution.
* Docker Compose for local PostgreSQL, Redis, mail capture, API, workers, and scheduler.
* Ruff, mypy strict mode, pytest, and testcontainers for quality checks.

## Quick Start

Prerequisites: Docker Desktop, uv, and a shell with Make (Git Bash or WSL on Windows also works).

1. Install dependencies.

```bash
make install
```

2. Create the local environment file and fill in the required secrets.

```bash
cp .env.example .env
```

3. Start the local stack. This builds the API image, runs migrations, and starts PostgreSQL, Redis, the API, workers, and the scheduler.

```bash
make up
```

4. Seed synthetic reference data and demo staff.

```bash
make seed
make seed_eval
```

5. Open the interactive API documentation at `http://localhost:8000/docs`, the OpenAPI schema at `http://localhost:8000/openapi.json`, and health probes at `/healthz`, `/readyz`, and `/startupz`.

Useful commands:

```bash
make logs
make migrate
make hotspots
make down
```

## Configuration

Copy `.env.example` to `.env` and set values for your environment. The file documents every supported setting with safe local defaults. Main groups:

* Environment and database: `ENV`, `DATABASE_URL`, `MIGRATION_DATABASE_URL`, `REDIS_BROKER_URL`, `REDIS_CACHE_URL`.
* Security: `SESSION_SECRET`, `OTP_HMAC_SECRET`, `PHONE_PEPPER`, `INTERNAL_TOKEN_SECRET`, `FIELD_ENCRYPTION_KEYS`.
* Staff and OTP: `STAFF_EMAIL_DOMAINS`, `OTP_TEST_MODE`, `OTP_ALLOWED_PREFIXES`, `OTP_DAILY_BUDGET`.
* Language models: provider order, NIM and OpenRouter keys, tier model IDs, embedding provider, budgets, and ZDR routing.
* Knowledge and search: `KNOWLEDGE_STORAGE_DIR`, S3 fallback settings, and embedding cache controls.
* Extensions: evidence thresholds, promise export path, confirmation and reply reminder days, draft lifetime, escalation and hotspot windows, and related category pairs.
* Integrations and observability: SMTP, SMS adapter, n8n webhook settings, Langfuse, and OpenTelemetry.

Never commit `.env`. Production must provide unique secrets, disable OTP test mode, and use managed PostgreSQL and Redis with backups.

## API Overview

All business routes live under `/v1`. Health probes live at the root. Authentication uses bearer tokens or secure cookies with CSRF protection. Errors use the standard problem details shape with a stable `code`, `trace_id`, and optional field errors.

* Public: reference data, knowledge search, intake session start, intake resume, intake edit, and health probes.
* Citizen: assistant conversation and confirmations, complaint tracking, confirmation and dispute, evidence upload, messages, submission, and complaint list.
* Staff: scoped complaint queues, review decisions, status transitions, replies, sealed reveal requests, clusters, hotspot proposals, tasks, transfers, work orders, and closure review.
* Admin: staff lifecycle, invitations, reference CRUD, policy versions, autonomy, escalation assignments, knowledge documents and reindex jobs, eval runs, audit log and chain verification, usage, equity, traces, cache purge, demo clock, and operational reports.

Full contracts are in `doc/API_REFERENCE.md` and `doc/CITIZEN_API_REFERENCE.md`. A walkthrough for every extension is in `doc/DEMO_WALKTHROUGH.md`.

## Security and Privacy

* Complaint text and contact fields are encrypted at rest with key identifiers, while list and staff views use masked text.
* Sensitive complaints cannot be auto closed; review, reveal grants, and audit events control access.
* Sealed content requires a fresh step up and produces time limited reveal grants.
* Role based access control and department scope apply to every staff route.
* Audit events form a hash chain. Logs, traces, evaluation metrics, and audit details avoid raw complaint text, prompts, secrets, and personal data.
* Provider routing respects data classification. Synthetic data may use free or local models; live and sensitive data follow configured restrictions.
* Write endpoints use idempotency keys, and asynchronous tasks are idempotent through database constraints and trigger claims.
* Rate limits protect OTP, intake, assistant, and authentication routes.

## Background Workers and Schedules

Celery workers process outbox delivery, notifications, document indexing, backups of long running jobs, and low priority work. Beat schedules include outbox sweeps, promise checks, escalations, SLA risk, recurrence risk, autonomy evaluation, retention purge, audit verification, reply reminders, index reconciliation, evaluation runs, and nightly hotspot detection. Beat leadership uses a Redis lock so only one scheduler is active.

```bash
make hotspots
```

## Data and Migrations

Alembic migrations are reversible and live in `migrations/versions`. The schema covers authentication, complaints, audit events, promises, work orders, tasks, evidence, policy snapshots, knowledge chunks, evaluations, escalation, reminders, and hotspots. Run `make migrate` after pulling new changes.

## Testing and Quality

```bash
make lint
make typecheck
make test
```

The default test command runs the full suite with live provider tests deselected. Integration tests use testcontainers and need Docker. Live provider and live embedding checks are opt in and use synthetic text only:

```bash
make live
```

Live tests skip cleanly when keys are absent. No paid model is called by default, and OpenRouter live tests accept free models only.

## Evaluation and Load Testing

Seed the 100 case multilingual evaluation set (English, Hindi, Marathi, Hinglish) with:

```bash
make seed_eval
```

Then create and run an evaluation through the admin evaluation endpoints. Metrics report accuracy, per language accuracy, sensitive false negative rate, and latency without storing raw case text in metrics.

Load scenarios for k6 live under `load/k6`, covering tracking, submission, cluster map, OTP abuse, mixed traffic, spike, and soak profiles. See `load/README.md` for commands and reporting guidance.

## Deployment

Build the container from `Dockerfile`. Run migrations as a release step before starting API and worker processes. Scale API replicas behind a load balancer and scale workers per queue. Terminate TLS at the edge, forward trusted proxy headers, and keep Redis broker persistence enabled. The CI workflow runs lint, type checks, tests, dependency audit, static analysis, secret scanning, image build, and image scanning.

Required production checks:

* Use strong unique secrets and rotate provider keys.
* Disable demo endpoints or block them through environment restrictions.
* Use managed PostgreSQL with point in time recovery and managed Redis.
* Configure an approved SMS adapter and SMTP sender.
* Export logs, metrics, and traces to your observability stack.
* Run `make live` only on a controlled machine with synthetic data.

## Project Structure

* `app/api`: FastAPI routers for public, citizen, staff, and admin endpoints.
* `app/domain`: deterministic business logic for intake, routing, promises, evidence, escalation, hotspots, reminders, search, evaluation, and notifications.
* `app/db`: SQLAlchemy models and session helpers.
* `app/auth`: sessions, permissions, OTP, invitations, encryption, and rate limits.
* `app/llm`: provider adapters, gateway, budgets, circuit breakers, and tracing.
* `app/workers`: Celery tasks, schedules, and beat leadership.
* `migrations`: Alembic schema history.
* `tests`: unit, integration, API, security, and opt in live tests.
* `doc`: API references, demo walkthrough, datasets, and policy samples.
* `load`: k6 load scenarios.
* `scripts`: evidence demo generator and helper scripts.

## Known Operational Notes

* The default SMS adapter is a noop recorder for local and demo use. Connect a real adapter before production.
* The department webhook topic is emitted to the outbox; a downstream n8n consumer is deployment specific.
* Demo login and clock controls are restricted to non production environments.
* Live embedding tests require a configured local Ollama embedding model or another supported embedding backend.
* The seeded multilingual evaluation set is synthetic and should be reviewed by a Marathi speaker before it is used as a formal release gate.
