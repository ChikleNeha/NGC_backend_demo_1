## Next Extension Prompt

**Extension E8: Work Order Task Management (addendum A6)**

### Overview
Extend the system with task and work order management capabilities as described in spec sections 14.7 and addendum A6. This builds on the existing Ext7 escalation foundation.

### Key Deliverables

1. **`work_orders` table** (additive columns):
   - `title text null`, `task_key text null`, `due_at timestamptz null`
   - `last_progress_at timestamptz null`, `is_required boolean not null default true`
   - `loop_blocked boolean not null default false`
   - Status values: `blocked`, `ready`, `in_progress`, `done`, `cancelled`, `superseded`
   - Existing `open` rows migrate to `ready`; existing `assignee_staff_id` remains the owner

2. **`task_dependencies` table**:
   - `task_id text FK work_orders, depends_on_task_id text FK work_orders`
   - PK `(task_id, depends_on_task_id)`, check `task_id <> depends_on_task_id`
   - Creation rejects cycles in the same transaction

3. **`task_transfers` table (append-only)**:
   - `transfer_id text PK, task_id text FK, from_department_id text, to_department_id text`
   - `from_staff_id text null, to_staff_id text null, outcome text CHECK in ('moved','blocked')`
   - `reason_hash text null, progress_since_last boolean, created_at timestamptz`
   - Blocked loop attempts recorded with `outcome='blocked'` and never change owner except to the senior officer

4. **`task_templates` table**:
   - `template_id text PK, category_id text null, task_key text, title text, department_id text`
   - `is_required boolean default true, depends_on jsonb (list of task_key)`
   - Unique `(category_id, task_key)`. Seeded demo data, not part of policy snapshots
   - Default when no template matches: one required task for the routed department
   - Seed minimum for C003: `repair_pipe` D022, `inspect_light` D005 (ready in parallel), `repair_road` D001 depends on `repair_pipe`

5. **Endpoints**:
   - `GET /v1/staff/complaints/{complaint_id}/tasks` - O (task/dept scope) / A - list tasks with dependencies, status, owner, due date
   - `POST /v1/staff/complaints/{complaint_id}/tasks` - O (task/dept scope) / A - optional manual task `{title, department_id, owner_staff_id?, due_at?, depends_on_task_ids?}`
   - `POST /v1/staff/tasks/{task_id}/progress` - O (owner/dept) / A - body `{status?: in_progress|done, note?}`; updates `last_progress_at`, recomputes dependants
   - `POST /v1/staff/tasks/{task_id}/transfer` - O (owner/dept) / A - body `{to_department_id, to_staff_id?, reason?}`; 409 `task_loop_blocked` when loop rule fires, response names senior owner

6. **Resolution guard**: staff transition to `resolved_pending_confirmation` returns 409 if `open_required_tasks` while any required task is not `done`/`cancelled`; database trigger raises the same refusal

7. **Task-assigned officers gain masked read access** to that complaint; unrelated departments still get 404

### Dependencies
- Builds on Ext7 (escalation assignments, escalation events, complaint columns)
- Requires Ext1 (policy snapshots for department/category routing)
- Requires Ext2 (guard text masking for complaint content)
- Requires Ext3 (promises and audit chain for task progress tracking)

### Validation
- `uv run ruff check .` - all checks pass
- `uv run ruff format --check .` - all checks pass
- `uv run mypy app/` - no issues in source files
- Targeted tests for work order creation, dependency cycles, transfer logic
- Full pytest suite with Docker (requires testcontainers)

### Next Steps
1. Create migration for new tables (`work_orders`, `task_dependencies`, `task_transfers`, `task_templates`)
2. Implement `app/domain/work_orders.py` with CRUD operations and dependency cycle detection
3. Implement `app/api/staff_work_orders.py` with all 6 endpoints
4. Add seed data for demo work orders tied to existing demo departments
5. Update `app/main.py` to mount the new router
6. Add `app/workers/tasks.py` entries for task progress tracking and loop detection
7. Run full validation suite

### Prompt
"Implement E8: Work Order task management (addendum A6) - add work_orders table, task_dependencies, task_transfers, task_templates, and 6 new API endpoints for task progression and transfers. Build on Ext7 escalation foundation. Validate with ruff check/format/mypy and full pytest suite."