# Constellation Civic: progress

Current phase: 3 (Complaint core)
Current module: M5 (Ingest)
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

## Current module: M5 (Ingest)
Files:
- `app/domain/ingest.py`: CSV validation and load for categories, departments, history
- `app/api/admin_ingest.py`: `POST /v1/admin/ingest/{kind}` (admin, step up, 202 job)

## Phase 3 modules left
- M6 Workers: celery_app, outbox sweeper, promise watchtower, notifications.
  Purge expired idempotency rows (24 hours) and abandoned intake drafts (7 days).
  Render and send the queued submit notification.

## Key files (Phase 3)
- app/domain/: state_machine, sensitivity, audit (append_event), promises (create_promises,
  settle_promise), routing (route, assign, change_status, pick_officer), masking (mask_text),
  intake, submit
- app/db/models/: complaint.py, outbox.py, reference.py, identity.py
- app/api/: intake.py, reference.py, idempotency.py, staff_complaints.py (get_db),
  complaints.py (citizen list/read/confirm/messages), admin_staff.py (set_triage)
- Command: uv run python -m app.cli set-triage --email <email> [--off]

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

## Open
- Check required draft fields against spec 8.6. Until confirmed, submit requires
  description, taluka and locality.

## Blockers
- Sealed reveal flow not built (can_reveal_sealed, step up, reason, 15 minute grant,
  sealed_access, audit). Sealed unclassified items can't be decided; admin is alerted.
  With reveal, alert only if no active triage officer has the permission.
- Phase 4: handle names and addresses before real complaint text reaches an external model.
  Synthetic data only until then.

## Deferred
- Clusters, embeddings, attachments/uploads.
- Keep the Section 14.5 "evidence required" rule off until uploads are built.
- Graph resume after review decisions (Phase 4).
- Watchtower must escalate and notify for every broken promise.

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
- No admin approval endpoint (dual control not built); no email to admins on role change.
- Optional STAFF_APP_URL for invite links.
- gitleaks hook, PgBouncer test, name/address masking, Celery trace_id, deployment (O3),
  staff domains (O5), SMS provider (O4).
- Internal service token, security headers, 64 KB body limit, fail-open read limiter,
  row level security are not built. Behind a proxy set FORWARDED_ALLOW_IPS.
- Check Hindi and Marathi promise wording.