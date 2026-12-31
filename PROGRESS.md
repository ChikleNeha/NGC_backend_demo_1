# Constellation Civic: progress



Current phase: 7 (Staff + Admin) - Slice F done
Current module: Phase 7 Slice F (admin reference/ops/eval/trace) complete; next: Phase 7 remaining slices per doc/phases/Phase7_StaffAdmin.md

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

- Ext0 (Extensions): shared business clock and trigger-once keys. Migration 0011 adds

  `demo_clock` and `automation_triggers` (addendum A2); `app/domain/clock.py` exposes

  `real_now`, `business_now`, `advance`, `reset` and `current_offset` over the single

  DB row (API and worker agree); `app/domain/triggers.py` adds `claim_trigger` with

  `ON CONFLICT DO NOTHING` in the caller's transaction (no commit inside); admin router

  `/v1/admin/demo/clock` GET (admin) and POST `/advance` / `/reset` (admin + step up,

  403 FORBIDDEN in production) writes `demo_clock_changed` audit events. Sessions, OTP,

  idempotency, retention and audit real-time fields stay on real time. Verified:

  `tests/test_ext0_clock.py` 12 passed; migration upgrade/downgrade/check tests pass;

  full suite 1095 passed, 59 skipped, 7 live deselected; ruff check/format and mypy pass.

- Ext1 Slice 1A (Extensions): versioned policy snapshots, validation and activation.

  Migration `0013_policy_snapshots` (revision `0013`, down_revision `0012`) adds

  `policy_versions`, `policy_departments`, `policy_categories`, `policy_local_rules`,

  `policy_fields`, `information_requests`, `field_answers`, additive

  `complaints.policy_version_id`, `work_orders.policy_version_id`,

  `promises.reason` and the `superseded` promise status, with A3 constraints/indexes

  (one partial-unique active version, unique non-rejected version and content hash,

  FKs/cascades). `app/domain/policy.py` provides `parse_snapshot`, `validate_snapshot`,

  `content_hash`, `apply_snapshot` and `effective_policy` (local-rule override,

  department duty-officer assignee, protection-preserving `require_review`, `24|12`

  escalation default, `filed_at + SLA` due). `app/api/admin_policy.py` adds

  admin/step-up/idempotent multipart `POST /v1/admin/policy/apply` (four CSVs + version;

  rejects `policy_cases.csv`/unknown files; 200/422 shapes; no row/citizen text) and

  `GET /v1/admin/policy/versions` and `/versions/{id}`. Seed/CLI builds V1 from the

  three original CSVs with empty local rules/fields and null evidence/escalation, and a

  repeat seed reuses the same V1 by version+hash. `GET /v1/reference/categories` uses

  the active snapshot additively (`required_fields` objects, `evidence_mode`,

  `policy_version`) with the legacy reference-table fallback when no snapshot exists;

  cache is keyed by active policy version id and invalidated on activation. Supplied

  CSVs and the 800 history rows are untouched. Verified: `uv run alembic upgrade head`

  at `0013 (head)`; `uv run pytest tests/test_ext1_policy.py -q` 15 passed; full

  `uv run pytest -q` 1159 passed, 59 skipped, 7 deselected; `uv run ruff check .`,

  `uv run ruff format --check .` and `uv run mypy` pass.

- Ext1 Slice 1B (Extensions): open-case re-evaluation, field validation, intake answers,

  information requests and promise/work-order supersession. Field validation is exact per

  addendum A3 (trimmed nonempty text, whole JSON number and not bool in inclusive range,

  JSON boolean only, exact enum without trimming). `apply_snapshot` now re-evaluates every

  complaint with `policy_version_id IS NOT NULL` and `status NOT IN ('closed','rejected')`

  in the activation transaction: keeps id/public id/filed_at/history, sets the new

  `policy_version_id` and `filed_at + effective SLA` due date, supersedes the old pending

  resolution promise without rewriting it and appends a new `resolution` promise with

  reason `policy_change` (or `policy_change_overdue` when already past due), supersedes and

  recreates work orders only when the department changes (unique complaint + policy

  version), decrypts and revalidates stored answers, creates `information_requests` rows

  plus `notification.information_request` outbox notification for missing/invalid answers

  without moving status to `awaiting_info`, ratchets sensitivity/identity flags up only,

  and writes `policy_re_evaluated` audit events with codes/counts only. Replay and

  concurrent activation stay idempotent. New intake draft view additively returns

  `required_fields` definitions, current answers, `missing_required`, `invalid_fields`,

  `next_question_key` and `evidence_mode`; PATCH accepts `answers` stored encrypted via

  `FieldCipher` with AAD `field_answer:{owner_type}:{owner_id}:{field_id}` (never in draft

  JSON/logs); submit validates active required definitions, returns 422 with

  `missing_fields`/`invalid_fields`, and on success sets `complaint.policy_version_id`,

  copies encrypted answers and uses effective routing. Verified:

  `uv run pytest tests/test_ext1_policy.py -q` 28 passed (15 Slice 1A + 13 Slice 1B/1C);

  full `uv run pytest -q` 1178 passed, 59 skipped, 7 deselected; ruff check/format and mypy

  pass.

- Ext1 Slice 1C (Extensions): local `uv run python -m app.cli policy-check --version-dir

  <dir> --cases <csv> [--mode NEW|OPEN|both] [--sample N] [--seed N]`. `app/domain/

  policy_check.py` loads the four supplied snapshot CSVs through `parse_snapshot`

  (schema-validated, no DB/engine init), reuses `effective_policy_from_snapshot` and

  `evaluate_field_answers`/`validate_field_value`, reads `policy_cases.csv` read-only with

  no dedup, DB writes or model calls, reports deterministic mismatches for department, due

  date, review requirement, identity protection, field validity, evidence mode and

  escalation windows plus a summary count, and exits non-zero on mismatch (2 on input

  errors). Tests cover a hand-made CSV with modes/sampling/duplicates and deterministic

  samples of <=50 rows from supplied V2/V3/V4 `policy_cases.csv`; no supplied rows were

  ingested or persisted.

- Ext2 (Extensions): adversarial input guard and name/address masking. Migration 0012 adds

  `security_flags` (source_type/source_id index, one row per detected rule) and

  `SecurityFlag`; `app/domain/guard.py` detects en/hi/mr/Hinglish injection rules with

  NFKC/case/whitespace normalization, stores only keyed HMAC/rule IDs/score and writes

  `injection_flagged` audit detail with no raw text; optional `guard_classifier`

  confirmation uses only `llm.complete(route="guard_classifier")`, schema-validated and

  failure-isolated; untrusted/retrieved/assistant delimiter helpers and sealed withholding

  added. Masking covers existing phone/email/UPI/PAN/bank/house/pincode patterns plus

  conservative labelled names/addresses and flagged landmarks; log masking uses it and the

  gateway masks messages before every provider call/trace. Intake description/locality,

  complaint submit free text and suspicious ingest filenames are flagged while normal

  complaint creation/routing continues. Verified: `tests/test_ext2_guard.py` 49 passed;

  full suite 1144 passed, 59 skipped, 7 deselected; ruff check/format and mypy pass.

- Phase 4 M2: shared-deadline fallback, Redis TTL circuit breaker/degraded/budgets,

  actor-attributed per-attempt `llm_usage`, OpenRouter ZDR/free guard, optional Langfuse.

  Measured live deviation from spec 7.2 recorded below. Verified: full suite 1083 passed,

  59 skipped, 7 live deselected; live suite previously 6 passed, 1 skipped (NIM embedding

  still degraded) and NIM fast-intent rechecked with a live Langfuse trace; ruff

  check/format and mypy pass.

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



### Module M2: fallback, circuit breaker, budgets, degraded mode, Langfuse exporter - done

**Spec:** Phase 4 sections 7.3 (routing/fallback), 7.4 (budgets/cost), 15.3 (degraded

mode), 16.1 (Langfuse traces), 16.2 (LLM metrics/alerts); OpenRouter ZDR rule in 7.3.



**Measured deviation from spec 7.2 (approved by owner):**

- Live latency was measured for both providers before changing any timeout (2026-12-29,

  one completion each, 15 s measurement ceiling only; no config change during measurement):

  NIM `intent` 1606 ms / `guard_classifier` 1730 ms; OpenRouter `intent` 1248 ms /

  `guard_classifier` 1162 ms (all four succeeded; 4 OpenRouter requests total).

- `intent` and `guard_classifier` route timeouts raised from 3000 ms to 6000 ms

  (`llm_routes.yaml`, overridable via `LLM_ROUTE_TIMEOUTS`). With two configured

  candidates the shared deadline is split 50/50, so NIM keeps 3000 ms and OpenRouter gets

  3000 ms. This is a measured deviation from spec 7.2's 3 s target for those two routes.

- No other route timeout was changed. Cost estimate remains 0 (no paid plan) while token

  counting and budgets remain active.



**Implemented:**

- `app/llm/gateway.py`: shared monotonic deadline per `complete()` call; configurable

  attempt shares (default 0.5/0.5 for two candidates; last candidate gets all remaining);

  skip unconfigured providers/keys/models, data-disallowed providers, and open breakers;

  skip if remaining < floor (250 ms default); never pass a timeout above remaining.

  Fallback on `Timeout`, `RateLimited`, `Unavailable`, `QuotaExhausted`; do NOT fall back

  on `InvalidRequest`, `ContentBlocked`, or output-schema validation failure. One

  `llm_usage` row per provider attempt (failed and successful) with `provider`, `actor_id`,

  `actor_role`, `cost_estimate` 0. `complete()` and `embed()` now require an explicit

  `actor_id` and `actor_role` (`citizen`/`staff`) for per-user budgets. `embed()` still has

  no cross-provider fallback.

- `app/llm/breaker.py`: circuit breaker keyed by `(provider, model)`, Redis JSON state with

  TTL (cross-worker), in-memory fallback on Redis error. Opens after 5 failures in 30 s,

  half-open after 20 s, closes after 2 half-open successes; only fallback-eligible

  failures count; open breaker skips provider without a call.

- `app/llm/budgets.py`: per-user daily token budgets (citizen 60000, staff 400000),

  global daily token cap (configurable) with normal/economy/essential modes (80%/100%

  defaults), economy allows fast+standard only and scales output tokens; 50/80/100

  structured-log alerts deduped per day/threshold. Redis counters with TTL, in-memory

  fallback and fail-open on Redis loss.

- `app/llm/degraded.py`: degraded signal with reason (`all_fallbacks_failed`,

  `required_circuits_open`, `budget_essential`, `economy_route_blocked`) in Redis with TTL

  (300 s default) and in-memory fallback; Redis loss never closes or blocks filing.

- `app/llm/langfuse.py`: optional exporter, no-op when `LANGFUSE_*` unset; one generation

  per model call grouped by trace id, masked text only, no text at all for sensitive data,

  bounded timeout and all errors swallowed. Langfuse v3 `/api/public/ingestion` was shut down

  on 2026-11-16, so the exporter now sends OTLP/JSON to `/api/public/otel/v1/traces` with

  Bearer secret + `langfuse-project-id` (auto-resolved from `/api/public/projects` unless

  `LANGFUSE_PROJECT_ID` is set) + `x-langfuse-ingestion-version: 4`. Export runs in a

  bounded background task (`10 s` default) so remote latency does not delay model responses;

  `flush_langfuse()` drains pending exports for live checks/shutdown. Live verified

  2026-12-29 with a synthetic NIM `intent` call: trace

  `https://us.cloud.langfuse.com/project/cmy8ydcsk00n2ad0eouvjmls2/traces/ac23231545ade78b76d95540fcb68865`

  shows generation type, model, 23 input / 2 output tokens, cost 0, input/output text.

- OpenRouter: sends `provider: {zdr: true, data_collection: deny}` (`OPENROUTER_ZDR`);

  free `:free` variants blocked for `real`/`sensitive` data via `allows_data` hook.

  Measured finding: free OpenRouter endpoints have no ZDR route and return 404

  "No endpoints found matching your data policy (Zero data retention)" when ZDR routing is

  sent. The opt-in live tests send synthetic text and explicitly copy settings with

  `openrouter_zdr=False` so free models remain testable; runtime defaults to ZDR on.

  Both providers also intermittently return a transient 404 or timeout for healthy models

  (verified with direct requests returning 200 immediately after); live tests retry once

  on `Unavailable` or `Timeout` after a short delay, adding a request only when an attempt

  fails.

- Migration `0010_llm_usage_actor`: additive `provider`, `actor_id`, `actor_role` columns

  and actor/created index on `llm_usage`.

- Tests: `test_llm_fallback.py`, `test_llm_breaker.py`, `test_llm_budgets.py`,

  `test_llm_degraded.py`, `test_llm_langfuse.py` plus updated contract/routes/facade/live/

  usage tests. Live tests remain opt-in (`-m live_llm`) and few (no new routine calls).



**M1 starting point (do not regress):**

- `app/llm/gateway.py` `complete()` currently picks only the first provider from

  `llm_provider_order` (`_select_provider`) and passes the full route timeout to it; there

  is no fallback loop, no breaker, no budget check and no Langfuse export. `embed()` has no

  fallback by design.

- Route timeouts live in `app/llm/llm_routes.yaml`; no model ids in code/YAML. All calls

  must stay on `llm.complete(route=...)` / `llm.embed(route="embed")`. Every provider call

  writes an `llm_usage` row (migration 0009 is head; additive migration if needed).

  `cost_estimate` is currently always 0 and `cache_status` always `miss`.

- Providers: NIM -> OpenRouter -> Ollama -> degraded. OpenRouter live tests must use `:free`

  ids; free variants must never receive real complaint data, and OpenRouter requests must

  set zero-data-retention routing (not yet in the adapter).

- NIM embedding is unverified/degraded: never switch `MODEL_EMBED`; on failure callers use

  lexical search + queued embedding (implemented with duplicate detection later).



**M1 fast-route budget finding (resolved in M2; see measured deviation above):**

- Fake slow-provider test showed `complete(route="intent")` gives the primary provider the

  full 3000 ms; primary times out at ~3000 ms, the fallback is never called, and no time

  remains. Even with a fallback loop, reusing the full route timeout per attempt would

  exceed "route timeout covers all attempts together".

- Proposed fix: one monotonic deadline per call = route timeout. For each eligible

  candidate in configured order, skip open breakers; compute `remaining_ms`; give a

  non-final attempt only a share of remaining (e.g. configurable fraction: 0.6 for two

  candidates, 0.5/0.3/rest for three) and the last candidate all remaining; skip if

  remaining < floor (~250 ms). Never pass a timeout larger than remaining. Record one

  `llm_usage` row per attempt (failed and successful) and raise the last normalized error

  if all fail. Note: a 60/40 split on 3000 ms leaves NIM 1800 ms and OpenRouter 1200 ms;

  live OpenRouter free fast calls measured ~2.1-2.4 s, so fast-route fallback may also need

  a measured route-timeout adjustment (spec 7.2 says timeouts are targets until measured)

  or acceptance that fast falls to degraded. Ask owner before changing the 3 s target.

- Proposed TDD test: fake slow providers that sleep per `request.timeout_ms`; assert total

  elapsed <= route timeout + tolerance, fallback is called with the remaining budget, two

  usage rows exist, and a primary that succeeds within its share avoids the fallback.



**M2 deliverables:**

1. Fallback chain in `complete()` (not embeddings): fall back on `Timeout`, `RateLimited`,

   `Unavailable` (5xx/retired model 404), `QuotaExhausted`; do NOT fall back on

   `InvalidRequest`, `ContentBlocked`, or output-schema validation failure. Skip unconfigured

   providers/models/keys. Shared deadline/per-attempt budget as above.

2. Circuit breaker keyed by `(provider, model)` in Redis for cross-worker state (in-memory

   fallback for local/tests): open after 5 failures in 30 s, half-open after 20 s, close

   after 2 successes (same defaults as spec 9), configurable constants, fake-clock tests;

   only fallback-eligible failures count; open breaker skips provider without a call.

3. Budgets/cost: per-user daily token budget (citizen 60000, staff 400000, configurable)

   and per-request route token cap; global daily spend cap with modes normal/economy

   (fast+standard only, shorter outputs)/essential (templates/rules/human only) at

   configurable percentages, alerts at 50/80/100 (use existing outbox/admin_alert or

   structured logs; avoid duplicate alerts). Callers currently pass no user id: add an

   explicit actor id/role (or budget context) to gateway APIs rather than silently ignoring

   per-user budgets. Pricing is not configured and free models are 0 cost: define a

   config/env price source keyed by model id (no hardcoded ids) or keep cost 0 and base

   mode thresholds on tokens—confirm choice before implementing spend thresholds.

   Useful defaults: economy at 80%, essential at 100%; per-request caps from routes.

4. Degraded mode: detect when all fallbacks fail, required circuits are open, or budget mode

   is essential; return/record a clear degraded signal for callers (filing still works via

   existing rule-based flow). Full rule-based behavior per function arrives with each

   feature module; coordinate before adding persisted degraded-reprocessing state/table.

5. Langfuse exporter (optional, no-op when `LANGFUSE_*` unset): one trace per assistant turn

   or graph run, generation per model call with route, model, prompt_version, tokens, cost,

   latency, cache_status; only masked text; never sealed/raw complaint text; outage/timeout

   never blocks or fails a request. Test with a fake exporter and a scan of exported

   payloads for seeded PII/secrets. Langfuse keys are currently blank in `.env`; tests must

   not need live keys.

6. OpenRouter adapter: send zero-data-retention routing and block free variants for real

   complaint data/sensitive cases once those flows exist (adapter capability flag/hook).



**Verification for M2:** targeted fallback/budget/breaker/Langfuse tests (fake slow

providers, fake clock, fake exporter), then full `uv run pytest` (live excluded by

default), `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`; update this

file and ask owner before changing route timeouts, embedding model, or adding provider keys.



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



## Key files (Ext0)

- migrations/versions/0011_shared_clock_triggers.py

- app/db/models/shared.py (DemoClock, AutomationTrigger)

- app/domain/clock.py, app/domain/triggers.py

- app/api/admin_demo.py (router mounted in app/main.py)

- tests/test_ext0_clock.py; updated tests/test_models.py expected table set



## Key files (Ext1 Slice 1A)

- migrations/versions/0013_policy_snapshots.py (revision `0013`, down_revision `0012`)

- app/db/models/policy.py (PolicyVersion, PolicyDepartment, PolicyCategory,

  PolicyLocalRule, PolicyField, InformationRequest, FieldAnswer); additive columns in

  app/db/models/complaint.py; exports in app/db/models/__init__.py

- app/domain/policy.py (parse_snapshot, validate_snapshot, content_hash, apply_snapshot,

  effective_policy, active-snapshot reference cache helpers)

- app/api/admin_policy.py (router mounted in app/main.py); app/api/reference.py active

  snapshot switch with legacy fallback

- app/domain/demo.py seed V1 policy (and reset clears policy tables); app/cli.py reuse

  through seed_demo

- tests/test_ext1_policy.py; updated tests/test_models.py expected table set



## Ext7: Reopening and escalation ladder - addendum A5 ✅ COMPLETE



- Migration `0014_escalation.py` (revision `0014`, down_revision `0013`): creates

  `escalation_assignments` (department_id, level, staff_id), `escalation_events`

  (event_id, complaint_id, trigger_type, trigger_key, level_from, level_to,

  owner_staff_id, due_at, detail_json, created_at), and complaint columns

  `escalation_level` (smallint, default 0), `escalation_due_at` (timestamptz),

  `human_intervention_required` (boolean, default false). **Applied via `alembic upgrade head`.**

- `app/domain/escalation.py`: core escalation logic with

  `trigger_escalation(db, complaint, trigger_type, *, now_key)` in one transaction

  using `claim_trigger`; skips if trigger already processed or complaint closed/rejected;

  determines effective escalation hours from complaint's policy version (null → `24|12`,

  V4 `12|6` applies to later triggers only); advances one level (0→1→2), sets

  `human_intervention_required=true` at top level; writes `escalation_events`, audit

  events, and outbox notifications via deterministic `stable_ulid` ids; row locking for

  concurrency idempotency.

- `app/api/admin_escalation.py`: GET/PUT `/v1/admin/escalation_assignments` and

  `/v1/admin/escalation_assignments/{department_id}/{level}` (admin + step up,

  validate active staff and level 0..2); 409 missing department/staff, 422 inactive staff.

- Mounted in `app/main.py`; `app/workers/tasks.py` adds `check_escalations` task;

  `app/workers/celery_config.py` adds `escalation-checker` beat schedule every 300s.

- `app/domain/notifications.py`: new templates/topics:

  `notification.complaint_escalated`, `notification.escalation_owner`,

  `admin_alert.escalation_human_intervention`, `admin_alert.escalation_assignment_missing`.

- `app/domain/demo.py`: seed creates synthetic_demo escalation assignments (levels 0/1/2)

  for active snapshot departments; reset clears escalation tables.

- `tests/test_ext7_escalation.py`: targeted tests covering dispute reopen+escalate,

  ladder advancement (0→1→2→human flag), V4 12|6 vs default 24|12 hours, SLA miss

  idempotency, promise miss does not escalate, closed/rejected non-escalation,

  timeline preservation, and admin endpoint permissions/production-safe behavior.

- **Validation:** `uv run ruff check .` PASSED, `uv run ruff format --check .` PASSED,

  `uv run mypy app/` SUCCESS (no issues in 90 source files).

- No new login roles or guard-table transitions; reuse existing reopen/system-escalate

  behavior.



## Key files (Ext7)

- migrations/versions/0014_escalation.py

- app/db/models/escalation.py, app/db/models/complaint.py, app/db/models/__init__.py

- app/domain/escalation.py

- app/api/admin_escalation.py (mounted in app/main.py)

- app/domain/notifications.py

- app/domain/demo.py

- tests/test_ext7_escalation.py

- tests/test_models.py (updated expected table set)



### Key files (Ext1 Slice 1B/1C)

- migrations/versions/0014_escalation.py

- app/db/models/escalation.py, app/db/models/complaint.py, app/db/models/__init__.py

- app/domain/escalation.py

- app/api/admin_escalation.py (mounted in app/main.py)

- app/domain/notifications.py

- app/domain/demo.py

- tests/test_ext7_escalation.py

- tests/test_models.py (updated expected table set)



### Key files (Ext1 Slice 1B/1C)

- app/domain/policy.py (field validation, encrypted field answers, effective resolver,

  open-case re-evaluation, apply_snapshot re-evaluation wiring)

- app/domain/promises.py (supersede pending resolution, append chained resolution promise)

- app/domain/routing.py (policy-aware route/assign, work-order policy version, flag ratchet)

- app/domain/intake.py, app/domain/submit.py, app/api/intake.py, app/api/errors.py

- app/domain/notifications.py (notification.information_request topic/template/handler)

- app/api/admin_policy.py, app/domain/demo.py (cipher wiring)

- app/domain/policy_check.py, app/cli.py (policy-check command)

- tests/test_ext1_policy.py; updated tests/test_intake_api.py, tests/test_workers.py



## Ext8: Work order and task management - addendum A6 ✅ COMPLETE (WIP cleaned)

- Migration `0015_work_orders.py` (revises `0014`): additive columns on existing

  `work_orders` (`task_key` nullable + unique, `title`, `due_at` indexed,

  `last_progress_at`, `is_required`, `loop_blocked`), `complaint_id` made nullable

  (stand-alone orders; routing/policy orders have no task key so `task_key` stays

  nullable). New tables `task_dependencies` and `task_transfers` (FKs to

  `work_orders.task_key`). `task_templates` was in the WIP but dropped (unreferenced).

- `app/db/models/task_dependencies.py`, `task_transfers.py`; `WorkOrder` extended.

- `app/domain/work_orders.py`, `app/api/staff_work_orders.py`: fixed from WIP

  (from_dept, reason_hash, prerequisite query, reversed dependency rows, UUID task

  keys, timezone handling); duplicate internal route handlers removed.

- `app/domain/demo.py`: demo work orders derive departments from loaded categories

  (no hardcoded D022); idempotent on re-seed; `demo_officers` counts demo staff.

- `tests/test_ext7_escalation.py` rewritten as self-contained suite (10 passed);

  `tests/test_demo.py` zip fix; `tests/test_models.py` adds task tables.

- Validation: full suite 1184 passed, 59 skipped (17 pre-existing ERRORS in the old

  ext7 stub, now fixed); ruff check/format and mypy pass.



## Phase 5 (Assistant) - build plan (spec §8-§10)



Phase 5 is the largest phase; it is split so every slice is independently shippable.

Do NOT add tools whose data source does not exist yet (defer to Phase 6 / Ext6).



- **Slice 5A - conversation core (next session)**: migration `0016_assistant`

  (`conversations`, `conversation_turns` masked text only, `tool_calls`);

  `app/domain/assistant/` with `context_builder.py` (only place prompt text is

  concatenated, §8.2 order and token budgets), versioned prompt files

  `prompts/assistant/system/v1.md`, `policy_digest/v1.md`, `state.py` (§8.4 states,

  24h idle close, 10 min confirmation expiry), `tools/registry.py` (ToolSpec,

  §9.1 execution wrapper steps 1-9, envelope and error codes); 3 read tools

  (`lookup_complaint`, `list_my_complaints`, `get_policy_info`) reusing existing

  domain code; `POST /v1/assistant/chat`, `GET/DELETE /v1/assistant/conversations/{id}`;

  degraded-mode deterministic reply; tests `tests/test_assistant_core.py`.

- **Slice 5B - write tools + confirmations (§8.5)**: pending confirmations table

  (`confirmation_id`, `args_hash`, encrypted args, expires_at, single use);

  `submit_complaint`, `add_complaint_info`, `confirm_resolution`,

  `update_preferences`, `escalate_to_human`; idempotency key = confirmation_id;

  rate limits (submit 5/hour, escalate 10/hour).

- **Slice 5C - edge cases (§10) + staff tools**: the §10 table as required behaviours

  and tests; `summarize_case`, `draft_reply`, `get_decision_trace`; guard/retrieved

  text boundaries (Ext2 `guard_retrieved_text`/`prepare_untrusted_for_model`).

- **Slice 5D - knowledge and similarity (after Phase 6 index)**: `search_knowledge`,

  `find_similar_complaints`, `search_complaints`, `get_cluster_summary`,

  `apply_cluster_action`, `get_area_issue_status`.



## Key files (Ext2)

- migrations/versions/0012_security_flags.py; app/db/models/security.py (SecurityFlag)

- app/domain/guard.py (scan_text, normalize_text, flag_injection, guard_text,

  guard_retrieved_text, confirm_with_classifier, wrap_untrusted,

  prepare_untrusted_for_model, mask_for_model)

- app/domain/masking.py (labelled en/hi/mr/Hinglish name/address masking, optional

  landmark masking, mask_for_model); app/observability/masking.py (log masking)

- app/llm/gateway.py (defence-in-depth message masking before provider calls)

- integrated boundaries: app/domain/intake.py (update_draft), app/domain/submit.py

  (submit_complaint), app/api/intake.py, app/api/admin_ingest.py (filename flags),

  app/domain/audit.py (Detail allows rule-ID lists)

- tests/test_ext2_guard.py; updated tests/test_models.py expected table set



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

- Ext0: no new settings flag was needed; production refusal uses existing `ENV`.

  Demo clock GET uses `READ_AUDIT` (admin), advance/reset use `CHANGE_AUTONOMY`

  (admin + step up), so the Phase 2 permission matrix is unchanged. All three clock

  endpoints return 403 FORBIDDEN in production. `advance` validates per call (integers,

  non-negative, positive total, <= 365 days) and upserts row id=1; accumulated offset

  can exceed 365 days across multiple calls. Audit detail is codes/numbers only

  (`op`, `days`, `hours`, `offset_seconds`). Addendum status left at "proposed"; owner

  must confirm "approved for build" and whether the 365-day cap should apply to the

  accumulated offset or whether production GET should be hidden instead of 403.

- Phase 4 M2: one shared monotonic deadline covers all fallback attempts; two candidates

  split 50/50 (intent/guard_classifier 6 s -> NIM 3 s, OpenRouter 3 s, measured deviation

  from spec 7.2). One `llm_usage` row per attempt, cost 0, actor id/role required.

  Breaker/degraded/budget state is Redis with TTL and fails open with in-memory fallback so

  losing Redis never blocks filing. OpenRouter always sends ZDR routing and blocks free

  variants for real/sensitive data. Langfuse exporter is optional, masked-only, and timeout

  isolated.

- Ext1 Slice 1A: parser accepts UTF-8 CSV with or without a BOM (supplied snapshots

  include BOM), strips it when present, rejects invalid UTF-8/NUL as `bad_encoding`, and

  keeps exact prompts/field IDs. Validation is pure and reports structured

  `{file,row,column,code,message}` errors without row text; rejected attempts are stored

  as `policy_versions.status='rejected'` with `errors_json` and no snapshot rows.

  Activation is one transaction under a policy-head advisory lock; same version+hash

  non-rejected replay returns the existing row; active+1 order is enforced; old active is

  marked `superseded`; audit action `policy_activated` has IDs/codes only; cache is keyed

  by active policy version and validated on request. Seed V1 uses the three original CSVs

  plus empty local-rule/field files; supplied `policy_cases.csv` is never accepted.

  Version log uses `id` (alias of `policy_version_id` in persistence), newest first, with

  error count; detail returns `errors_json` and snapshot counts (`snapshot_summary`, with

  `snapshot` alias).

- Ext1 Slice 1B: re-evaluation filters to complaints with a non-null `policy_version_id` so

  legacy/unseeded rows stay untouched; `policy_change_overdue` is the new promise/audit

  reason when the recomputed due date is already past, old superseded promises keep reason

  `policy_change`; information-request notifications use new topic

  `notification.information_request`; `apply_snapshot` accepts an optional `FieldCipher`

  and falls back to settings only when answer rows need decrypting; legacy routing path

  remains when no active snapshot/policy version exists; activation additively inserts

  missing legacy department/category reference rows needed for FKs without modifying

  existing rows; draft response additive fields are included in existing API assertions.

- Ext1 Slice 1C: `policy-check` dispatches before settings/DB engine creation; mode is

  case-insensitive (`NEW`/`OPEN`/`both`); sampling is deterministic with `--seed` and

  selects uniformly from rows after `--mode` filtering; input errors exit 2, mismatches

  exit 1; all output lines are compact single-line records with a final Summary line.

- Ext2: `security_flags` stores one row per detected rule (sharing the same score and keyed

  HMAC `text_hash`); audit detail for `injection_flagged` has `rule_ids`, `score` and

  `text_hash` only. Guard hashing uses the existing `PHONE_PEPPER` with purpose

  `security_flag`; no new config, model or route was added. Deterministic rules always flag

  and never drop a complaint; they run on intake description/locality/taluka, complaint

  submit free text and ingested filename metadata. High-score model confirmation is an

  explicit helper (`confirm_with_classifier`) using only `guard_classifier` through

  `llm.complete`; failures/timeouts/invalid schema are swallowed and the rule result stands.

  Intake/submit currently use rules only (no automatic external call), keeping filing free

  of model dependence. Name/address masking is conservative and label-based in en/hi/mr/

  Hinglish; landmarks mask only with `mask_landmarks=True`. Phone/email/UPI/PAN/bank/house/

  pincode patterns remain. Gateway masks message text before every provider call and

  sensitive/sealed export text is `None`; delivered logs/traces still see only masked text.

  Untrusted/retrieved/assistant helpers wrap data in explicit delimiters and strip nested

  delimiters; sealed text is withheld (`None`), never mask-and-sent.



## Open

- Phase 4 M1 live completions pass for all three tiers on NIM (`MODEL_DEEP` now same as

  `MODEL_STANDARD`) and OpenRouter free models; NIM embedding is still unverified (provider

  reports the configured embedding model degraded) and must be retried later without switching

  models.

- Phase 4 M2 complete; live Langfuse trace verified with synthetic data on 2026-12-29 (see

  M2 above). Ext2 adds conservative name/address masking and defence-in-depth gateway input

  masking; OpenRouter free variants remain blocked for real/sensitive data by the adapter

  hook until paid/approved models exist, and free endpoints currently have no ZDR route

  (live synthetic tests opt out explicitly; ZDR remains the runtime default).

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

- Missing infrastructure/security pieces: gitleaks hook, PgBouncer test, Celery trace_id,

  deployment (O3), staff domains (O5), SMS provider (O4), internal service token, security

  headers, 64 KB body limit, fail-open read limiter, row level security; behind a proxy set

  `FORWARDED_ALLOW_IPS`.

- Ext1 exit demo/E1C: the full scripted walkthrough (V1 open pothole -> V2 -> invalid V3

  variants rejected -> valid V3 -> V4 with version log and no duplicate work order) is

  covered piecewise by `tests/test_ext1_policy.py` but has not yet been recorded as a

  single end-to-end demo run/script. Ext1 slices 1A, 1B and 1C are otherwise complete; do

  not start E2/E4 follow-ups or other extensions as part of Ext1.

- Ext2/E4 follow-ups when assistant/retrieval/evidence modules exist: call

  `guard_retrieved_text`/`prepare_untrusted_for_model`/`wrap_untrusted` at assistant and

  retrieval boundaries and decide whether `confirm_with_classifier` should be invoked

  automatically (currently explicit helper; intake/submit remain model-free). E4

  evidence uploads must guard filenames/photo metadata and never send sealed text to a

  model. Masking remains conservative with labelled false negatives (en/hi/mr/Hinglish

  name/address rules and landmark masking only when enabled).

- Check Hindi and Marathi promise wording; verify phrasing in all citizen templates.

- Phase 4: graph resume after review decisions.

- Phase 6: category text index with en/mr/hi aliases (spec 11.1); row-level hash/version

  pipeline (spec 11.3).

- Deferred scope: clusters, embeddings, attachments/uploads; keep the Section 14.5

  "evidence required" rule off until uploads exist; 18.5 submission artifacts (Mock API

  README with example requests, live Langfuse trace link on synthetic data, 2-5 minute

  demo video, scripted demo scenarios).



## Blockers

- Sealed reveal flow not built (see Open above): sealed unclassified items cannot be

  decided until it exists.

- Phase 4 graph resume after review decisions remains open; E2 now provides masked model

  inputs and sealed withholding before any external-model use.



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



## Phase 5 Slice A: Assistant conversation core (spec §8.1–§8.5, §9.1) ✅ COMPLETE

- Migration `0016_assistant.py` (revision `0016`, down_revision `0015`): `conversations`

  (id, subject_id FK citizens CASCADE, state in open/awaiting_clarification/

  awaiting_confirmation/handed_off/closed, language in en/mr/hi, summary_text,

  summary_turn_count, created_at, updated_at, closed_at), `conversation_turns`

  (turn_id, conversation_id FK CASCADE, role in user/assistant, text_masked only,

  intent, tier, created_at), `tool_calls` (call_id, conversation_id, turn_id,

  tool_name, args_masked jsonb, result_masked jsonb, status in ok/error, duration_ms,

  error_code, created_at) with check constraints and indexes; downgrade drops all three

  indexes/tables cleanly.

- `app/db/models/assistant.py` models exported in `app/db/models/__init__.py`;

  `tests/test_models.py` expected table set updated.

- `app/domain/assistant/`:

  - `context_builder.py` — the only place prompt text is concatenated. Fixed §8.2 order

    (system → policy digest → tool specs → summary → last 6 turns → facts → evidence →

    current message) with per-section token budgets. Truncation: drop oldest turns first,

    then lowest-ranked chunks; never drops system prompt, tool specs or the current

    message (raises `ContextBudgetExceeded` → 422 "shorten your message"). English

    prompts, reply-language line in the digest. `PROMPT_VERSION` is recorded on every

    LLM call. `prompts/assistant/system/v1.md` and `prompts/assistant/policy_digest/v1.md`

    added; `load_prompt` now accepts nested names (`assistant/system`).

  - `state.py` — §8.4 state machine (`can_transition`, `transition`, `close_if_idle` 24h,

    `confirmation_expired` 10 min, `assistant_is_silent`).

  - `messages.py` — en/mr/hi deterministic catalog (unavailable, handed_off_ack,

    shorten, out_of_scope).

  - `tools/registry.py` — `ToolSpec` dataclass (name, version, description, strict input/

    output models, permissions, side_effects, confirmation_mode, timeout_ms, retry,

    rate_limit, cache, handler + optional authorize/redact/source_ids) and the §9.1

    execution wrapper in order: authorize → validate (extra forbidden) → confirmation/

    idempotency → rate limit → breaker → timeout ≤ remaining turn budget → retry →

    validate output + 16 KB cut + redaction → tool_calls record + masked trace log.

    Envelope shapes (`ToolSuccess`/`ToolFailure`) and all 12 error codes exactly as

    §9.1; `FORBIDDEN` maps to `NOT_FOUND` for reads. In-process sliding-window rate

    limiter (reset helper for tests).

  - `tools/read_tools.py` — `lookup_complaint` (owner/officer-in-dept/admin, sealed →

    generic label, no text; non-authorized → NOT_FOUND), `list_my_complaints` (citizen

    own only, limit 1–20), `get_policy_info` (active snapshot with legacy fallback;

    `sensitive` shown to staff only, nulled for citizens). Thin wrappers over

    `app/domain/complaint_views.py` (shared with the REST API; `app/api/complaints.py`

    now delegates to it).

- `app/domain/assistant/chat.py` + `llm_gateway.py`: masks the message, persists the

  user turn (masked), builds context, calls the gateway route `assistant_chat`

  (fast tier, added to `llm_routes.yaml`/`ROUTE_TIERS`), runs up to 3 tool calls in

  parallel (reads only; unknown/unauthorized tool names are rejected), persists tool

  calls + assistant turn (masked), writes an `assistant_turn` audit event. Degraded

  mode check (`DegradedStore.get("assistant_chat")`) returns the localized template

  reply and never calls the model. Assistant replies are re-masked before storing.

- `app/api/assistant.py` mounted in `app/main.py` (`app.state.session_factory`):

  `POST /v1/assistant/chat` (citizen auth, idempotent via `claim`), `GET

  /v1/assistant/conversations/{id}` and `DELETE` (owner only; delete cascades turns and

  tool calls, writes `assistant_conversation_deleted` audit).

- Not added (reserved for 5B+): write tools, confirmations table, knowledge/similarity/

  cluster tools, staff assistant endpoints.

- Tests: `tests/test_assistant_core.py` — 16 passed (context order + truncation order,

  state transitions/idle close/confirmation expiry, tool wrapper ordering incl.

  authorization-before-validation, sealed redaction, 16 KB cut, concurrent 3-read fan-out,

  masked persistence/masking, tool call summary, degraded-mode template, owner-only

  GET/DELETE, tombstone). Verified: ruff check, ruff format --check, mypy pass.



## Phase 5 Slice B: Assistant write tools + pending confirmations (spec §8.5, §9.1, §9.2) ✅ COMPLETE

- Migration `0017_confirmations.py` (revision `0017`, down_revision `0016`): adds

  `citizens.discreet_messages` (int, default 1) and `pending_confirmations`

  (`confirmation_id` text PK, `conversation_id` FK conversations CASCADE, `user_id` FK

  citizens CASCADE, `tool_name`, `args_hash`, encrypted `args_enc`/`args_key_id`,

  `summary_text`, `expires_at` timestamptz, `status` in pending/confirmed/cancelled/

  expired, `created_at`, `consumed_at`); indexes on conversation and (user_id, status);

  reversible downgrade. `PendingConfirmation` exported in `app/db/models/__init__.py`;

  `tests/test_models.py` expected table set updated.

- `app/domain/assistant/confirmations.py`: `args_hash_of` (sha256 over sorted JSON),

  deterministic en/mr/hi `render_summary` from a code catalog, `create_confirmation`

  (encrypts args with `FieldCipher` + AAD `pending_confirmations.args:<id>`, sets

  conversation `awaiting_confirmation`), `expire_confirmations` (lazy, on read, reopens

  conversation), `list_confirmations`, `get_confirmation`, `decide_confirmation`

  (confirm/cancel), `validate_for_execution` (same id + same user + same tool + matching

  args hash, pending, not expired, single use), `consume_confirmation` (marks confirmed

  and returns conversation to open).

- `app/domain/assistant/tools/registry.py`: `ToolContext` gained optional `settings`;

  wrapper step 3 validates a write's confirmation against the exact args hash

  (CONFIRMATION_REQUIRED on mismatch/expired/used), writes never retry without a

  confirmation id (up to 2 with it), consumption happens once after success, an optional

  shared session lets a write execute and commit in the caller's transaction.

  `execute_tool` also accepts an optional `session`.

- `app/domain/assistant/tools/write_tools.py`: five thin wrappers registered for the

  correct roles:

  - `submit_complaint` (citizen, confirmation required, 5/hour) wraps

    `app.domain.submit.submit_complaint`; never depends on the LLM.

  - `add_complaint_info` (citizen, confirmation required) owner-only note/attachments,

    masked note, awaiting_info -> in_progress.

  - `confirm_resolution` (citizen, confirmation required) same rules as the confirm

    endpoint (closed / reopened+escalated; CONFLICT/NOT_FOUND/POLICY_BLOCKED).

  - `update_preferences` (citizen, confirmation required) language/discreet, sensitive

    complaints keep discreet true.

  - `escalate_to_human` (any authenticated, no confirmation, 10/hour) sets conversation

    `handed_off`, writes an `assistant_escalation` outbox event (`priority=critical` on

    crisis) and a system audit event, returns localized expected-response text.

- `app/domain/assistant/chat.py`: a model-proposed write is validated and staged as a

  pending confirmation (never executed); the chat result additively returns

  `confirmation_id`/`summary_text` when CONFIRMATION_REQUIRED, and any turn with a write

  runs its tool calls sequentially. `app/domain/assistant/messages.py` adds

  `escalation_expected_response`; `notifications.py` adds

  `admin_alert.assistant_escalation`.

- `app/api/assistant.py`: chat response additively includes `confirmation_id` and

  `summary_text`; new citizen endpoints `GET /v1/assistant/conversations/{id}/confirmations`,

  `POST /v1/assistant/confirmations/{id}/confirm` and `/cancel` (owner only, single-use,

  expiry-checked, args-hash checked, idempotent via `claim()`). The model call never

  executes a write. No knowledge/similarity/cluster tools or staff assistant endpoints.

- Tests: `tests/test_assistant_confirmations.py` — 16 passed (create/single-use confirm,

  args_hash mismatch, expiry, owner-only, cancel, encrypted args never plaintext, each write

  tool happy path + forbidden cases, submit rate limit, escalate crisis priority, chat

  staging + confirm idempotent replay, masked args in tool_calls). Migration/tests pass

  (`test_migrations` alembic check, `test_models`, `test_assistant_core`).

  Verified: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy app/` pass.

- Follow-up (live smoke): v1 prompts forbade all writes, which contradicted the 5B write

  tools. Added `prompts/assistant/{system,policy_digest}/v2.md` describing write tools and

  the confirmation flow (propose, wait for confirmation, never claim an action unless a

  tool result says so) and bumped `SYSTEM_PROMPT_VERSION`/`POLICY_DIGEST_VERSION` to `v2`

  in `context_builder.py`. Added opt-in `tests/test_assistant_live.py` (`-m live_llm`,

  synthetic text, NIM + free OpenRouter): the model proposes `update_preferences` for a

  language change and `escalate_to_human` for "I want to talk to a person". Live run:

  NIM 2 passed; OpenRouter free endpoints returned `RateLimited` (external throttle, same

  behaviour as the existing live tests). Full edge-case evaluation deferred to 5C.



## Key files (Phase 5 Slice B)

- migrations/versions/0017_confirmations.py

- app/db/models/assistant.py (PendingConfirmation), app/db/models/identity.py (Citizen.discreet_messages)

- app/domain/assistant/confirmations.py

- app/domain/assistant/tools/{registry.py,write_tools.py}

- app/domain/assistant/{chat.py,messages.py}

- app/api/assistant.py

- tests/test_assistant_confirmations.py



## Key files (Phase 5 Slice A)

- migrations/versions/0016_assistant.py

- app/db/models/assistant.py

- app/domain/assistant/{context_builder.py,state.py,messages.py,chat.py,llm_gateway.py}

- app/domain/assistant/tools/{registry.py,read_tools.py}

- app/domain/complaint_views.py

- app/api/assistant.py

- prompts/assistant/{system,policy_digest}/v1.md (now v2)

- tests/test_assistant_core.py

- tests/test_assistant_live.py (opt-in live smoke, Slice B follow-up)
## Phase 5 Slice C: Assistant edge cases (§10) + staff tools (§9.2) DONE
- Migration `0018_ai_outputs.py` (revision `0018`, down_revision `0017`): creates `ai_outputs`
  (output_id, complaint_id FK CASCADE, tool_name, kind case_summary|draft_reply, language,
  text_masked, ai_label ai_generated|ai_draft, model, source_ids jsonb, created_by FK
  staff_users SET NULL, created_at) with kind/label checks and complaint+created index;
  reversible downgrade. `AiOutput` exported in `app/db/models/__init__.py`;
  `tests/test_models.py` expected table set updated.
- `app/domain/assistant/edge_cases.py`: deterministic §10 detectors and helpers (no model
  in normal flow): incoming validation (empty/too long/garbage ? 400 `BAD_REQUEST`),
  language detection (en/mr/hi/other, mixed script by dominant script), crisis/sensitive/
  abuse/legal-threat/advice/close-sensitive/reveal/wants-human/out-of-scope rules, optional
  failure-isolated crisis classifier confirmation, configurable helpline text + duty contact
  (`Settings.crisis_helpline_{en,mr,hi}`, `Settings.duty_contact_email`), one-slot filing
  progress + 3-question offer, contradiction resolver (never silent overwrite), ambiguity
  clarification (<=3 choices, person offer after 2 tries), loop detection, in-process abuse
  rate limiter.
- `app/domain/assistant/chat.py` now runs the §10 lanes before the model: validation, PII
  masking, injection guard + flagging (`SecurityFlag`/`injection_flagged`), crisis lane
  (helpline text, `escalate_to_human` crisis ? critical outbox + duty contact, no normal
  flow), wants-human immediate escalation, sealed reveal refusal, sensitive-close ? human
  review, sensitive topic mid-conversation (discreet messages + review + handoff), out-of-
  scope deterministic reply (no model), privilege-only refusal, ambiguity clarification
  (awaiting_clarification), loop menu after 5 stalled turns, tool failure/not-found plain
  replies (no invented data), degraded fallback, unsupported-language English+nearest note.
  Tool output is scanned with `guard_retrieved_text`; flagged output is dropped from facts.
  `Outbox` alerts for legal threat and escalation review.
- `app/domain/assistant/context_builder.py`: policy digest is role-aware via explicit
  `<!-- role:citizen -->` / `<!-- role:staff -->` blocks in
  `prompts/assistant/policy_digest/v3.md` (version bumped to v3). `ChatResult.language`
  reflects the nearest supported reply language.
- `app/api/errors.py`: added `BAD_REQUEST` (400) and `OperationalError`/`InterfaceError`
  handlers returning 503 with Retry-After (Postgres down, no partial writes).
- Staff tools `app/domain/assistant/tools/staff_tools.py`: `summarize_case` (masked facts +
  standard `respond_staff` model, ai_generated, sealed ? POLICY_BLOCKED), `draft_reply`
  (standard `draft_reply` model, ai_draft, saved as `ai_outputs` row, sealed/sensitive ?
  POLICY_BLOCKED), `get_decision_trace` (ComplaintEvent steps, policy_rule_ids, trace_url
  admin-only). Registered for officer/admin with department scope (FORBIDDEN/NOT_FOUND);
  per-tool timeout/retry/rate limits per §9.2; thin wrappers over complaint_views/masking.
  No knowledge/similarity/cluster tools added.
- `app/api/staff_assistant.py`: `POST /v1/staff/assistant/tools/{tool_name}` under
  `STAFF_ASSISTANT`, runs one catalog tool through the §9.1 wrapper (mounted in app/main.py).
- Tests: `tests/test_assistant_edge_cases.py` (covers each applicable §10 row; FakeProvider
  only) and `tests/test_assistant_staff_tools.py` (permissions/scope/sealed/masking/API).
  Verified targeted: 40 passed; core/confirmations/models/migrations/errors 53 passed.
- Key files: migrations/versions/0018_ai_outputs.py, app/db/models/assistant.py (AiOutput),
  app/domain/assistant/{edge_cases.py,chat.py,context_builder.py,messages.py},
  app/domain/assistant/tools/staff_tools.py, app/api/{staff_assistant.py,errors.py},
  prompts/assistant/policy_digest/v3.md, tests/test_assistant_{edge_cases,staff_tools}.py

- Validation: uv run ruff check . and uv run ruff format --check . pass, uv run mypy app/
  passes (111 files). Full uv run pytest -q: 1264 passed, 59 skipped, 11 deselected after
  adding the four new settings to .env.example; the 	est_llm_fallback timing tests were
  re-run and pass.

## Staff email OTP (Brevo SMTP) + citizen fixed test code

- Staff (admin + officer) sign-in and step-up now always use a real random 6-digit OTP,
  stored hashed (HMAC), even when `OTP_TEST_MODE=true`. Citizen OTP stays on `000000` in
  non-production test mode. No Twilio/SMS provider was added; SMS adapter remains noop.
- `app/auth/otp.py`: removed the STAFF_EMAIL_DOMAINS gate in `request_staff`; the existing
  active `StaffUser` row check remains. Missing/unknown staff still get a decoy challenge
  with no send (no account enumeration).
- `app/auth/delivery.py` + `app/config.py`: added `SMTP_FROM_EMAIL` (required by
  `create_email_sender`, used as the From address so Brevo's verified sender is used
  instead of `no-reply@<domain>`). Removed `STAFF_EMAIL_DOMAINS` from Settings and its
  validation. `SMTP_URL` and `SMTP_FROM_EMAIL` are read from `.env`; placeholders added to
  `.env.example` (no credentials committed).
- `app/cli.py`: `create_first_admin` no longer restricts email domain. Added
  `python -m app.cli seed-staff --admin-email <gmail> --officer-email <gmail>` to create
  one demo admin and one demo officer (idempotent: existing emails are skipped).
- `.env` for local/deployment needs real values:
  `SMTP_URL=smtps://<brevo-smtp-login>:<brevo-smtp-key>@smtp-relay.brevo.com:465`
  and `SMTP_FROM_EMAIL=<verified sender address>`. `STAFF_EMAIL_DOMAINS` is now ignored.
- Docs: updated `doc/Constellation_Civic_Backend_Spec_v1_1.md` section 5.2/5.3 (citizen
  fixed code only, staff real OTP, no domain allowlist, Brevo SMTP env vars, role comes
  from `/v1/auth/me`).
- Tests updated with mocked SMTP / in-memory outbox (no network):
  `tests/test_auth_otp.py` (staff real code under test mode, gmail domain),
  `tests/test_auth_delivery.py` (SMTP_FROM_EMAIL From address + missing value),
  `tests/test_auth_api.py` (FakeSMTP captures staff codes), plus config/admin CLI test
  adjustments. Not run in this session — commands to run:
  `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy app/`,
  `uv run pytest -q tests/test_auth_otp.py tests/test_auth_delivery.py tests/test_auth_api.py tests/test_config.py tests/test_admin_guard.py`.

## Ext3 / E8: Work order tasks, dependencies and hand-off loops

- Migration `0019_work_order_tasks.py` (revises `0018`) supersedes the partial `0015`
  schema: migrates `work_orders.status` `open -> ready` and limits it to
  `blocked|ready|in_progress|done|cancelled|superseded`; replaces the old
  complaint/policy and global `task_key` uniqueness with unique
  `(complaint_id, task_key)`; rebuilds `task_dependencies` on `work_orders.id` with a
  no-self check; rebuilds append-only `task_transfers` (A6 columns + update/delete
  trigger); adds `task_templates` seeded with C003 `repair_pipe` (D022),
  `inspect_light` (D005 ready in parallel) and `repair_road` (D001, depends on
  `repair_pipe`). Adds trigger `trg_complaints_open_required_tasks` raising
  `open_required_tasks` when resolving with open required tasks.
- `app/domain/work_orders.py`: template/default task creation on routing (owner from
  duty assignment/officer fallback, due date from complaint SLA, idempotent per
  complaint + task_key), manual task creation with same-complaint/no-self/cycle DFS
  validation, readiness recomputation in the same transaction, progress/note with
  masked text + HMAC in audit and `last_progress_at`, and A6 loop rule (A->B->A without
  progress blocked, owner becomes E7 level-2 senior or active-staff fallback with
  admin alert, blocked history row, senior outbox notification, audit event, 409
  `task_loop_blocked`).
- API `app/api/staff_work_orders.py` (mounted in `app/main.py`): GET/create tasks on a
  complaint and POST progress/transfer on a task. Officers/admins only (service role
  refused), task/dept/admin scope with unrelated departments returning 404, masked
  free-text notes/reasons (hash only in audit) and resolution guard 409
  `open_required_tasks` in `app/api/staff_complaints.py` (also catches the DB trigger).
  Task-assigned officers gain masked complaint read in `complaint_views.py` without
  widening review/triage. `notifications.py` handles task-loop owner notifications and
  admin alerts.
- Demo `app/domain/demo.py`: seeds C003 burst-pipe demo cases when the reference
  dataset is loaded, showing parallel/blocked tasks, completion unblocking
  `repair_road`, and a blocked transfer loop reassigned to the responsible senior;
  reset clears task dependency/transfer rows and preserves test_demo counts.
- Tests: `tests/test_ext3_tasks.py` (9 tests covering C003 templates/readiness/unblock,
  cycle/self rejection, idempotency, state rules/note masking, resolution guard API +
  direct SQL trigger, optional/cancelled tasks, loop block/senior notification/history,
  progress-between-transfers, masked read and 404 scope). Verified `pytest
  tests/test_ext3_tasks.py` (9 passed), `pytest tests/test_migrations.py` (6 passed,
  including alembic model parity/downgrade), ruff and mypy on changed files, and full
  `pytest -q` (1277 passed, 59 skipped, 11 deselected).
- Existing tests adjusted: `tests/test_ext1_policy.py` WorkOrder status `ready`;
  `tests/test_models.py` expects `task_templates`; two route-wiring tests now supply
  `SMTP_FROM_EMAIL` required by the existing SMTP sender config.

## Ext 4 - Evidence forensics + vision description (2026-12-30)

Design: deterministic code decides the verdict; the vision model only describes what
changed; a person decides. No automatic close/reopen.

- `app/domain/evidence.py` (rewritten, pure): SHA-256, dHash perceptual hash, OpenCV
  ORB + RANSAC crop/scene matching (with aligned-pixel confirmation), blur/contrast/
  brightness/size guards, EXIF time (vs complaint + before photo) and GPS checks.
  Verdicts `PLAUSIBLE` / `INSUFFICIENT_EVIDENCE` / `NEEDS_REVIEW` via `verdict_for`
  (review > insufficient > plausible). `final_verdict` lets vision failure only raise
  uncertainty; `assess_single` for one upload; `prepare_for_vision` strips EXIF and
  downscales to 768px before any model call.
- `app/domain/evidence_vision.py` (new): asks the model to describe the change and
  report whether the problem is visible; never returns a verdict. Sealed complaints
  skip it entirely.
- `app/domain/llm/gateway.py` (rewritten): real image support. Chain
  `qwen` (NIM, default `qwen/qwen4-35b-a3b`) -> `openrouter` free vision models
  (`OPENROUTER_MODEL_STANDARD`, then gemma-4-31b/26b free) -> `llava` (Ollama, each
  photo described separately). Errors redacted; image bytes never logged/stored.
- APIs: `POST /v1/complaints/{id}/evidence` (single upload: verdict, flags, sha256,
  phash, size, captured_at) and `POST /v1/staff/complaints/{id}/evidence/compare`
  (code verdict + vision description; sealed cases code-only). Removed the old
  single-image `CompleteResponse` flow and the three bypass clients
  (`app/llm/qwen_client.py`, `llava_client.py`, `moondream_client.py`).
- Config: `EVIDENCE_QWEN_*`, `EVIDENCE_OPENROUTER_MODEL`, `EVIDENCE_LLAVA_*`,
  `EVIDENCE_VISION_TIMEOUT_S`, `EVIDENCE_VISION_MAX_SIDE`, crop/scene thresholds.
  Deps: numpy, opencv-python-headless, pillow, python-multipart.
- Notes: NIM and OpenRouter free vision endpoints currently answer 503 (NVIDIA
  "content safety screening is temporarily unavailable") or 429 (Gemma rate limit).
  The chain falls through and the case is marked uncertain; code checks always run.
- Tests: `tests/test_ext4_evidence.py` (18 passed), ruff and mypy clean.
- NOT built yet: persisted evidence table + worker + officer matched/suspicious/
  uncertain lists (needs migration + object storage).

## Ext 4 - Module 4 (persistence, review, officer lists) + Module 5 (demo) (2026-12-30)

- `app/db/models/evidence.py` + `migrations/versions/0020_evidence_items.py`:
  `evidence_items` table (complaint_id, role, sha256, phash, size, captured_at,
  verdict, flags_json, vision_json, sealed, decision/decided_by/decided_at,
  created_by/created_at). Hashes/verdict only - never image bytes. Indexes on
  sha256, phash, complaint_id.
- `app/domain/evidence_service.py`: `record_single` (upload), `record_comparison`
  (assess + vision unless sealed -> store both rows), `ensure_review_item`
  (one open review item per complaint for evidence_needs_review, idempotent),
  `list_evidence` (matched / suspicious / uncertain buckets), `decide_evidence`
  (officer accept/reject; verdict never rewritten), `bucket_for`.
- `app/api/staff_complaints.py`: compare now persists and opens a review item
  on NEEDS_REVIEW; new `GET /v1/complaints/{id}/evidence` (three lists) and
  `POST /v1/evidence/{id}/decision` (accept/reject). No status change anywhere.
- `app/api/complaints.py`: single upload now persists via `record_single`.
- Crop-reuse tightened: ORB alignment now also checks that the after frame maps
  to a strictly smaller region inside the candidate (`is_crop`), and pixel diff
  threshold is 10. Same-place after photos are no longer flagged as reuse.
- Demo: `scripts/evidence_demo.py` generates synthetic before/after scenes and
  prints verdict, bucket and flags; `--vision` also runs the description chain.
- Tests: `tests/test_ext4_evidence.py` (20 passed) incl. cropped-before-as-after
  detection and bucket mapping. ruff and mypy app clean.

## Ext 4 - vision models removed (2026-12-30)

Per decision: deterministic checks are enough. Removed the vision gateway
(`app/domain/llm/gateway.py`), `app/domain/evidence_vision.py`, `final_verdict`,
`prepare_for_vision`, and the vision config settings (EVIDENCE_QWEN_*,
EVIDENCE_LLAVA_*, EVIDENCE_OPENROUTER_MODEL, OPENROUTER_BASE_URL,
EVIDENCE_VISION_*). `evidence_items.vision_json` stays in the schema but is
always null. Added `summary_for(verdict, flags)` -> plain sentence used in the
compare response and the officer lists ("This photo needs review: ...").
Tests annotated for mypy (`tests/test_ext4_evidence.py`, 15 tests);
ruff/mypy clean; config env-example test passes.

## Phase 7 Slice A: clusters + Autonomy Dial (spec 14.3) (2026-12-31)

- Migration `0023_clusters_autonomy.py` + ORM `complaint_clusters`, `cluster_members`,
  `policy_autonomy` (levels 0-2, category ceiling, rule id), exported from
  `app/db/models/__init__.py`.
- `app/domain/clusters.py`: similarity grouping with sealed/sensitive redaction,
  member merge/unmerge, shared summary counts only, cluster actions, department/admin
  scope filtering and stats refresh.
- `app/domain/autonomy.py`: active policy snapshot lookup, dial ceilings, rule ids,
  seeding/reading rows and admin change rules.
- APIs: `GET /v1/staff/clusters` and `GET /v1/staff/clusters/{id}` (department-scoped
  masked summaries) and `GET/PATCH /v1/admin/autonomy` (`READ_AUDIT` read,
  `CHANGE_AUTONOMY` with step-up and audit chain records).
- Assistant staff tools (`get_cluster_summary`, `get_cluster_detail`) expose only
  masked members and source ids; confirmation text added for autonomy changes.
- Tests: `tests/test_clusters.py` covers grouping, scope isolation, sealed/sensitive
  redaction, admin dial changes, audit rows and staff assistant summary.

## Phase 7 Slice B: risk prediction, autonomy movement, Promise Ledger admin/export (spec 14.2-14.4) (2026-12-31)

- Migration `0024_risk_scores_autonomy_movements.py` + ORM `risk_scores` (kind
  `sla_breach|recurrence`, score 0..1, level low/medium/high, factors JSON, unique
  complaint+kind, kind+level index), cluster root-cause review flag columns and
  `policy_autonomy` evaluation cursors; reversible downgrade and ORM parity verified.
- `app/domain/risk.py`: transparent code-only formulas with every component stored in
  `factors_json`: `sla_breach = 0.5*min(age_days/sla_days,1) + 0.3*load_percentile +
  0.2*category_past_breach_rate`; `recurrence = 0.7*min(resolved_same_category_locality_90d/3,1)
  + 0.3` when reopened; levels high >=0.70, medium >=0.40, low otherwise; overdue open
  complaints always high. No trained model or accuracy claim.
- Risk recomputed on status transitions/reopen (`app/domain/routing.py`), hourly SLA
  worker (`workers.compute_sla_risk`), nightly recurrence worker
  (`workers.compute_recurrence_risk`), with schedules in `celery_config.py`. High
  before-due SLA risk enqueues one outbox alert per complaint+kind+SLA window to
  department officers (`notification.sla_breach_risk`, staff template ids only, never
  raw text). High recurrence sets `root_cause_review_flagged` on affected clusters and
  appends an audited system event once.
- Autonomy movement in `app/domain/autonomy.py`: evaluates matching department/category
  review decisions since the last cursor on the active policy snapshot; approved counts
  as accepted, edited/overridden do not; >=20 decisions promotes one level at >=90%
  acceptance or demotes one level below 75% (floor 0, never above ceiling, sensitive
  ceiling 0 stays 0); at most one step per run; records old/new level, counts, rate,
  movement rule and rule id in the audit chain. Nightly worker
  `workers.evaluate_autonomy`; deterministic CLI path `python -m app.cli
  evaluate-autonomy`; reruns with no new decisions are idempotent.
- Promise Ledger admin/export: `GET /v1/admin/promises` (`READ_AUDIT`) with `broken`,
  `complaint_id`, `kind`, `status`, `limit`/`offset` filters, masked-only text
  (`text_masked`, raw text never returned), `status`, `due_at`, `superseded_by` chain
  link. Daily worker `workers.export_promise_ledger` writes each complaint's latest
  chain head hash, global digest, counts and timestamp to `PROMISE_LEDGER_EXPORT_PATH`
  (unset = disabled no-op; one file per UTC day, rerun same day skipped; audit event
  carries date/count/hash/file name only, no secrets or raw text).
- Staff risk exposure: new/updated department-scoped staff complaint list/detail
  (`GET /v1/staff/complaints`, `GET /v1/staff/complaints/{id}`) and search/similar
  results expose only `risk_level`/`risk_score`; cluster list/detail and assistant
  cluster summary include max member risk and review flag. Citizen/public views and
  sealed/sensitive text remain unchanged.
- Tests: `tests/test_risk.py` (formulas/boundaries, overdue high, status/reopen
  recompute, worker idempotency, before-due officer alert, cluster flag + audit,
  department isolation, no citizen or sealed leakage), `tests/test_autonomy_movement.py`
  (promote/demote thresholds, edited/overridden rejected, floor/ceiling/zero ceiling,
  one step/run, idempotent rerun, audit rows, <20 kept for next run),
  `tests/test_admin_promises.py` (permission scope, filters, masked list,
  superseded_by, export content/idempotency/day files/no raw text). Updated
  `tests/test_workers.py` beat/task/topic sets, `tests/test_models.py` table list and
  `.env.example`. Verified: `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run mypy app`, and targeted suites `test_admin_promises.py`, `test_risk.py`,
  `test_autonomy_movement.py`, `test_clusters.py`, `test_migrations.py`,
  `test_workers.py`, `test_worker_tasks.py` (107 passed). Re-ran affected
  promise/routing/review/staff/config/model tests after test expectation updates.


## Phase 7 Slice C: closure verifier + Fix Watcher (spec 14.5) (2026-12-31)

- Migration `0025_closure_fix_watch.py` + ORM models in `app/db/models/closure.py`
  and `Complaint.resolution_note_enc`/`resolution_note_key_id`: `closure_verifications`
  (one idempotent result per complaint/attempt, structured reasons JSON), 
  `confirmation_reminders` (one per complaint/stage) and `fix_watch_links` (one link
  per repeat complaint/earlier closed case). Reversible downgrade and ORM/migration
  parity verified by `tests/test_migrations.py`.
- `app/domain/closure.py`: resolution notes are masked then encrypted in the complaint
  row (`FieldCipher`, context `complaints.resolution_note:<id>`), never returned raw.
  `verify_closure` checks the note exists and that configured
  `CLOSURE_EVIDENCE_REQUIRED_CATEGORIES` have non-rejected evidence; the optional fast
  model on route `verifier` checks every complaint point is answered. Model
  uncertainty, invalid output or provider failure creates an idempotent open review
  item (`rule=closure_verification_failed`) with reason codes/IDs only and never
  changes complaint status. Sealed complaints skip the model; prompts are masked and
  untrusted text is wrapped. Synthetic imported history is exempt from the no-note
  check so existing history transition flows keep working.
- Staff transition wiring (`app/api/staff_complaints.py`): `TransitionIn` accepts an
  optional `resolution_note` (falls back to existing `reason` for compatibility),
  stores the masked/encrypted note, records only presence + HMAC in the status event,
  and invokes the verifier without blocking or changing status. Staff complaint detail
  exposes department-scoped `linked_earlier_cases` (IDs, public ID, status, closed_at).
- Confirmation reminders: `send_confirmation_reminders` runs hourly via
  `workers.send_confirmation_reminders` / `confirmation-reminders-hourly` beat. After
  configurable `CONFIRMATION_REMINDER_DAYS` (default 3 and 7) it queues one outbox
  message per complaint/stage (`notification.confirmation_reminder`, IDs/stage only),
  skips complaints with a citizen reply since resolution, appends one audit event, and
  never closes or changes status. Localized en/mr/hi discreet templates added.
- Fix Watcher: `app/domain/fix_watcher.py` links a new complaint to the most recent
  earlier closed complaint with the same category and locality within configurable
  `FIX_WATCHER_WINDOW_DAYS` (default 30) at submission. It is idempotent per complaint,
  leaves the new complaint's ID/status/text/timeline/promises intact, writes one
  `fix_watch_linked` audit event, queues `notification.fix_watch_recurrence` to the
  assigned active officer (falling back to active officers in the complaint's
  department only), and raises recurrence risk to high with Fix Watcher factors in
  `risk_scores.factors_json`. Staff detail shows the earlier case.
- Config/env: `.env.example` adds `CLOSURE_EVIDENCE_REQUIRED_CATEGORIES`,
  `CONFIRMATION_REMINDER_DAYS` and `FIX_WATCHER_WINDOW_DAYS`; `Settings` validates CSV
  lists and the env-example test stays exact.
- Tests: new `tests/test_closure_verifier.py` (note/evidence checks, rejected evidence,
  idempotent review item without status change, uncertainty/model failure/invalid
  output, sealed masking, no raw note/text in audit/review/notifications, reminder
  due stages/idempotency/no auto-close/citizen reply skip/localized template) and
  `tests/test_fix_watcher.py` (matching/window/category/locality filters, idempotent
  link/audit/outbox, identity/timeline/promise preservation, recurrence risk raise,
  assigned-officer notification + department fallback + dedupe, staff detail scope and
  department isolation). Updated `tests/test_workers.py` topics/tasks/beat sets and
  `tests/test_models.py` table list.
- Validation: `uv run ruff check .` (clean), `uv run ruff format --check .` (249 files
  formatted), `uv run mypy app` (140 files clean), target suites
  `tests/test_closure_verifier.py tests/test_fix_watcher.py tests/test_clusters.py
  tests/test_risk.py tests/test_promises.py tests/test_workers.py
  tests/test_migrations.py -q` -> 85 passed, 2 skipped (pre-existing `test_promises`
  pure tests skip when `DATABASE_URL` is unset); `tests/test_migrations.py -q`
  -> 6 passed. Also re-ran affected submit/worker/complaint/staff/admin/ext3/config/
  model suites: `tests/test_submit.py tests/test_worker_tasks.py
  tests/test_complaints_api.py tests/test_staff_transition.py
  tests/test_admin_ingest.py tests/test_ext3_tasks.py tests/test_config.py
  tests/test_models.py -q` -> 117 passed.

## Phase 7 Slice D: sealed reveal + staff citizen reply (spec 5.8, 12.2) (2026-12-31)

- Migration `0026_sealed_reveal.py` + ORM `StaffUser.can_reveal_sealed` and
  `app/db/models/sealed.py` `sealed_access` (access_id, complaint_id, staff_id,
  masked reason, scope text|identity, status pending_approval|active|denied|expired,
  optional second_approver_id/approved_at, created_at, expires_at) with check
  constraints and indexes; reversible downgrade and ORM/migration parity verified
  by `tests/test_migrations.py`.
- `POST /v1/staff/complaints/{id}/reveal` (`REQUEST_REVEAL`, officer/admin,
  department-scoped with 404 outside scope, `can_reveal_sealed` required, step-up
  required, reason 5-500 chars, extra fields forbidden): text reveal decrypts
  `complaints.text_original_enc` with the existing `FieldCipher` context and returns
  `access_id`, `text`, `expires_at` (15 minutes) once; the plaintext is never stored,
  cached, logged, traced, sent to an LLM, put in outbox, or placed in audit detail.
  Every grant is a `sealed_access` row and one `sealed_reveal` audit event with
  `access_id`, IDs, scope/status and a keyed HMAC of the masked reason only.
  Staff detail/list/queue/search/assistant responses stay sealed-safe.
- Identity dual control: `"identity": true` on reveal creates a `pending_approval`
  grant and returns only `access_id`/status/expiry. A distinct admin
  (`POST /v1/staff/sealed-access/{access_id}/approve`, admin role, reveal flag,
  step-up, not the requester, pending and unexpired) records `second_approver_id`
  and `approved_at`, resets the 15-minute TTL from approval, returns the private
  handle once, and appends a `sealed_identity_approved` audit event with IDs and
  reason HMACs only. Expired pending requests are marked `expired`; re-approval,
  self-approval, non-admin approval and reuse are refused.
- `POST /v1/staff/complaints/{id}/reply` (`REPLY_TO_CITIZEN`, officer/admin,
  department-scoped with 404 outside scope, idempotency via existing `claim` on
  `staff.reply` + body hash, message 1-2000 chars, closed/rejected conflict):
  masks the message, stores only the masked body in the `staff_reply` event with
  a body HMAC in detail, and enqueues one `notification.staff_reply` outbox row
  containing complaint_id/event_id only. The outbox handler uses localized en/mr/hi
  citizen templates and switches to discreet templates when the complaint requests
  discreet messages; notification bodies never contain the reply or complaint text.
  Citizen timeline keeps the existing label-only behaviour with localized
  "Reply from department" labels in en/mr/hi.
- Tests: new `tests/test_reveal.py` (text reveal response/TTL, encrypted at rest,
  masked reason and HMAC-only audit chain, no log/outbox/notification leakage,
  permissions, department 404, flag, step-up, reason/extra validation, non-sealed
  conflict, admin scope, identity approval/self-approval/non-admin/expiry/audit),
  new `tests/test_staff_reply.py` (masking, audit chain, outbox payload IDs only,
  localized/discreet delivery, citizen timeline label, idempotent replay and
  payload mismatch, permissions/scope/state/validation) and new
  `tests/test_permissions.py` (reveal/reply matrix). Updated `tests/test_models.py`
  (`sealed_access` table/columns) and `tests/test_workers.py` (topic classification
  and template coverage).
- Validation: `uv run ruff check .` clean, `uv run ruff format --check .` clean
  (254 files), `uv run mypy app` clean (141 files); targeted suites
  `tests/test_reveal.py tests/test_staff_reply.py tests/test_permissions.py
  tests/test_auth_permissions.py tests/test_staff_transition.py
  tests/test_complaints_api.py tests/test_workers.py tests/test_worker_tasks.py
  tests/test_models.py tests/test_migrations.py tests/test_review_decision.py
  tests/test_config.py tests/test_masking.py tests/test_assistant_staff_tools.py -q`
  -> 202 passed, 21 skipped (pre-existing environment-gated skips; all Slice D
  tests ran and passed).

## Phase 7 Slice E: admin staff lifecycle + admin audit (spec 5.1-5.14, 16.3) (2026-12-31)

- Migration `0027_staff_role_requests.py` revises `0026`: adds `staff_role_requests`
  (`request_id`, `target_staff_id`, `requested_by`, `requested_role`,
  `requested_active`, `status`, `second_approver_id`, timestamps) with check
  constraints for role/status, distinct non-self approver, no self-request and
  admin-only activation requests, plus target/status and status/expiry indexes.
  ORM parity added in `app/db/models/identity.py` (`StaffRoleRequest`, exported from
  `app/db/models/__init__.py`); downgrade drops indexes/table. `tests/test_models.py`
  updated for the new table.
- Admin staff API (`app/api/admin_staff.py`):
  - `GET /v1/admin/staff` (`MANAGE_STAFF`, step-up via permission matrix): role,
    department and active filters; stable cursor pagination (`limit`/`cursor`);
    decrypts stored email with `FieldCipher` and the staff email context, never
    returns hashes, encrypted blobs, tokens or session data.
  - `PATCH /v1/admin/staff/{staff_id}` (`MANAGE_STAFF`, step-up): role,
    `department_ids`, `active`, `can_reveal_sealed` and existing `is_triage`
    behaviour/tests preserved. Role/department/activation/reveal changes are audited
    on the existing hash chain with IDs/flags only. Active sessions are revoked on
    deactivation, role change, removal of a department privilege, and removal of
    sealed-reveal permission; revocation tombstones are written to the session cache.
  - Last active admin protection in code (`LAST_ADMIN` conflict) and existing DB
    trigger `ck_staff_users_last_admin` retained.
  - Dual control when more than one active admin exists: admin grants/removals and
    admin activation changes create a pending `staff_role_requests` row and return
    202 with `role_request_id`; `GET /v1/admin/staff/role-requests` lists requests;
    `POST /v1/admin/staff/role-requests/{id}/approve` requires a distinct active
    admin with recent step-up, refuses requester self-approval, is idempotent for the
    same approver, expires requests after 24 hours (marking them `expired`), and
    applies role/activation changes with audit, admin email and session revocation.
  - Admin email notifications: new `notification.staff_role_changed` and
    `notification.staff_activation_changed` outbox topics and templates. Payloads
    contain `staff_id`/`actor_id` only; the outbox handler emails all active admins
    with the staff ID reference only (no email/name/reason/session data).
- Admin audit API (`app/api/admin_audit.py`, mounted in `app/main.py`):
  - `GET /v1/admin/audit` (`READ_AUDIT`, admin-only): filters for actor,
    actor type, action, complaint ID/public ID, `date_from`/`date_to`, cursor
    pagination; returns safe audit projection only. Raw `reason` column and unsafe
    detail keys (reason/text/body/email/phone/name/token/secret/sealed/raw/etc.) are
    stripped; HMAC/hash fields and ID/code fields are retained.
  - `POST /v1/admin/audit/verify` (`READ_AUDIT`, admin-only): verifies the system and
    per-complaint hash chains with `chain_is_intact`/`event_hash`, returns
    `intact`, chain/event counts and non-sensitive break details (`complaint_id`,
    `event_id`, `code`).
- Tests: new `tests/test_admin_staff.py` (list filters/pagination/email safety,
  permission/step-up, department/reveal changes, audit and session revocation,
  dual-control grant/self-approval/idempotency/expiry, admin deactivation dual
  control, last-admin code + DB trigger, admin email notifications IDs only) and
  `tests/test_admin_audit.py` (admin scope, filters, cursor/date pagination, unsafe
  field stripping, chain verification and forged-break reporting). Updated
  `tests/test_workers.py` topic/template sets.
- Validation: `uv run ruff check .` clean; `uv run ruff format --check .` clean
  (258 files); `uv run mypy app` clean (142 files). Required suite
  `tests/test_admin_staff.py tests/test_admin_audit.py tests/test_auth_permissions.py
  tests/test_invitations.py tests/test_invitations_api.py tests/test_admin_triage.py
  tests/test_admin_guard.py tests/test_models.py tests/test_migrations.py
  tests/test_workers.py -q` -> 105 passed, 4 skipped (pre-existing environment-gated
  skips; all Slice E tests ran). Broader affected suite `test_auth_api.py
  test_auth_sessions.py test_auth_otp.py test_auth_crypto.py test_auth_delivery.py
  test_auth_rate_limit.py test_cli_triage.py test_admin_promises.py
  test_admin_ingest.py test_reveal.py test_staff_reply.py test_staff_transition.py
  test_complaints_api.py test_config.py test_audit.py test_permissions.py
  test_review_decision.py test_worker_tasks.py -q` -> 168 passed, 30 skipped
  (pre-existing environment-gated skips). Not run: live LLM/search tests and other
  out-of-scope suites.
- Next Phase 7 gaps: remaining admin reference-data CRUD (categories/departments),
  knowledge document upload/reindex/jobs, cache purge, usage/equity/eval/traces
  endpoints and live provider/evaluation coverage.

## Phase 7 Slice F: admin reference CRUD + ops/usage/equity/eval/trace (spec 12.2, 13, 14.7, 16.3, 17.2) (2026-12-31)

- Migration `0028_eval_tables.py` revises `0027`: adds `eval_cases`, `eval_runs` and
  `eval_results` matching `doc/schema.sql` (case text/expected category/sensitivity/tag,
  run metrics JSON, per-case predicted category/sensitivity/correct/latency/trace), with
  reversible downgrade. ORM models added in `app/db/models/eval.py` and exported from
  `app/db/models/__init__.py`; `tests/test_models.py` table/column parity updated.
- Admin reference API (`app/api/admin_reference.py`, mounted in `app/main.py`):
  - `GET/PUT /v1/admin/departments` and `GET/PUT /v1/admin/categories`, all admin-only
    (`READ_AUDIT` for reads, `WRITE_REFERENCE` plus fresh step-up for writes).
  - PUT accepts a single object, a bare list, or `{"items": [...]}`; validates IDs,
    lengths, SLA bounds, extra fields, duplicate IDs, responsible-department FK and
    rejects sensitive categories with auto-resolution enabled. Validation errors are
    safe RFC 9457 responses.
  - Writes audit `departments_updated`/`categories_updated` on the existing hash chain
    with created/updated counts and IDs only (no names, emails or contact values), commit,
    and invalidate the reference cache using the active policy version. Public
    `/v1/reference/*` endpoints and policy snapshot tables remain unchanged.
- Admin ops API (`app/api/admin_ops.py`, mounted in `app/main.py`):
  - `POST /v1/admin/cache/purge` (admin + step-up via `WRITE_REFERENCE`): accepts
    `target`/`scope`/`kind`/`cache` body aliases or query `scope`, normalizes
    all/semantic/retrieval (including `_cache` forms), calls `purge_search_caches` with
    target-specific patterns, invalidates the reference cache, audits `cache_purged`
    with target/count only, and swallows cache outages with a warning log returning a
    safe zero-count response.
  - `GET /v1/admin/usage` (admin): aggregate calls/tokens/cost from `LLMUsage` for
    1-90 days, grouped by route/model/actor role, plus current budget mode/counters from
    the existing `BudgetManager.status()` (`BudgetStatus` added in `app/llm/budgets.py`
    and exported). No actor IDs, prompts, messages or complaint data.
  - `GET /v1/admin/equity` (admin): aggregate complaint counts, resolution counts/rate
    and average resolution hours by language, input mode and locality, plus eval
    cases/correct/accuracy overall and per language. No raw complaint text or case text.
  - `POST/GET /v1/admin/eval/runs` and `GET /v1/admin/eval/runs/{run_id}` (admin):
    POST requires `Idempotency-Key`, counts matching cases (tag/limit), creates a queued
    `eval_runs` row, audits `eval_run_created`, returns 202, and enqueues
    `workers.run_eval` best-effort; replay returns the stored response without
    re-enqueueing, differing body returns conflict. Worker/domain runner in
    `app/domain/eval.py` masks case text, deterministically matches current category
    IDs/names, upserts `eval_results`, stores safe metrics, audits
    `eval_run_completed` as system actor, and is idempotent once completed. Responses
    include status/counters/results but never raw case text.
  - `GET /v1/admin/traces/{trace_id}` (admin): returns masked metadata and links only:
    LLM usage metadata without actor IDs, safe-filtered complaint events via
    `_safe_detail` (extended to strip prompt/completion/instruction/transcript keys),
    complaint ID/public ID links, and optional Langfuse trace URL from settings. Never
    returns raw/sealed complaint text, prompts, tokens, contact details or PII; missing
    traces return 404.
- Worker/config/reuse: `workers.run_eval` task and `enqueue_eval` added to
  `app/workers/tasks.py` (low-priority queue) and registered task tests updated in
  `tests/test_workers.py`; `purge_search_caches(settings, patterns=...)` extended in
  `app/domain/search/cache.py`. Existing permissions/step-up helpers, audit chain,
  idempotency `claim`, settings, Redis clients and `LLMUsage` records reused; no new
  permissions or hardcoded model IDs/secrets added.
- Tests: new `tests/test_admin_ops.py` covering admin/officer/citizen permissions,
  missing/stale step-up, reference CRUD/validation/audit/cache invalidation/public
  fallback, cache purge target normalization/audit/outage safety, usage aggregation/no
  actor or prompt leakage, equity aggregation by language/mode/locality and eval
  accuracy/no raw text, eval create/replay/conflict/idempotency/worker execution/status,
  trace masking/no leakage/404, and safe validation errors. Updated
  `tests/test_models.py` and `tests/test_workers.py`.
- Validation: `uv run ruff check .` clean; `uv run ruff format --check .` clean
  (264 files); `uv run mypy app` clean (146 files). Required suite
  `tests/test_admin_ops.py tests/test_models.py tests/test_migrations.py
  tests/test_workers.py tests/test_permissions.py tests/test_auth_permissions.py
  tests/test_admin_audit.py tests/test_admin_staff.py -q` -> 101 passed. Affected
  reference/policy/knowledge/ingest/config/worker suite
  `tests/test_demo.py tests/test_ext1_policy.py tests/test_reference_api.py
  tests/test_ingest.py tests/test_admin_ingest.py tests/test_config.py
  tests/test_worker_tasks.py tests/test_search_chunking.py tests/test_search_pipeline.py
  tests/test_assistant_rag.py -q` -> 136 passed, 1 deselected. An extra full
  `uv run pytest -q` run reached 1354 passed, 59 skipped, 13 deselected, 25 failed;
  all 25 failures are pre-existing shared-container order pollution from
  `tests/test_clusters.py` committing PolicyVersion/categories/departments without
  cleanup before `test_demo.py`, `test_ext1_policy.py` and `test_reference_api.py`
  (those files pass in the affected invocation above); no Slice F test failed.
- Not run / remaining gaps: live provider/search tests (opt-in environment-gated) and
  other out-of-scope suites; admin knowledge document upload/list/delete/reindex/jobs
  endpoints remain; Ext5 (silent citizens/resume/retry, `tests/test_ext5_silent.py`)
  and Ext6 (recurring hotspots/root causes, `tests/test_ext6_hotspots.py`) remain
  unimplemented; live provider evaluation coverage still to follow.
