# Constellation Civic: progress

Current phase: 4 (Intelligence) - in progress
Current module: Phase 4 M1 (LLM gateway, adapters, llm_usage) - complete; next M2
Rule: one module per chat. At its end, update this file for the next one.

## Done
- Phase 1: config, database, Redis, errors, logging, health checks, CI
- Phase 2: sign in, sessions, permissions, invitations, first admin command, last admin guard
- Phase 3 M1: state machine, models, migration 0005, sensitivity, audit chain, promises, routing
- Phase 3 M2: review queue and decision, triage officers (migration 0006, admin API, CLI)
- Phase 3 M3: intake start/edit/submit APIs, public reference APIs, anonymous token binding,
  idempotency, 5 per hour submit limit, 24 hour draft expiry. Verified: 37 targeted tests pass;
  ruff check and mypy pass.
- Phase 3 M4: citizen list/read/confirm/messages APIs, staff transition API, `audit()` writes
  the system `complaint_events` chain. 18 new tests (13 citizen API, 5 staff transition) cover
  non-owner 404 on read/confirm/messages, unknown public_id 404, cross-citizen idempotency-key
  replay refused, a disputed sensitive complaint ending escalated (never closed), and both
  dispute paths (resolved_pending_confirmation and closed within 14 days) reopening and
  escalating. Verified: full suite 846 passed, 57 skipped (those need DATABASE_URL);
  ruff and mypy pass.
- Phase 3 M5: CSV ingest domain and admin API. Organiser departments/categories/history
  load with the guide's column mappings, per-row errors and idempotent upserts; history
  text is encrypted or masked and flagged synthetic_demo; ingest jobs and audit events are
  recorded. Follow-up: `Idempotency-Key` required on upload, same key + same upload replays
  the 202 body, different upload conflicts with 409, missing key is 422; tests now cover
  imported public IDs on staff routes, no history text in logs/responses, ingest then
  localities reference, and zero outbox/notification writes. Uploading the same three
  organiser CSVs twice added 0 rows. The history CSV has 0 rows with Devanagari in
  `complaint_text` (also 0 in resolution text and feedback). Verified: 23 ingest/demo tests
  and full suite 869 passed, 57 skipped (those need DATABASE_URL); ruff check/format and
  mypy pass.
- Phase 3 M6 (Workers): Celery app and beat schedule, outbox sweeper with leases and
  dead rows, outbox topic handlers and localized templates, promise watchtower, retention
  purge, Redis beat lock, `worker`/`worker-low`/`beat` compose services, migration 0008
  (`outbox.lease_until`, `outbox.lease_owner`). Verified: 35 worker unit tests + 35
  DB-backed worker task tests pass; full suite 939 passed, 57 skipped; ruff check/format
  and mypy pass.
- Phase 3 M7: seed and demo layer built alongside M6 (see below).
- Phase 3 end-to-end HTTP check (local stack, synthetic data, no LLM): citizen signed in
  with OTP, filed complaint GRV-933885 (category C001, Potholes, Public Works), officer
  `DEMO-OFFICER-F965FC870883A1DC` moved it `assigned` -> `in_progress` ->
  `resolved_pending_confirmation`, citizen confirmed `fixed: true` -> `closed`. Rows:
  citizen notification `complaint_submitted` (sms, en, discreet, sent) and admin alert
  `admin_alert.outbox_dead` for `webhook.department` (email, en, sent). Outbox:
  `notification.complaint_submitted` sent; `webhook.department` dead with admin alert.
  Worker and beat ran for real; temporary OTP test mode and demo-domain login were
  restored to `.env` defaults afterward.

## Module M6: Workers (spec 14.4, 14.6, 15.2, 20.3) - done
- `app/workers/`: `celery_app` (JSON only, acks late, reject on worker lost, prefetch 1,
  soft/hard limits 120/180s, visibility timeout 3600s, queues `critical`, `default`,
  `indexing`, `notifications`, `low`), `celery_config` loaded lazily, `outbox` sweeper,
  `tasks` (`workers.sweep_outbox` every 10s, `workers.check_promises` every 300s,
  `workers.purge_retention` nightly 02:00 on `low`, `workers.deliver_outbox` per row),
  `beat_lock` (single beat via Redis `SET NX PX`, background compare-and-extend renewal,
  compare-and-delete release, stops scheduling if the lock is lost).
- Outbox sweep claims due `queued`/`failed` rows with `FOR UPDATE SKIP LOCKED` and a
  60s lease, publishes to the queue for the topic, and the delivery task marks the row
  `sent`. Publish or handler failures clear the lease, increment attempts, and back off
  exponentially with jitter (10s base, 1h cap); the 5th failure marks the row `dead` and
  alerts admins in the same transaction. Unknown or unhandled topics (currently
  `webhook.department`) go `dead` at once, keep the row, alert admins without writing a
  new outbox row, and are never marked `sent`.
- Notifications: fixed templates in `en`/`mr`/`hi` for citizens, discreet messages carry
  only the complaint number and a sign-in prompt; staff/admin messages are English IDs
  only. Deterministic ids (`stable_ulid`) make reruns no-ops. `NoopSender` records
  `sent` with `noop:<notification_id>`.
- Watchtower: every overdue `pending` promise becomes `broken` regardless of case status;
  on open cases it escalates via the guard table from `assigned`/`in_progress`/`reopened`,
  otherwise appends a system `escalated` audit event and queues `admin_alert.promise_broken`
  (no guard-table changes added); always queues `notification.promise_broken`. Closed and
  rejected cases settle silently. Reruns repeat nothing.
- Retention: idempotency keys older than 24h; open intake drafts older than 7 days from
  `created_at`.
- Not built in M6: `GET /v1/admin/promises` (no admin promise listing endpoint exists).
  `webhook.department` rows will go dead and alert admins until an n8n consumer exists.

## Module M7: Seed and demo (spec 14.7, 18.5) - done
Scope:
- `uv run python -m app.cli seed [--datasets DIR]` validates and loads the organiser CSVs
  through the CSV ingest, then adds a demo layer marked synthetic_demo: history dates
  rebased so the newest record is now, one active demo duty officer per distinct
  `default_assignee` value (19 on the organiser categories; migration 0007 adds
  `staff_users.synthetic_demo`), 3 scripted incident bursts (4+4+3 complaints), 3
  open in-progress cases due within 6/12/18 hours, and 2 synthetic multilingual examples
  (`hi` and `mr`). `reset` clears demo/operational data and reseeds; both commands refuse
  in production with 403 FORBIDDEN. Re-running seed is idempotent.
- Local verification: 20 departments, 30 categories, 800 history rows, 19 demo officers,
  816 synthetic complaints (11 burst, 3 near-deadline, 2 multilingual), 0 live complaints.
- Not built from 18.5 submission artifacts: Mock API README and example requests, live
  Langfuse trace link, 2-5 minute demo video. Demo scenarios still need a scripted walkthrough.

## Phase 4

### Module M1: LLM gateway, adapters, llm_usage - done
- `app/llm/`: `gateway` (`complete(route=...)`, `embed(route="embed")`), `types` (normalized
  request/response, capability flags, normalized errors), `routes` + `llm_routes.yaml`
  (all 13 spec routes registered with tier/limits/temperature/timeout; no model ids),
  `prompts` loader (`prompts/<name>/vN.md`), providers `fake`, `nim`, `openrouter`, `ollama`
  (httpx; OpenAI-compatible chat for NIM/OpenRouter, native chat+embed for Ollama).
- Model ids resolve only from env settings (`MODEL_*`, `OPENROUTER_MODEL_*`, `OLLAMA_MODEL`);
  unknown route or missing model is a normalized error. Local with no provider order uses
  FakeProvider; non-local with no order is unavailable. Embeddings use `MODEL_EMBED`; OpenRouter
  has no embeddings and there is no cross-model fallback.
- Structured output is validated in code against the Pydantic schema (JSON fence accepted);
  invalid input is rejected before any provider call. Every provider call (success or error)
  writes one `llm_usage` row (migration 0009): route, model, tokens, latency, cost 0, cache miss,
  outcome, prompt_version, trace_id, complaint_id.
- FakeProvider is deterministic; `configure_fake`/`reset_fake` script tests. `httpx` and
  `pyyaml` moved to runtime dependencies.
- Live tests: `pytest.mark.live_llm` marker, shared `live_llm_settings` fixture skipping without
  keys; one real completion per tier (fast/standard/deep) for NIM and for OpenRouter free models
  (`test_nim_live_complete_per_tier`, `test_openrouter_free_live_complete_per_tier`), plus NIM
  embed. Catalog listing is no longer treated as proof. OpenRouter live tests fail if the
  configured model id does not end in `:free`, so paid models are never called. Live tests are
  opt-in: pytest's default addopts exclude `live_llm`, so plain `uv run pytest` never calls a
  provider; run them with `uv run pytest -m live_llm`. CI also runs `-m "not live_llm"`.
- Fast-tier calls disable provider reasoning (`reasoning: {"enabled": false}`) for NIM and
  OpenRouter so responses are content-first and within route timeouts. NIM reports a degraded
  model on HTTP 400 ("function cannot be invoked") and is normalized to `Unavailable`.
- Secret redaction: `app/observability/redaction.py` redacts Authorization/API-key headers,
  bearer tokens and provider key shapes; `LLMError` messages pass through it, log masking calls
  it, and pytest defaults to `--tb=short` so tracebacks do not print local request headers.
  Covered by `tests/test_llm_redaction.py` (errors, logs, tracebacks, Settings repr).
- Model picks: NIM `MODEL_DEEP` equals `MODEL_STANDARD` (the previously configured ultra model
  returned 404 for the account) and a real deep completion passed. OpenRouter
  `OPENROUTER_MODEL_DEEP` is a callable free model
  (`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`); the earlier ultra `:free` id was 404.
- NIM embeddings: keep `MODEL_EMBED` unchanged and retry later. NIM currently reports the model
  degraded or times out, so live embedding is unverified and its live test skips on
  `Unavailable`/`Timeout`; tests use FakeProvider and Phase 4 duplicate detection uses the
  lexical + queue fallback until the provider recovers. Do not switch the embedding model
  without asking the owner.
- Verified: 122 passed, 2 skipped targeted (live deselected); `uv run pytest -m live_llm`:
  6 passed, 1 skipped (NIM embedding timed out/degraded); ruff check/format and mypy pass. DB
  tests could not run locally: Docker daemon unavailable (204 setup errors from existing
  testcontainers fixtures).

## Key files (Phase 3)
- app/domain/: state_machine, sensitivity, audit (append_event), promises (create_promises,
  settle_promise), routing (route, assign, change_status, pick_officer), masking (mask_text),
  intake, submit, ingest, demo, notifications, watchtower, retention
- app/workers/: celery_app, celery_config, tasks, outbox, beat_lock
- app/db/models/: complaint.py, outbox.py, reference.py, identity.py
- app/api/: intake.py, reference.py, idempotency.py, staff_complaints.py (get_db),
  complaints.py (citizen list/read/confirm/messages), admin_staff.py (set_triage),
  admin_ingest.py (CSV ingest)
- Command: uv run python -m app.cli set-triage --email <email> [--off]
- Commands: uv run python -m app.cli seed [--datasets DIR] and `reset [--datasets DIR]`

## Decisions
- system may move submitted to triaged or flagged_for_review, triaged to assigned or
  flagged_for_review, and reopened to escalated. Admins act as officers.
- Intake draft expires 24 hours after start (spec 8.1); M6 purges abandoned rows after
  7 days (spec 20.3).
- Draft PATCH /v1/intake/sessions/{id}; anonymous intake token is returned as `intake_token`
  once on anonymous start, sent in the `X-Intake-Token` header, and bound at sign in.
  `/v1/track` is dropped.
- Idempotency is required on start and submit: keyed on (subject, endpoint, key) plus a
  request hash; status and body are stored encrypted for 24 hours. A failed request rolls
  back and frees the key; a replay returns the stored result. No commit between claim() and
  finish().
- Submit requires `consent_confirmed: true` when `filed_for_other` is true; otherwise 422.
- Reference categories return only category_id, category, subcategory. Localities are
  distinct taluka/locality pairs from imported history only (`data_origin != 'live'`),
  never live citizen input; an empty list is allowed and does not block filing.
- Every free text copy of the description is encrypted with key_id and never logged.
- category_id is optional, must exist in the Category Master, and is only a suggestion.
  Department, SLA and flags come from the master.
- Sensitivity only ratchets up: server keeps SEEN_KEY in draft_json; client can't change it.
  Officers clear only carried flags, with a reason.
- Submit calls route() once, with screen(). No category means review.
- Assignment promise at submit (filed_at + 1 day); first_update and resolution at routing,
  from filed_at. Never duplicated. Chained per complaint.
- Audit events hold no typed reasons, only a keyed hash. Masked reason is on the review item.
  API descriptions say: no names or addresses in reasons.
- No officer: stays flagged_for_review and visible in the queue.
- Cross-department move: reason, audit, notify new department.
- M4: confirm fixed closes from resolved_pending_confirmation; fixed false reopens then
  escalates (system) from resolved_pending_confirmation or a closed complaint within 14 days.
  Feedback comment is masked. Messages require a note (attachments deferred), mask the note
  into the audit reason, and move awaiting_info back to in_progress. Staff transition uses
  the guard table, hashes any reason into the event, settles first_update/resolution promises
  when reached, and routes target assigned through `assign()`. `audit()` writes the
  complaint_id NULL system chain. Helpers live in app/api/complaints.py; no new tables.
- Unclassified items: active triage officers only, with step up. Masked text for unsealed only.
  Sealed: ID, date, language, flags and status.
- M5: `POST /v1/admin/ingest/{kind}` is admin + step up, one multipart `file` part (parsed
  with the stdlib email parser; no new dependency), `.csv` name and part type allowlist,
  10 MB cap, 202 `{"job_id", "status": "uploaded"}`. File/header problems are 422 and
  create no job; row problems are counted in `errors_json` as `{row, error}` (line number,
  no row text) while valid rows load. Rows upsert by id in per-row savepoints, so unchanged
  re-uploads are no-ops. Booleans accept true/false/1/0/yes/no; extra columns are ignored;
  departments keep their existing `active` flag; sensitive categories cannot allow auto
  resolution. History maps organiser statuses to submitted/in_progress/
  resolved_pending_confirmation/closed, keeps grievance_id as complaint_id and public_id,
  stores data_origin synthetic_demo, encrypts complaint text, masks resolution text and
  citizen feedback, and fills historical_details. Rows colliding with live complaints are
  rejected; closing an existing sensitive open complaint through import is rejected (new
  sensitive+closed history rows insert directly). One `IngestJob` and one system-chain
  `csv_ingested` audit event per upload. Uploads require `Idempotency-Key`; the claim
  fingerprint is kind + cleaned filename + SHA-256 of the CSV bytes (no CSV stored), a
  replay returns the original 202 body, a mismatch is 409, and responses stay `no-store`.
- M6: outbox rows are at-least-once with a 60s lease (`lease_until`, `lease_owner`) so a
  live claim is never published twice; deliveries deduplicate on deterministic ids.
  Topics handled: `notification.complaint_submitted`, `notification.promise_broken`,
  `department.reassigned`, `admin_alert.*` (including `outbox_dead`). `admin_alert.*`
  writes a system-chain audit event and emails every active admin; `webhook.department`
  has no consumer and goes dead + alerts. Admin alert helpers never write a new outbox
  row, so dead rows cannot loop. `Outbox.payload` holds ids only and logs carry no message
  bodies or recipients.
- M6: the watchtower processes only `pending` promises with `due_at <= now` and uses
  deterministic outbox ids (`stable_ulid`), so a second run is a no-op; closed/rejected
  cases still get overdue promises marked `broken` (a closed case never makes a missed
  promise kept). Escalation is allowed only where the guard table has a system move to
  `escalated`; other open statuses get an `escalated` audit event with
  `status_changed: false` plus an admin alert. No new guard-table moves were added.
- M6: Celery config is loaded lazily from `app.workers.celery_config`; tasks build and
  dispose their own engine inside one `asyncio.run` and autoretries are 5 with jittered
  exponential backoff (max 600s). Beat is single-instance via Redis TTL lock with renewal.
- M7: demo officers are `StaffUser.synthetic_demo = true` with names equal to
  `default_assignee` and department links; demo complaints use `data_origin =
  'synthetic_demo'`, encrypted original text and masked copies, including the two
  synthetic Devanagari examples (`hi`, `mr`). No external model calls are made with any
  complaint text. Demo officers are not used for real department contacts.

## Open
- Phase 4 M1 live completions pass for all three tiers on NIM (`MODEL_DEEP` now same as
  `MODEL_STANDARD`) and OpenRouter free models; NIM embedding is still unverified (provider
  reports the configured embedding model degraded) and must be retried later without switching
  models.
- Sealed reveal flow not built: `can_reveal_sealed`, step up, reason, 15 minute grant,
  `sealed_access`, audit. Sealed unclassified items cannot be decided; admin is alerted.
  With reveal, alert only if no active triage officer has the permission.
- Check required draft fields against spec 8.6. Until confirmed, submit requires
  description, taluka and locality.
- `GET /v1/admin/promises` (admin promise listing) was not built.
- No n8n `webhook.department` consumer yet; those outbox rows go dead and alert admins.
- No real SMS or email notification provider: OTP/invite email uses SMTP (Mailpit
  locally), citizen SMS is noop, and M6 notifications record `noop:` provider refs.
- No admin approval endpoint (dual control); no email to admins on role change.
- Optional `STAFF_APP_URL` for invite links.
- Missing infrastructure/security pieces: gitleaks hook, PgBouncer test, name/address
  masking (needed before real complaint text reaches any external model), Celery trace_id,
  deployment (O3), staff domains (O5), SMS provider (O4), internal service token, security
  headers, 64 KB body limit, fail-open read limiter, row level security; behind a proxy set
  `FORWARDED_ALLOW_IPS`.
- Check Hindi and Marathi promise wording; verify phrasing in all citizen templates.
- Phase 4: graph resume after review decisions; handle names and addresses before real
  complaint text reaches an external model (synthetic data only until then).
- Phase 6: category text index with en/mr/hi aliases (spec 11.1); row-level hash/version
  pipeline (spec 11.3).
- Deferred scope: clusters, embeddings, attachments/uploads; keep the Section 14.5
  "evidence required" rule off until uploads exist; 18.5 submission artifacts (Mock API
  README with example requests, live Langfuse trace link on synthetic data, 2-5 minute
  demo video, scripted demo scenarios).

## Blockers
- Sealed reveal flow not built (see Open above): sealed unclassified items cannot be
  decided until it exists.
- Phase 4 work (graph resume, masking names/addresses for real data) blocks any real-data
  external-model use; synthetic data only until then.
- Phase 4: handle names and addresses before real complaint text reaches an external model.
  Synthetic data only until then.

## Deferred
- Deferred scope is included in `Open` above (clusters, embeddings, attachments/uploads,
  Section 14.5 evidence rule, graph resume, Phase 6 text index and row-level hashing,
  and the 18.5 submission artifacts).

## Organiser CSVs
- grievance_category_master: category_id, category, subcategory, responsible_department_id,
  responsible_department, default_assignee, sla_days, sensitive, identity_hiding,
  default_priority (to priority), auto_resolution_allowed, policy_note (ignore)
- department_directory: department_id, department_name, service_scope, jurisdiction_type,
  jurisdiction_mapping, contact_email_demo, contact_channel, mock_webhook_id (to webhook_id),
  is_real_contact, notes
- mock_grievance_history: grievance_id, complaint_text, category_id, category, subcategory,
  department_id, broad_location_taluka, broad_location_locality, submission_date,
  resolution_date, status, resolution_text, citizen_feedback, priority, sla_days, sensitive,
  identity_hiding, resolution_actor, ai_auto_closed, data_origin
- Demo officer names must equal default_assignee.

## Open problems (from earlier phases)
- Consolidated into `Open` above; sealed reveal remains the main functional blocker.