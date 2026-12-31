# Constellation Civic — Backend API Reference

> Auto-generated from the FastAPI OpenAPI schema (`app/api/*.py`). Use this as the contract between backend and the Admin / Officer frontends.

## 1. Conventions

- **Base URL:** all business endpoints live under `/v1` (health probes are at `/healthz`, `/readyz`, `/startupz`).
- **Auth transport:** either `Authorization: Bearer <session_token>` **or** the `cc_session` cookie.
- **CSRF:** with cookie auth, every non-GET request must also send `X-CSRF-Token: <token>` matching the `cc_csrf` cookie. Bearer auth does not need it.
- **Device binding:** optional `X-Device-Id` header; a session is bound to the device it was created on.
- **Roles:** `citizen`, `officer`, `admin` (plus internal `service`). "Officer" = staff user scoped to one or more departments; "Admin" sees everything.
- **Step-up:** permissions `CHANGE_AUTONOMY`, `WRITE_REFERENCE`, `MANAGE_STAFF` require a fresh OTP within the last 10 minutes (use `POST /v1/auth/step_up`).
- **Department scope:** officers only see complaints/tasks/clusters in their `department_ids`; admins are unscoped.
- **Media type:** JSON (`application/json`). Problem errors use RFC 9457 shape with `application/problem+json`.

### Error response

```json
{
  "type": "about:blank",
  "title": "Forbidden",
  "status": 403,
  "detail": "You are not allowed to do this.",
  "instance": "/v1/staff/complaints/abc123",
  "code": "forbidden",
  "trace_id": "…",
  "errors": [{"field": "title", "message": "…"}]
}
```

`errors` is present on 422 validation errors. `Retry-After` header is present on 429/503. Status codes used: 200, 201, 202, 204 (no body), 400, 401, 403, 404, 409, 422, 429, 500, 503.

### Permission -> roles matrix

| Permission | Roles |
|---|---|
| `FILE_COMPLAINT` | citizen |
| `READ_OWN_COMPLAINTS` | citizen |
| `CONFIRM_RESOLUTION` | citizen |
| `READ_DEPARTMENT_COMPLAINTS` | officer, admin, service |
| `READ_ALL_COMPLAINTS` | admin, service |
| `REQUEST_REVEAL` | officer, admin |
| `TRANSITION_STATUS` | officer, admin, service |
| `CLUSTER_ACTIONS` | officer, admin |
| `REVIEW_DECISIONS` | officer, admin |
| `REPLY_TO_CITIZEN` | officer, admin |
| `STAFF_ASSISTANT` | officer, admin |
| `CHANGE_AUTONOMY` | admin |
| `READ_REFERENCE` | officer, admin, citizen |
| `WRITE_REFERENCE` | admin |
| `MANAGE_STAFF` | admin |
| `READ_OWN_AUDIT` | officer, admin |
| `READ_AUDIT` | admin |
| `RUN_AGENTS` | service |

---

## 2. Endpoint index

### Public

| Method | Path | Summary | Access |
|---|---|---|---|
| GET | `/healthz` | Healthz | Public |
| GET | `/readyz` | Readyz | Public |
| GET | `/startupz` | Startupz | Public |
| POST | `/v1/auth/citizen/otp/request` | Citizen Request | Public (rate-limited) |
| POST | `/v1/auth/citizen/otp/verify` | Citizen Verify | Public (rate-limited) |
| POST | `/v1/auth/staff/accept_invitation` | Accept Invitation | Public (invitation token) |
| POST | `/v1/auth/staff/otp/request` | Staff Request | Public (rate-limited) |
| POST | `/v1/auth/staff/otp/verify` | Staff Verify | Public (rate-limited) |
| GET | `/v1/knowledge/search` | Knowledge Search | Public (optional auth widens ACL) |
| GET | `/v1/reference/categories` | List Categories | Public |
| GET | `/v1/reference/localities` | List Localities | Public |

### Citizen

| Method | Path | Summary | Access |
|---|---|---|---|
| POST | `/v1/assistant/chat` | Chat | citizen |
| POST | `/v1/assistant/confirmations/{confirmation_id}/cancel` | Cancel Pending | citizen |
| POST | `/v1/assistant/confirmations/{confirmation_id}/confirm` | Confirm Pending | citizen |
| DELETE | `/v1/assistant/conversations/{conversation_id}` | Delete Conversation | citizen |
| GET | `/v1/assistant/conversations/{conversation_id}` | Get Conversation | citizen |
| GET | `/v1/assistant/conversations/{conversation_id}/confirmations` | Get Confirmations | citizen |
| GET | `/v1/complaints/{public_id}` | Read Complaint | citizen |
| POST | `/v1/complaints/{public_id}/confirm` | Confirm Resolution | citizen |
| POST | `/v1/complaints/{public_id}/evidence` | Upload evidence image and run quality checks | citizen |
| POST | `/v1/complaints/{public_id}/messages` | Add Message | citizen |
| POST | `/v1/intake/sessions` | Start Intake | Public OR citizen (optional auth) |
| GET | `/v1/intake/sessions/{session_id}` | Resume Intake | Public OR citizen (session owner / token) |
| PATCH | `/v1/intake/sessions/{session_id}` | Edit Intake | Public OR citizen (session owner / token) |
| GET | `/v1/me/complaints` | List My Complaints | citizen |

### Admin

| Method | Path | Summary | Access |
|---|---|---|---|
| GET | `/v1/admin/audit` | List Audit | admin |
| POST | `/v1/admin/audit/verify` | Verify Audit | admin |
| GET | `/v1/admin/autonomy` | List Autonomy | admin |
| PATCH | `/v1/admin/autonomy` | Change Autonomy | admin |
| POST | `/v1/admin/cache/purge` | Purge Caches | admin |
| GET | `/v1/admin/demo/clock` | Get Clock | admin |
| POST | `/v1/admin/demo/clock/advance` | Advance Clock | admin |
| POST | `/v1/admin/demo/clock/reset` | Reset Clock | admin |
| GET | `/v1/admin/departments` | List Departments | admin |
| PUT | `/v1/admin/departments` | Upsert Departments | admin |
| GET | `/v1/admin/equity` | Equity Report | admin |
| GET | `/v1/admin/escalation_assignments` | List Escalation Assignments | admin |
| PUT | `/v1/admin/escalation_assignments/{department_id}/{level}` | Set Escalation Assignment | admin |
| GET | `/v1/admin/eval/runs` | List Eval Runs | admin |
| POST | `/v1/admin/eval/runs` | Create Eval Run | admin |
| GET | `/v1/admin/eval/runs/{run_id}` | Get Eval Run | admin |
| POST | `/v1/admin/ingest/{kind}` | Upload Csv | admin |
| GET | `/v1/admin/knowledge/documents` | List Documents | admin |
| POST | `/v1/admin/knowledge/documents` | Upload Document | admin |
| DELETE | `/v1/admin/knowledge/documents/{document_id}` | Delete Document Endpoint | admin |
| GET | `/v1/admin/knowledge/documents/{document_id}` | Get Document | admin |
| GET | `/v1/admin/knowledge/jobs` | List Jobs | admin |
| POST | `/v1/admin/knowledge/reindex` | Reindex Documents | admin |
| POST | `/v1/admin/policy/apply` | Apply Policy | admin |
| GET | `/v1/admin/policy/versions` | List Policy Versions | admin |
| GET | `/v1/admin/policy/versions/{version_id}` | Get Policy Version | admin |
| GET | `/v1/admin/promises` | List Admin Promises | admin |
| GET | `/v1/admin/staff` | List Staff | admin |
| GET | `/v1/admin/staff/invitations` | List Invitations | admin |
| POST | `/v1/admin/staff/invitations` | Invite | admin |
| GET | `/v1/admin/staff/role-requests` | List Role Requests | admin |
| POST | `/v1/admin/staff/role-requests/{request_id}/approve` | Approve Role Request | admin |
| PATCH | `/v1/admin/staff/{staff_id}` | Update Staff | admin |
| GET | `/v1/admin/traces/{trace_id}` | Get Trace | admin |
| GET | `/v1/admin/usage` | Usage Report | admin |
| POST | `/v1/auth/step_up` | Step Up | Any signed-in staff (officer/admin) |
| POST | `/v1/staff/assistant/tools/{tool_name}` | Call Staff Tool | officer, admin |
| GET | `/v1/staff/clusters` | Get Clusters | officer, admin, service |
| GET | `/v1/staff/clusters/{cluster_id}` | Get Cluster | officer, admin, service |
| POST | `/v1/staff/clusters/{cluster_id}/actions` | Post Cluster Action | officer, admin |
| GET | `/v1/staff/complaints` | List Staff Complaints | officer, admin |
| GET | `/v1/staff/complaints/{complaint_id}` | Get Staff Complaint | officer, admin |
| GET | `/v1/staff/complaints/{complaint_id}/evidence` | Officer evidence lists: matched, suspicious, uncertain | officer, admin |
| POST | `/v1/staff/complaints/{complaint_id}/evidence/compare` | Compare before/after evidence images | officer, admin |
| POST | `/v1/staff/complaints/{complaint_id}/reply` | Reply To Citizen | officer, admin |
| POST | `/v1/staff/complaints/{complaint_id}/reveal` | Reveal Complaint | officer, admin |
| GET | `/v1/staff/complaints/{complaint_id}/tasks` | List Complaint Tasks | officer, admin |
| POST | `/v1/staff/complaints/{complaint_id}/tasks` | Create Complaint Task | officer, admin |
| POST | `/v1/staff/complaints/{complaint_id}/transition` | Transition Complaint | officer, admin, service |
| POST | `/v1/staff/evidence/{evidence_id}/decision` | Officer accepts or rejects one evidence item | officer, admin |
| GET | `/v1/staff/hotspots/proposals` | Get Hotspot Proposals | officer, admin, service |
| POST | `/v1/staff/hotspots/proposals/{proposal_id}/decision` | Post Hotspot Decision | officer, admin |
| GET | `/v1/staff/review_queue` | List Reviews | officer, admin |
| POST | `/v1/staff/review_queue/{review_id}/decision` | Decide Review | officer, admin |
| POST | `/v1/staff/sealed-access/{access_id}/approve` | Approve Identity Reveal | officer, admin |
| GET | `/v1/staff/search/categories` | Staff Search Categories | officer, admin, service |
| GET | `/v1/staff/search/complaints` | Staff Search Complaints | officer, admin, service |
| GET | `/v1/staff/search/similar` | Staff Similar Complaints | officer, admin, service |
| POST | `/v1/staff/tasks/{task_id}/progress` | Update Progress | officer, admin |
| POST | `/v1/staff/tasks/{task_id}/transfer` | Transfer | officer, admin |

### Other

| Method | Path | Summary | Access |
|---|---|---|---|
| GET | `/v1/admin/categories` | List Categories | Admin |
| PUT | `/v1/admin/categories` | Upsert Categories | Admin |
| POST | `/v1/auth/logout` | Logout | Any signed-in user |
| GET | `/v1/auth/me` | Me | Any signed-in user |
| DELETE | `/v1/auth/sessions` | Revoke Other Sessions | Citizen only |
| GET | `/v1/auth/sessions` | List Sessions | Citizen only |
| POST | `/v1/intake/sessions/{session_id}/submit` | Submit Intake | Citizen only |

---

## 3. Endpoint details

For each endpoint: access, path/query params, request body fields (inline) and response statuses with schema names. Field-by-field definitions of every named schema are in **Section 4**.

## Public endpoints

### `GET /healthz`

**Summary:** Healthz  
**Access:** Public  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |

---

### `GET /readyz`

**Summary:** Readyz  
**Access:** Public  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |

---

### `GET /startupz`

**Summary:** Startupz  
**Access:** Public  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |

---

### `POST /v1/auth/citizen/otp/request`

**Summary:** Citizen Request  
**Access:** Public (rate-limited)  

**Request body** (`application/json`, required)

Schema: [`CitizenRequest`](#citizenrequest)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `phone` | string | yes |  |  |
| `purpose` | enum(`file`, `track`, `signin`) | yes |  | enum: `file`, `track`, `signin` |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ChallengeOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/auth/citizen/otp/verify`

**Summary:** Citizen Verify  
**Access:** Public (rate-limited)  

**Request body** (`application/json`, required)

Schema: [`CitizenVerify`](#citizenverify)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string | yes |  | maxLength: 26 |
| `phone` | string | yes |  |  |
| `code` | string | yes |  |  |
| `remember` | boolean | no | False |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | SessionOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/auth/staff/accept_invitation`

**Summary:** Accept Invitation  
**Access:** Public (invitation token)  

**Request body** (`application/json`, required)

Schema: [`AcceptInvitation`](#acceptinvitation)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `token` | string | yes |  | maxLength: 100 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 204 | no body | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/auth/staff/otp/request`

**Summary:** Staff Request  
**Access:** Public (rate-limited)  

**Request body** (`application/json`, required)

Schema: [`StaffRequest`](#staffrequest)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `email` | string | yes |  | maxLength: 254 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ChallengeOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/auth/staff/otp/verify`

**Summary:** Staff Verify  
**Access:** Public (rate-limited)  

**Request body** (`application/json`, required)

Schema: [`StaffVerify`](#staffverify)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string | yes |  | maxLength: 26 |
| `email` | string | yes |  | maxLength: 254 |
| `code` | string | yes |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | SessionOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/knowledge/search`

**Summary:** Knowledge Search  
**Access:** Public (optional auth widens ACL)  
**Description:** Hybrid vector + lexical retrieval. ACL is applied inside both SQL queries.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `q` | query | yes | string |  |
| `language` | query | no | enum(`en`, `mr`, `hi`) \| null |  |
| `doc_types` | query | no | enum(`policy`, `sop`, `faq`)[] \| null |  |
| `top_k` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | KnowledgeSearchOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/reference/categories`

**Summary:** List Categories  
**Access:** Public  
**Description:** Active policy snapshot when one exists; old reference table as fallback.

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object[] | Successful Response |

---

### `GET /v1/reference/localities`

**Summary:** List Localities  
**Access:** Public  
**Description:** Only imported history, never live citizen input. An empty list is valid.

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | LocalityOut[] | Successful Response |

---

## Citizen endpoints

### `POST /v1/assistant/chat`

**Summary:** Chat  
**Access:** citizen  
**Permission:** `FILE_COMPLAINT`  
**Description:** Send one message to the assistant and get a reply.

**Request body** (`application/json`, required)

Schema: [`ChatIn`](#chatin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `conversation_id` | string \| null | no |  |  |
| `message` | string | yes |  | maxLength: 16000 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ChatOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/assistant/confirmations/{confirmation_id}/cancel`

**Summary:** Cancel Pending  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** Cancel one pending confirmation without executing it.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `confirmation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ConfirmationCancelOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/assistant/confirmations/{confirmation_id}/confirm`

**Summary:** Confirm Pending  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** Execute one pending write exactly once (owner only, single use, expiry checked).

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `confirmation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ConfirmationResultOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `DELETE /v1/assistant/conversations/{conversation_id}`

**Summary:** Delete Conversation  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** Data-deletion request (spec 8.1): remove the conversation and its masked turns.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `conversation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | app__api__assistant__DeleteOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/assistant/conversations/{conversation_id}`

**Summary:** Get Conversation  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** Return the caller's own conversation with masked turns only.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `conversation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ConversationOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/assistant/conversations/{conversation_id}/confirmations`

**Summary:** Get Confirmations  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** List the caller's pending confirmations, lazily expiring stale ones.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `conversation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | PendingConfirmationOut[] | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/complaints/{public_id}`

**Summary:** Read Complaint  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** Status, timeline and promises of one of the caller's complaints.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `public_id` | path | yes | string |  |
| `Accept-Language` | header | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ComplaintDetail | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/complaints/{public_id}/confirm`

**Summary:** Confirm Resolution  
**Access:** citizen  
**Permission:** `CONFIRM_RESOLUTION`  
**Description:** Tell us whether the problem was fixed. A dispute reopens and escalates.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `public_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`ConfirmIn`](#confirmin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `fixed` | boolean | yes |  |  |
| `comment` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ConfirmOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/complaints/{public_id}/evidence`

**Summary:** Upload evidence image and run quality checks  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** Validate one uploaded evidence photo.  Deterministic checks only.

Returns the quality verdict, any flags, and the SHA-256 of the file.  The
image bytes and EXIF are never logged or included in the response.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `public_id` | path | yes | string |  |

**Request body** (`multipart/form-data`, required)

Schema: [`Body_upload_evidence_v1_complaints__public_id__evidence_post`](#body_upload_evidence_v1_complaints__public_id__evidence_post)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `upload` | string | yes |  | format: binary |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/complaints/{public_id}/messages`

**Summary:** Add Message  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** Add information to an open complaint. Moves awaiting_info back to in_progress.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `public_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`MessageIn`](#messagein)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `note` | string | yes |  | Information for the department. No names or addresses.; maxLength: 1500 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | MessageOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/intake/sessions`

**Summary:** Start Intake  
**Access:** Public OR citizen (optional auth)  

**Request body** (`application/json`, required)

Schema: [`StartIn`](#startin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `language` | enum(`en`, `mr`, `hi`) | no | en | enum: `en`, `mr`, `hi` |
| `filed_for_other` | boolean | no | False |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 201 | StartOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/intake/sessions/{session_id}`

**Summary:** Resume Intake  
**Access:** Public OR citizen (session owner / token)  
**Description:** Resume a draft for its signed-in owner or with the matching anonymous token.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `session_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DraftOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `PATCH /v1/intake/sessions/{session_id}`

**Summary:** Edit Intake  
**Access:** Public OR citizen (session owner / token)  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `session_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`DraftFields`](#draftfields)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `description` | string \| null | no |  |  |
| `category_id` | string \| null | no |  |  |
| `taluka` | string \| null | no |  |  |
| `locality` | string \| null | no |  |  |
| `started_on` | string \| null | no |  |  |
| `affected_count` | integer \| null | no |  |  |
| `answers` | object \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DraftOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/me/complaints`

**Summary:** List My Complaints  
**Access:** citizen  
**Permission:** `READ_OWN_COMPLAINTS`  
**Description:** The caller's own complaints, newest first, with a stable cursor.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `status_filter` | query | no | enum(`open`, `closed`, `all`) |  |
| `limit` | query | no | integer |  |
| `cursor` | query | no | string \| null |  |
| `Accept-Language` | header | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | MyComplaintsOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

## Admin endpoints

### `GET /v1/admin/audit`

**Summary:** List Audit  
**Access:** admin  
**Permission:** `READ_AUDIT`  
**Description:** Safe audit projection: reason is never returned and detail is filtered.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `actor_id` | query | no | string \| null |  |
| `actor` | query | no | string \| null |  |
| `actor_type` | query | no | enum(`admin`, `officer`, `system`, `agent`, `citizen`) \| null |  |
| `action` | query | no | string \| null |  |
| `complaint_id` | query | no | string \| null |  |
| `complaint` | query | no | string \| null |  |
| `date_from` | query | no | string \| null |  |
| `date_to` | query | no | string \| null |  |
| `limit` | query | no | integer |  |
| `cursor` | query | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | AuditListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/audit/verify`

**Summary:** Verify Audit  
**Access:** admin  
**Permission:** `READ_AUDIT`  
**Description:** Verify every audit chain (system chain and each complaint chain).

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | AuditVerifyOut | Successful Response |

---

### `GET /v1/admin/autonomy`

**Summary:** List Autonomy  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | AutonomyOut[] | Successful Response |

---

### `PATCH /v1/admin/autonomy`

**Summary:** Change Autonomy  
**Access:** admin  
**Permission:** `CHANGE_AUTONOMY`  

**Request body** (`application/json`, required)

Schema: [`AutonomyChangeIn`](#autonomychangein)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `department_id` | string | yes |  | maxLength: 64 |
| `category_id` | string | yes |  | maxLength: 64 |
| `level` | integer | yes |  | min: 0.0; max: 2.0 |
| `reason` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | AutonomyOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/cache/purge`

**Summary:** Purge Caches  
**Access:** admin  
**Permission:** `WRITE_REFERENCE`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `scope` | query | no | string \| null |  |

**Request body** (`application/json`, optional)

Schema: `CachePurgeIn | null`

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | CachePurgeOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/demo/clock`

**Summary:** Get Clock  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ClockOut | Successful Response |

---

### `POST /v1/admin/demo/clock/advance`

**Summary:** Advance Clock  
**Access:** admin  
**Permission:** `CHANGE_AUTONOMY`  

**Request body** (`application/json`, required)

Schema: [`AdvanceIn`](#advancein)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `days` | integer | no | 0 | min: 0.0; max: 365.0 |
| `hours` | integer | no | 0 | min: 0.0; max: 8760.0 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ClockOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/demo/clock/reset`

**Summary:** Reset Clock  
**Access:** admin  
**Permission:** `CHANGE_AUTONOMY`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ClockOut | Successful Response |

---

### `GET /v1/admin/departments`

**Summary:** List Departments  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DepartmentOut[] | Successful Response |

---

### `PUT /v1/admin/departments`

**Summary:** Upsert Departments  
**Access:** admin  
**Permission:** `WRITE_REFERENCE`  

**Request body** (`application/json`, required)

Schema: `DepartmentIn | DepartmentIn[] | DepartmentBatch`

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DepartmentOut \| DepartmentListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/equity`

**Summary:** Equity Report  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | EquityOut | Successful Response |

---

### `GET /v1/admin/escalation_assignments`

**Summary:** List Escalation Assignments  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `department_id` | query | no | string \| null |  |
| `level` | query | no | integer \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | AssignmentOut[] | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `PUT /v1/admin/escalation_assignments/{department_id}/{level}`

**Summary:** Set Escalation Assignment  
**Access:** admin  
**Permission:** `MANAGE_STAFF`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `department_id` | path | yes | string |  |
| `level` | path | yes | integer |  |

**Request body** (`application/json`, required)

Schema: [`AssignmentIn`](#assignmentin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `staff_id` | string | yes |  | maxLength: 128 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | AssignmentOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/eval/runs`

**Summary:** List Eval Runs  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `limit` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | EvalRunOut[] | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/eval/runs`

**Summary:** Create Eval Run  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Request body** (`application/json`, optional)

Schema: `EvalRunIn | null`

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 202 | EvalRunOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/eval/runs/{run_id}`

**Summary:** Get Eval Run  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `run_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | EvalRunOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/ingest/{kind}`

**Summary:** Upload Csv  
**Access:** admin  
**Permission:** `WRITE_REFERENCE`  
**Description:** Validate and load a CSV for categories, departments or historical complaints.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `kind` | path | yes | IngestKind |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 202 | IngestOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/knowledge/documents`

**Summary:** List Documents  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `state` | query | no | string \| null |  |
| `limit` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DocumentOut[] | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/knowledge/documents`

**Summary:** Upload Document  
**Access:** admin  
**Permission:** `WRITE_REFERENCE`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 202 | UploadOut | Successful Response |

---

### `DELETE /v1/admin/knowledge/documents/{document_id}`

**Summary:** Delete Document Endpoint  
**Access:** admin  
**Permission:** `WRITE_REFERENCE`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `document_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | app__api__admin_knowledge__DeleteOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/knowledge/documents/{document_id}`

**Summary:** Get Document  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `document_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DocumentStatusOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/knowledge/jobs`

**Summary:** List Jobs  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `state` | query | no | string \| null |  |
| `limit` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | JobOut[] | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/knowledge/reindex`

**Summary:** Reindex Documents  
**Access:** admin  
**Permission:** `WRITE_REFERENCE`  

**Request body** (`application/json`, required)

Schema: [`ReindexIn`](#reindexin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `document_id` | string \| null | no |  |  |
| `all` | boolean | no | False |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ReindexOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/policy/apply`

**Summary:** Apply Policy  
**Access:** admin  
**Permission:** `WRITE_REFERENCE`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | any | Successful Response |

---

### `GET /v1/admin/policy/versions`

**Summary:** List Policy Versions  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | PolicyVersionOut[] | Successful Response |

---

### `GET /v1/admin/policy/versions/{version_id}`

**Summary:** Get Policy Version  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `version_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | PolicyVersionDetailOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/promises`

**Summary:** List Admin Promises  
**Access:** admin  
**Permission:** `READ_AUDIT`  
**Description:** Promise ledger entries, optionally filtered (e.g. broken only). Masked text only.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `broken` | query | no | boolean |  |
| `status` | query | no | string \| null |  |
| `complaint_id` | query | no | string \| null |  |
| `kind` | query | no | string \| null |  |
| `limit` | query | no | integer |  |
| `offset` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | AdminPromiseListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/staff`

**Summary:** List Staff  
**Access:** admin  
**Permission:** `MANAGE_STAFF`  
**Description:** List staff with SQL-side filters and stable cursor pagination.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `role` | query | no | enum(`officer`, `admin`) \| null |  |
| `department` | query | no | string \| null |  |
| `active` | query | no | boolean \| null |  |
| `limit` | query | no | integer |  |
| `cursor` | query | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | StaffListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/staff/invitations`

**Summary:** List Invitations  
**Access:** admin  
**Permission:** `MANAGE_STAFF`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `limit` | query | no | integer |  |
| `cursor` | query | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | InvitationPage | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/staff/invitations`

**Summary:** Invite  
**Access:** admin  
**Permission:** `MANAGE_STAFF`  

**Request body** (`application/json`, required)

Schema: [`InviteIn`](#invitein)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `email` | string | yes |  | maxLength: 254 |
| `role` | enum(`officer`, `admin`) | yes |  | enum: `officer`, `admin` |
| `department_id` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 201 | InviteOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/staff/role-requests`

**Summary:** List Role Requests  
**Access:** admin  
**Permission:** `MANAGE_STAFF`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `status` | query | no | enum(`pending`, `approved`, `denied`, `expired`) \| null |  |
| `limit` | query | no | integer |  |
| `cursor` | query | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | RoleRequestListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/admin/staff/role-requests/{request_id}/approve`

**Summary:** Approve Role Request  
**Access:** admin  
**Permission:** `MANAGE_STAFF`  
**Description:** Second-admin approval of a pending admin grant/removal (step up required).

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `request_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | StaffOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `PATCH /v1/admin/staff/{staff_id}`

**Summary:** Update Staff  
**Access:** admin  
**Permission:** `MANAGE_STAFF`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `staff_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`StaffPatch`](#staffpatch)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `is_triage` | boolean \| null | no |  |  |
| `role` | enum(`officer`, `admin`) \| null | no |  |  |
| `department_ids` | string[] \| null | no |  |  |
| `active` | boolean \| null | no |  |  |
| `can_reveal_sealed` | boolean \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | StaffOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/traces/{trace_id}`

**Summary:** Get Trace  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `trace_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | TraceOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/admin/usage`

**Summary:** Usage Report  
**Access:** admin  
**Permission:** `READ_AUDIT`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `days` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | UsageOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/auth/step_up`

**Summary:** Step Up  
**Access:** Any signed-in staff (officer/admin)  

**Request body** (`application/json`, required)

Schema: [`StepUp`](#stepup)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string \| null | no |  |  |
| `code` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ChallengeOut \| SessionOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/assistant/tools/{tool_name}`

**Summary:** Call Staff Tool  
**Access:** officer, admin  
**Permission:** `STAFF_ASSISTANT`  
**Description:** Run one staff tool for the signed-in officer/admin within their scope.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `tool_name` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`ToolCallIn`](#toolcallin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `arguments` | object | no | {} |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/clusters`

**Summary:** Get Clusters  
**Access:** officer, admin, service  
**Permission:** `READ_DEPARTMENT_COMPLAINTS`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `status` | query | no | string |  |
| `limit` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ClusterListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/clusters/{cluster_id}`

**Summary:** Get Cluster  
**Access:** officer, admin, service  
**Permission:** `READ_DEPARTMENT_COMPLAINTS`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `cluster_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ClusterDetailOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/clusters/{cluster_id}/actions`

**Summary:** Post Cluster Action  
**Access:** officer, admin  
**Permission:** `CLUSTER_ACTIONS`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `cluster_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`ClusterActionIn`](#clusteractionin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `action` | string | yes |  |  |
| `complaint_ids` | string[] | no |  |  |
| `staff_id` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ClusterActionOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/complaints`

**Summary:** List Staff Complaints  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  
**Description:** Department-scoped staff complaint list with masked text and current risk only.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `status` | query | no | string \| null |  |
| `limit` | query | no | integer |  |
| `offset` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | StaffComplaintListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/complaints/{complaint_id}`

**Summary:** Get Staff Complaint  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  
**Description:** Department-scoped staff detail. Sealed text is never returned.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | StaffComplaintDetailOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/complaints/{complaint_id}/evidence`

**Summary:** Officer evidence lists: matched, suspicious, uncertain  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  
**Description:** Read-only view for an officer.  Nothing is closed or reopened.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/complaints/{complaint_id}/evidence/compare`

**Summary:** Compare before/after evidence images  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  
**Description:** Compare two evidence photos with the deterministic checks and store them.

A NEEDS_REVIEW verdict opens one review item; complaint status is never
changed here.  No model is called.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Request body** (`multipart/form-data`, required)

Schema: [`Body_compare_evidence_endpoint_v1_staff_complaints__complaint_id__evidence_compare_post`](#body_compare_evidence_endpoint_v1_staff_complaints__complaint_id__evidence_compare_post)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `before` | string | yes |  | Before evidence image; format: binary |
| `after` | string | yes |  | After evidence image; format: binary |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/complaints/{complaint_id}/reply`

**Summary:** Reply To Citizen  
**Access:** officer, admin  
**Permission:** `REPLY_TO_CITIZEN`  
**Description:** Send a masked reply to the citizen and queue one discreet/localized notice.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`ReplyIn`](#replyin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `message` | string | yes |  | maxLength: 2000 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ReplyOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/complaints/{complaint_id}/reveal`

**Summary:** Reveal Complaint  
**Access:** officer, admin  
**Permission:** `REQUEST_REVEAL`  
**Description:** Open sealed text for 15 minutes after a written reason. Identity needs approval.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`RevealIn`](#revealin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `reason` | string | yes |  | Why this was decided. Must not contain names or addresses.; maxLength: 500 |
| `identity` | boolean | no | False | Ask to reveal the private handle. Needs a second admin approval. |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | RevealOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/complaints/{complaint_id}/tasks`

**Summary:** List Complaint Tasks  
**Access:** officer, admin  
**Description:** List tasks with dependencies, status, owner, due date and blockers.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object[] | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/complaints/{complaint_id}/tasks`

**Summary:** Create Complaint Task  
**Access:** officer, admin  
**Description:** Create one manual task for a complaint with validated dependencies.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`TaskCreateIn`](#taskcreatein)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `title` | string | yes |  | maxLength: 500 |
| `department_id` | string | yes |  | maxLength: 128 |
| `owner_staff_id` | string \| null | no |  |  |
| `due_at` | string \| null | no |  |  |
| `depends_on_task_ids` | string[] \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/complaints/{complaint_id}/transition`

**Summary:** Transition Complaint  
**Access:** officer, admin, service  
**Permission:** `TRANSITION_STATUS`  
**Description:** Change status through the guard table. Officers are limited to their departments.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`TransitionIn`](#transitionin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `to_status` | Status | yes |  |  |
| `reason` | string \| null | no |  |  |
| `resolution_note` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | TransitionOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/evidence/{evidence_id}/decision`

**Summary:** Officer accepts or rejects one evidence item  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  
**Description:** A person decides.  The verdict itself is never rewritten.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `evidence_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`EvidenceDecisionIn`](#evidencedecisionin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `decision` | enum(`accepted`, `rejected`) | yes |  | enum: `accepted`, `rejected` |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/hotspots/proposals`

**Summary:** Get Hotspot Proposals  
**Access:** officer, admin, service  
**Permission:** `READ_DEPARTMENT_COMPLAINTS`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `status` | query | no | string \| null |  |
| `taluka` | query | no | string \| null |  |
| `limit` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | HotspotListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/hotspots/proposals/{proposal_id}/decision`

**Summary:** Post Hotspot Decision  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `proposal_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`HotspotDecisionIn`](#hotspotdecisionin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `decision` | string | yes |  |  |
| `reason` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | HotspotDecisionOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/review_queue`

**Summary:** List Reviews  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  
**Description:** Everything still flagged for review, decided or not, until it is assigned.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `unclassified` | query | no | boolean |  |
| `limit` | query | no | integer |  |
| `cursor` | query | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | QueueOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/review_queue/{review_id}/decision`

**Summary:** Decide Review  
**Access:** officer, admin  
**Permission:** `REVIEW_DECISIONS`  
**Description:** Decide a review item, then assign. Everything commits together or not at all.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `review_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`DecisionIn`](#decisionin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `decision` | enum(`approve`, `override`) | yes |  | enum: `approve`, `override` |
| `reason` | string | yes |  | Why this was decided. Must not contain names or addresses.; maxLength: 500 |
| `changes` | Changes \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DecisionOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/sealed-access/{access_id}/approve`

**Summary:** Approve Identity Reveal  
**Access:** officer, admin  
**Permission:** `REQUEST_REVEAL`  
**Description:** Second-admin approval for an identity reveal request (step up required).

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `access_id` | path | yes | string |  |

**Request body** (`application/json`, optional)

Schema: `ApproveIn | null`

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | RevealOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/search/categories`

**Summary:** Staff Search Categories  
**Access:** officer, admin, service  
**Permission:** `READ_DEPARTMENT_COMPLAINTS`  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `q` | query | yes | string |  |
| `language` | query | no | enum(`en`, `mr`, `hi`) \| null |  |
| `limit` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | CategoryAliasOut[] | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/search/complaints`

**Summary:** Staff Search Complaints  
**Access:** officer, admin, service  
**Permission:** `READ_DEPARTMENT_COMPLAINTS`  
**Description:** Structured filters first, then hybrid masked-text search inside department scope.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `q` | query | no | string \| null |  |
| `status` | query | no | string \| null |  |
| `category_id` | query | no | string \| null |  |
| `department_id` | query | no | string \| null |  |
| `taluka` | query | no | string \| null |  |
| `locality` | query | no | string \| null |  |
| `from` | query | no | string \| null |  |
| `to` | query | no | string \| null |  |
| `limit` | query | no | integer |  |
| `cursor` | query | no | string \| null |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ComplaintSearchOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `GET /v1/staff/search/similar`

**Summary:** Staff Similar Complaints  
**Access:** officer, admin, service  
**Permission:** `READ_DEPARTMENT_COMPLAINTS`  
**Description:** Duplicate/similar complaint lookup. Masked snippets only; sealed items omit text.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `complaint_id` | query | no | string \| null |  |
| `q` | query | no | string \| null |  |
| `scope` | query | no | enum(`duplicates_open`, `precedents_resolved`) |  |
| `limit` | query | no | integer |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | SimilarOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/tasks/{task_id}/progress`

**Summary:** Update Progress  
**Access:** officer, admin  
**Description:** Update status/note; the note is masked and hashed, never stored raw.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `task_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`TaskProgressIn`](#taskprogressin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `status` | enum(`in_progress`, `done`) \| null | no |  |  |
| `note` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/staff/tasks/{task_id}/transfer`

**Summary:** Transfer  
**Access:** officer, admin  
**Description:** Transfer a task; the A6 loop rule blocks A->B->A without progress.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `task_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`TaskTransferIn`](#tasktransferin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `to_department_id` | string | yes |  | maxLength: 128 |
| `to_staff_id` | string \| null | no |  |  |
| `reason` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | object | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

## Other endpoints

### `GET /v1/admin/categories`

**Summary:** List Categories  
**Access:** Admin  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | CategoryOut[] | Successful Response |

---

### `PUT /v1/admin/categories`

**Summary:** Upsert Categories  
**Access:** Admin  
**Permission:** `WRITE_REFERENCE`  

**Request body** (`application/json`, required)

Schema: `CategoryIn | CategoryIn[] | CategoryBatch`

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | CategoryOut \| CategoryListOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

### `POST /v1/auth/logout`

**Summary:** Logout  
**Access:** Any signed-in user  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 204 | no body | Successful Response |

---

### `GET /v1/auth/me`

**Summary:** Me  
**Access:** Any signed-in user  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | MeOut | Successful Response |

---

### `DELETE /v1/auth/sessions`

**Summary:** Revoke Other Sessions  
**Access:** Citizen only  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 204 | no body | Successful Response |

---

### `GET /v1/auth/sessions`

**Summary:** List Sessions  
**Access:** Citizen only  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | SessionInfo[] | Successful Response |

---

### `POST /v1/intake/sessions/{session_id}/submit`

**Summary:** Submit Intake  
**Access:** Citizen only  

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `session_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`SubmitIn`](#submitin)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `discreet_messages` | boolean | no | True |  |
| `filed_for_other` | boolean | no | False |  |
| `consent_confirmed` | boolean | no | False |  |
| `email` | string \| null | no |  |  |
| `client_submission_id` | string \| null | no |  |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | SubmitOut | Successful Response |
| 422 | Validation error (FastAPI / problem details) |  |

---

## 4. Schemas

Field tables for every named schema referenced above.

### `AcceptInvitation`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `token` | string | yes |  | maxLength: 100 |

### `AdminPromiseItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `promise_id` | string | yes |  |  |
| `complaint_id` | string | yes |  |  |
| `public_id` | string \| null | yes |  |  |
| `seq` | integer | yes |  |  |
| `kind` | string | yes |  |  |
| `text_masked` | string | yes |  |  |
| `status` | string | yes |  |  |
| `due_at` | string | yes |  | format: date-time |
| `resolved_at` | string \| null | yes |  |  |
| `superseded_by` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |

### `AdminPromiseListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | AdminPromiseItem[] | yes |  |  |
| `limit` | integer | yes |  |  |
| `offset` | integer | yes |  |  |

### `AdvanceIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `days` | integer | no | 0 | min: 0.0; max: 365.0 |
| `hours` | integer | no | 0 | min: 0.0; max: 8760.0 |

### `ApproveIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `reason` | string \| null | no |  |  |

### `AssignmentIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `staff_id` | string | yes |  | maxLength: 128 |

### `AssignmentOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `department_id` | string | yes |  |  |
| `level` | integer | yes |  |  |
| `staff_id` | string | yes |  |  |

### `AuditEntryOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `event_id` | integer | yes |  |  |
| `complaint_id` | string \| null | yes |  |  |
| `public_id` | string \| null | yes |  |  |
| `actor_type` | string | yes |  |  |
| `actor_id` | string \| null | yes |  |  |
| `action` | string | yes |  |  |
| `from_status` | string \| null | yes |  |  |
| `to_status` | string \| null | yes |  |  |
| `detail` | object \| null | yes |  |  |
| `trace_id` | string \| null | yes |  |  |
| `policy_rule` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `prev_hash` | string | yes |  |  |
| `hash` | string | yes |  |  |

### `AuditListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | AuditEntryOut[] | yes |  |  |
| `next_cursor` | string \| null | yes |  |  |

### `AuditVerifyOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `intact` | boolean | yes |  |  |
| `chains_checked` | integer | yes |  |  |
| `events_checked` | integer | yes |  |  |
| `broken_chains` | BrokenChainOut[] | yes |  |  |

### `AutonomyChangeIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `department_id` | string | yes |  | maxLength: 64 |
| `category_id` | string | yes |  | maxLength: 64 |
| `level` | integer | yes |  | min: 0.0; max: 2.0 |
| `reason` | string \| null | no |  |  |

### `AutonomyOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `policy_version_id` | string | yes |  |  |
| `department_id` | string | yes |  |  |
| `category_id` | string | yes |  |  |
| `level` | integer | yes |  |  |
| `ceiling` | integer | yes |  |  |
| `rule_id` | string | yes |  |  |
| `updated_by` | string \| null | yes |  |  |
| `updated_at` | string | yes |  | format: date-time |

### `Body_compare_evidence_endpoint_v1_staff_complaints__complaint_id__evidence_compare_post`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `before` | string | yes |  | Before evidence image; format: binary |
| `after` | string | yes |  | After evidence image; format: binary |

### `Body_upload_evidence_v1_complaints__public_id__evidence_post`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `upload` | string | yes |  | format: binary |

### `BrokenChainOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `complaint_id` | string \| null | yes |  |  |
| `event_id` | integer | yes |  |  |
| `code` | string | yes |  |  |

### `BudgetOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `mode` | string | yes |  |  |
| `global_tokens_used` | integer | yes |  |  |
| `global_tokens_used_today` | integer | yes |  |  |
| `global_token_cap` | integer | yes |  |  |
| `economy_percent` | integer | yes |  |  |
| `essential_percent` | integer | yes |  |  |
| `citizen_daily_limit` | integer | yes |  |  |
| `staff_daily_limit` | integer | yes |  |  |

### `CachePurgeIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `target` | enum(`all`, `both`, `semantic`, `retrieval`, `semantic_cache`, `retrieval_cache`) | no | all | enum: `all`, `both`, `semantic`, `retrieval`, `semantic_cache`, `retrieval_cache` |

### `CachePurgeOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `target` | string | yes |  |  |
| `deleted` | integer | yes |  |  |
| `purged` | integer | yes |  |  |
| `count` | integer | yes |  |  |

### `CategoryAliasOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `category_id` | string | yes |  |  |
| `alias` | string | yes |  |  |
| `language` | string | yes |  |  |
| `score` | number | yes |  |  |

### `CategoryBatch`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | CategoryIn[] | yes |  |  |

### `CategoryIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `category_id` | string | yes |  | maxLength: 64 |
| `category` | string | yes |  | maxLength: 200 |
| `subcategory` | string \| null | no |  |  |
| `responsible_department_id` | string | yes |  | maxLength: 64 |
| `default_assignee` | string \| null | no |  |  |
| `sla_days` | integer | yes |  | min: 1.0; max: 365.0 |
| `sensitive` | boolean | no | False |  |
| `identity_hiding` | boolean | no | False |  |
| `priority` | string \| null | no |  |  |
| `auto_resolution_allowed` | boolean | no | False |  |

### `CategoryListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | CategoryOut[] | yes |  |  |
| `created` | integer | yes |  |  |
| `updated` | integer | yes |  |  |

### `CategoryOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `category_id` | string | yes |  |  |
| `category` | string | yes |  |  |
| `subcategory` | string \| null | yes |  |  |
| `responsible_department_id` | string | yes |  |  |
| `default_assignee` | string \| null | yes |  |  |
| `sla_days` | integer | yes |  |  |
| `sensitive` | boolean | yes |  |  |
| `identity_hiding` | boolean | yes |  |  |
| `priority` | string \| null | yes |  |  |
| `auto_resolution_allowed` | boolean | yes |  |  |

### `ChallengeOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string | yes |  |  |
| `expires_in` | integer | yes |  |  |

### `Changes`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `category_id` | string \| null | no |  |  |
| `sensitive` | boolean \| null | no |  |  |
| `identity_hiding` | boolean \| null | no |  |  |

### `ChatIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `conversation_id` | string \| null | no |  |  |
| `message` | string | yes |  | maxLength: 16000 |

### `ChatOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `conversation_id` | string | yes |  |  |
| `reply` | string | yes |  |  |
| `state` | string | yes |  |  |
| `tool_calls` | ToolCallSummaryOut[] | yes |  |  |
| `ai_generated` | boolean | no | True |  |
| `confirmation_id` | string \| null | no |  |  |
| `summary_text` | string \| null | no |  |  |
| `language` | string | no | en |  |
| `spoken_text` | string \| null | no |  |  |
| `nav_hint` | string \| null | no |  |  |
| `citations` | string[] | no |  |  |

### `CitizenRequest`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `phone` | string | yes |  |  |
| `purpose` | enum(`file`, `track`, `signin`) | yes |  | enum: `file`, `track`, `signin` |

### `CitizenVerify`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string | yes |  | maxLength: 26 |
| `phone` | string | yes |  |  |
| `code` | string | yes |  |  |
| `remember` | boolean | no | False |  |

### `ClockOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `now` | string | yes |  | format: date-time |
| `offset_seconds` | integer | yes |  |  |

### `ClusterActionIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `action` | string | yes |  |  |
| `complaint_ids` | string[] | no |  |  |
| `staff_id` | string \| null | no |  |  |

### `ClusterActionOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `cluster_id` | string | yes |  |  |
| `action` | string | yes |  |  |
| `status` | string | yes |  |  |
| `member_count` | integer | yes |  |  |
| `outcome` | string | yes |  |  |
| `rule_id` | string | yes |  |  |
| `applied` | boolean | yes |  |  |
| `review_id` | string \| null | no |  |  |

### `ClusterDetailOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `cluster_id` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `category_label` | string \| null | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `status` | string | yes |  |  |
| `size` | integer | yes |  |  |
| `sealed` | boolean | yes |  |  |
| `first_seen_at` | string | yes |  | format: date-time |
| `last_seen_at` | string | yes |  | format: date-time |
| `age_hours` | integer | yes |  |  |
| `shared_summary` | string \| null | yes |  |  |
| `risk_level` | string \| null | no |  |  |
| `risk_score` | number \| null | no |  |  |
| `root_cause_review_flagged` | boolean | no | False |  |
| `members` | ClusterMemberOut[] | yes |  |  |

### `ClusterItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `cluster_id` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `category_label` | string \| null | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `status` | string | yes |  |  |
| `size` | integer | yes |  |  |
| `sealed` | boolean | yes |  |  |
| `first_seen_at` | string | yes |  | format: date-time |
| `last_seen_at` | string | yes |  | format: date-time |
| `age_hours` | integer | yes |  |  |
| `risk_level` | string \| null | no |  |  |
| `risk_score` | number \| null | no |  |  |
| `root_cause_review_flagged` | boolean | no | False |  |

### `ClusterListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | ClusterItem[] | yes |  |  |
| `next_cursor` | string \| null | no |  |  |

### `ClusterMemberOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `filed_at` | string | yes |  | format: date-time |
| `sensitive` | boolean | yes |  |  |
| `sealed` | boolean | yes |  |  |
| `masked_snippet` | string \| null | yes |  |  |

### `ComplaintDetail`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `status_label` | string | yes |  |  |
| `category_label` | string \| null | yes |  |  |
| `department_name` | string \| null | yes |  |  |
| `filed_at` | string | yes |  | format: date-time |
| `last_update_at` | string | yes |  | format: date-time |
| `sla_due_at` | string \| null | yes |  |  |
| `assigned` | boolean | yes |  |  |
| `promises` | PromiseView[] | yes |  |  |
| `timeline` | TimelineItem[] | yes |  |  |
| `sealed` | boolean | yes |  |  |
| `escalation_level` | integer | yes |  |  |
| `escalation_due_at` | string \| null | yes |  |  |
| `human_intervention_required` | boolean | yes |  |  |

### `ComplaintSearchItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `category_label` | string \| null | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `locality` | string \| null | yes |  |  |
| `taluka` | string \| null | yes |  |  |
| `filed_at` | string | yes |  | format: date-time |
| `language` | string | yes |  |  |
| `sensitive` | boolean | yes |  |  |
| `masked_snippet` | string \| null | yes |  |  |
| `risk_level` | string \| null | no |  |  |
| `risk_score` | number \| null | no |  |  |

### `ComplaintSearchOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | ComplaintSearchItem[] | yes |  |  |
| `next_cursor` | string \| null | yes |  |  |

### `ConfirmIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `fixed` | boolean | yes |  |  |
| `comment` | string \| null | no |  |  |

### `ConfirmOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `new_status` | string | yes |  |  |
| `escalated` | boolean | yes |  |  |

### `ConfirmationCancelOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `confirmation_id` | string | yes |  |  |
| `status` | string | yes |  |  |

### `ConfirmationResultOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `confirmation_id` | string | yes |  |  |
| `tool_name` | string | yes |  |  |
| `status` | string | yes |  |  |
| `result` | object | yes |  |  |

### `ConversationOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `id` | string | yes |  |  |
| `state` | string | yes |  |  |
| `language` | string | yes |  |  |
| `summary_text` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `updated_at` | string | yes |  | format: date-time |
| `closed_at` | string \| null | yes |  |  |
| `turns` | TurnOut[] | yes |  |  |
| `tool_calls` | ToolCallOut[] | yes |  |  |

### `DecisionIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `decision` | enum(`approve`, `override`) | yes |  | enum: `approve`, `override` |
| `reason` | string | yes |  | Why this was decided. Must not contain names or addresses.; maxLength: 500 |
| `changes` | Changes \| null | no |  |  |

### `DecisionOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `review_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `graph_resumed` | boolean | yes |  |  |

### `DepartmentBatch`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | DepartmentIn[] | yes |  |  |

### `DepartmentIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `department_id` | string | yes |  | maxLength: 64 |
| `name` | string | yes |  | maxLength: 200 |
| `jurisdiction_type` | string \| null | no |  |  |
| `jurisdiction_mapping` | string \| null | no |  |  |
| `contact_channel` | string \| null | no |  |  |
| `webhook_id` | string \| null | no |  |  |
| `active` | boolean | no | True |  |
| `service_scope` | string \| null | no |  |  |
| `contact_email_demo` | string \| null | no |  |  |

### `DepartmentListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | DepartmentOut[] | yes |  |  |
| `created` | integer | yes |  |  |
| `updated` | integer | yes |  |  |

### `DepartmentOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `department_id` | string | yes |  |  |
| `name` | string | yes |  |  |
| `jurisdiction_type` | string \| null | yes |  |  |
| `jurisdiction_mapping` | string \| null | yes |  |  |
| `contact_channel` | string \| null | yes |  |  |
| `webhook_id` | string \| null | yes |  |  |
| `active` | boolean | yes |  |  |
| `service_scope` | string \| null | yes |  |  |
| `contact_email_demo` | string \| null | yes |  |  |

### `DocumentOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `id` | string | yes |  |  |
| `document_key` | string | yes |  |  |
| `title` | string | yes |  |  |
| `doc_type` | string | yes |  |  |
| `language` | string | yes |  |  |
| `acl` | string | yes |  |  |
| `version` | integer | yes |  |  |
| `state` | string | yes |  |  |
| `sha256` | string | yes |  |  |
| `source` | string | yes |  |  |
| `size_bytes` | integer | yes |  |  |
| `parser_version` | string \| null | yes |  |  |
| `chunker_version` | string \| null | yes |  |  |
| `embedding_model` | string \| null | yes |  |  |
| `embedding_dim` | integer \| null | yes |  |  |
| `uploaded_by` | string \| null | yes |  |  |
| `error_code` | string \| null | yes |  |  |
| `superseded_by` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `updated_at` | string | yes |  | format: date-time |
| `indexed_at` | string \| null | yes |  |  |

### `DocumentStatusOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `id` | string | yes |  |  |
| `document_key` | string | yes |  |  |
| `title` | string | yes |  |  |
| `doc_type` | string | yes |  |  |
| `language` | string | yes |  |  |
| `acl` | string | yes |  |  |
| `version` | integer | yes |  |  |
| `state` | string | yes |  |  |
| `sha256` | string | yes |  |  |
| `source` | string | yes |  |  |
| `size_bytes` | integer | yes |  |  |
| `parser_version` | string \| null | yes |  |  |
| `chunker_version` | string \| null | yes |  |  |
| `embedding_model` | string \| null | yes |  |  |
| `embedding_dim` | integer \| null | yes |  |  |
| `uploaded_by` | string \| null | yes |  |  |
| `error_code` | string \| null | yes |  |  |
| `superseded_by` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `updated_at` | string | yes |  | format: date-time |
| `indexed_at` | string \| null | yes |  |  |
| `latest_job` | JobOut \| null | yes |  |  |

### `DraftFields`

What a client may set. Omitted or null fields are left as they are.

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `description` | string \| null | no |  |  |
| `category_id` | string \| null | no |  |  |
| `taluka` | string \| null | no |  |  |
| `locality` | string \| null | no |  |  |
| `started_on` | string \| null | no |  |  |
| `affected_count` | integer \| null | no |  |  |
| `answers` | object \| null | no |  |  |

### `DraftOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `draft` | object | yes |  |  |
| `required_fields` | object[] | yes |  |  |
| `answers` | object | yes |  |  |
| `missing_required` | string[] | yes |  |  |
| `invalid_fields` | string[] | yes |  |  |
| `next_question_key` | string \| null | yes |  |  |
| `evidence_mode` | string \| null | yes |  |  |

### `EquityBucket`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `language` | string \| null | no |  |  |
| `input_mode` | string \| null | no |  |  |
| `locality` | string \| null | no |  |  |
| `total` | integer | yes |  |  |
| `resolved` | integer | yes |  |  |
| `resolution_rate` | number | yes |  |  |
| `avg_resolution_hours` | number \| null | no |  |  |
| `eval_cases` | integer | no | 0 |  |
| `eval_correct` | integer | no | 0 |  |
| `eval_accuracy` | number \| null | no |  |  |

### `EquityOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `total_complaints` | integer | yes |  |  |
| `resolved_complaints` | integer | yes |  |  |
| `resolution_rate` | number | yes |  |  |
| `by_language` | EquityBucket[] | yes |  |  |
| `by_input_mode` | EquityBucket[] | yes |  |  |
| `by_locality` | EquityBucket[] | yes |  |  |
| `eval` | EvalAccuracyOut | yes |  |  |

### `EvalAccuracyOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `cases` | integer | yes |  |  |
| `correct` | integer | yes |  |  |
| `accuracy` | number | yes |  |  |
| `by_language` | object | yes |  |  |

### `EvalResultOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `case_id` | string | yes |  |  |
| `predicted_category_id` | string \| null | yes |  |  |
| `predicted_sensitive` | boolean \| null | yes |  |  |
| `correct` | boolean | yes |  |  |
| `latency_ms` | integer \| null | yes |  |  |
| `trace_id` | string \| null | yes |  |  |

### `EvalRunIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `tag` | string \| null | no |  |  |
| `limit` | integer \| null | no |  |  |

### `EvalRunOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `run_id` | string | yes |  |  |
| `started_at` | string | yes |  | format: date-time |
| `model` | string \| null | yes |  |  |
| `status` | string | yes |  |  |
| `total_cases` | integer | yes |  |  |
| `completed_cases` | integer | yes |  |  |
| `metrics` | object | yes |  |  |
| `results` | EvalResultOut[] | no |  |  |

### `EvidenceDecisionIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `decision` | enum(`accepted`, `rejected`) | yes |  | enum: `accepted`, `rejected` |

### `HTTPValidationError`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `detail` | ValidationError[] | no |  |  |

### `HotspotDecisionIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `decision` | string | yes |  |  |
| `reason` | string \| null | no |  |  |

### `HotspotDecisionOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `proposal_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `decided_by` | string | yes |  |  |
| `decided_at` | string | yes |  | format: date-time |
| `decision_reason` | string \| null | no |  |  |

### `HotspotListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | HotspotProposalOut[] | yes |  |  |

### `HotspotProposalOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `proposal_id` | string | yes |  |  |
| `category_id` | string | yes |  |  |
| `related_category_ids` | string[] | yes |  |  |
| `taluka` | string | yes |  |  |
| `locality_norm` | string \| null | yes |  |  |
| `incident_ids` | string[] | yes |  |  |
| `case_ids` | string[] | yes |  |  |
| `incident_dates` | string[] | yes |  |  |
| `case_dates` | string[] | yes |  |  |
| `recurrence_count` | integer | yes |  |  |
| `window_days` | integer | yes |  |  |
| `suggestion` | string | yes |  |  |
| `uncertainty` | string | yes |  |  |
| `summary` | string | yes |  |  |
| `status` | string | yes |  |  |
| `data_origin` | string | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `decided_by` | string \| null | no |  |  |
| `decided_at` | string \| null | no |  |  |
| `decision_reason` | string \| null | no |  |  |

### `IngestKind`

Type: `enum(`categories`, `departments`, `history`)`

### `IngestOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `job_id` | string | yes |  |  |
| `status` | string | no | uploaded |  |

### `InvitationOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `invitation_id` | string | yes |  |  |
| `email` | string | yes |  |  |
| `role` | string | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `expires_at` | string | yes |  | format: date-time |
| `accepted_at` | string \| null | yes |  |  |

### `InvitationPage`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | InvitationOut[] | yes |  |  |
| `next_cursor` | string \| null | yes |  |  |

### `InviteIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `email` | string | yes |  | maxLength: 254 |
| `role` | enum(`officer`, `admin`) | yes |  | enum: `officer`, `admin` |
| `department_id` | string \| null | no |  |  |

### `InviteOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `invitation_id` | string | yes |  |  |
| `expires_at` | string | yes |  | format: date-time |

### `JobOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `job_id` | string | yes |  |  |
| `document_id` | string | yes |  |  |
| `kind` | string | yes |  |  |
| `state` | string | yes |  |  |
| `attempts` | integer | yes |  |  |
| `error_code` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `started_at` | string \| null | yes |  |  |
| `finished_at` | string \| null | yes |  |  |

### `KnowledgeSearchOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `passages` | PassageOut[] | yes |  |  |
| `used_dense` | boolean | yes |  |  |
| `used_lexical` | boolean | yes |  |  |
| `index_version` | integer | yes |  |  |
| `evidence_sufficient` | boolean | yes |  |  |

### `LinkedEarlierCaseOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `link_id` | string | yes |  |  |
| `complaint_id` | string | yes |  |  |
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `closed_at` | string \| null | yes |  |  |

### `LocalityOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `taluka` | string | yes |  |  |
| `locality` | string | yes |  |  |

### `MeOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `subject_type` | string | yes |  |  |
| `id` | string | yes |  |  |
| `role` | string | yes |  |  |
| `permissions` | string[] | yes |  |  |
| `department_ids` | string[] | yes |  |  |

### `MessageIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `note` | string | yes |  | Information for the department. No names or addresses.; maxLength: 1500 |

### `MessageOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `event_id` | integer | yes |  |  |

### `MyComplaintItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `status_label` | string | yes |  |  |
| `category_label` | string \| null | yes |  |  |
| `filed_at` | string | yes |  | format: date-time |
| `last_update_at` | string | yes |  | format: date-time |

### `MyComplaintsOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | MyComplaintItem[] | yes |  |  |
| `next_cursor` | string \| null | yes |  |  |

### `PassageOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `text` | string | yes |  |  |
| `source_id` | string | yes |  |  |
| `document_id` | string | yes |  |  |
| `document_title` | string | yes |  |  |
| `section_path` | string \| null | yes |  |  |
| `document_version` | integer | yes |  |  |
| `language` | string | yes |  |  |
| `acl` | string | yes |  |  |
| `score` | number | yes |  |  |

### `PendingConfirmationOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `confirmation_id` | string | yes |  |  |
| `conversation_id` | string | yes |  |  |
| `tool_name` | string | yes |  |  |
| `summary_text` | string | yes |  |  |
| `status` | string | yes |  |  |
| `expires_at` | string | yes |  | format: date-time |

### `PolicyVersionDetailOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `id` | string | yes |  |  |
| `version` | integer | yes |  |  |
| `status` | string | yes |  |  |
| `content_hash` | string | yes |  |  |
| `activated_by` | string \| null | yes |  |  |
| `activated_at` | string \| null | yes |  |  |
| `error_count` | integer | yes |  |  |
| `errors_json` | object[] \| null | yes |  |  |
| `snapshot_summary` | SnapshotSummary | yes |  |  |
| `snapshot` | SnapshotSummary | yes |  |  |

### `PolicyVersionOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `id` | string | yes |  |  |
| `version` | integer | yes |  |  |
| `status` | string | yes |  |  |
| `content_hash` | string | yes |  |  |
| `activated_by` | string \| null | yes |  |  |
| `activated_at` | string \| null | yes |  |  |
| `error_count` | integer | yes |  |  |

### `PromiseOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `kind` | string | yes |  |  |
| `text` | string | yes |  |  |
| `due_at` | string | yes |  | format: date-time |
| `status` | string | yes |  |  |

### `PromiseView`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `kind` | string | yes |  |  |
| `text` | string | yes |  |  |
| `due_at` | string | yes |  | format: date-time |
| `status` | string | yes |  |  |

### `QueueItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `review_id` | string | yes |  |  |
| `public_id` | string | yes |  |  |
| `rule` | string | yes |  |  |
| `status` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `sealed` | boolean | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `text_masked` | string \| null | yes |  |  |

### `QueueOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | QueueItem \| SealedItem[] | yes |  |  |
| `next_cursor` | string \| null | yes |  |  |

### `ReindexIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `document_id` | string \| null | no |  |  |
| `all` | boolean | no | False |  |

### `ReindexOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `queued` | integer | yes |  |  |
| `job_ids` | string[] | yes |  |  |

### `ReplyIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `message` | string | yes |  | maxLength: 2000 |

### `ReplyOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `event_id` | integer | yes |  |  |
| `notification_queued` | boolean | yes |  |  |

### `RevealIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `reason` | string | yes |  | Why this was decided. Must not contain names or addresses.; maxLength: 500 |
| `identity` | boolean | no | False | Ask to reveal the private handle. Needs a second admin approval. |

### `RevealOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `access_id` | string | yes |  |  |
| `text` | string \| null | no |  |  |
| `handle` | string \| null | no |  |  |
| `identity` | string \| null | no |  |  |
| `status` | string \| null | no |  |  |
| `expires_at` | string | yes |  | format: date-time |

### `RoleRequestListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | RoleRequestOut[] | yes |  |  |
| `next_cursor` | string \| null | yes |  |  |

### `RoleRequestOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `request_id` | string | yes |  |  |
| `target_staff_id` | string | yes |  |  |
| `requested_by` | string | yes |  |  |
| `requested_role` | string | yes |  |  |
| `requested_active` | boolean \| null | no |  |  |
| `status` | string | yes |  |  |
| `second_approver_id` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `expires_at` | string | yes |  | format: date-time |
| `decided_at` | string \| null | yes |  |  |

### `SealedItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `review_id` | string | yes |  |  |
| `public_id` | string | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `language` | string | yes |  |  |
| `sensitive` | boolean | yes |  |  |
| `identity_hiding` | boolean | yes |  |  |
| `status` | string | yes |  |  |

### `SessionInfo`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `session_id` | string | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `expires_at` | string | yes |  | format: date-time |
| `remember` | boolean | yes |  |  |
| `current` | boolean | yes |  |  |

### `SessionOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `expires_at` | string | yes |  | format: date-time |
| `csrf_token` | string | yes |  |  |
| `token` | string \| null | no |  |  |

### `SimilarComplaintItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `category_label` | string \| null | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `locality` | string \| null | yes |  |  |
| `taluka` | string \| null | yes |  |  |
| `filed_at` | string | yes |  | format: date-time |
| `language` | string | yes |  |  |
| `sensitive` | boolean | yes |  |  |
| `masked_snippet` | string \| null | yes |  |  |
| `risk_level` | string \| null | no |  |  |
| `risk_score` | number \| null | no |  |  |
| `similarity` | number | yes |  |  |
| `resolved_in_days` | integer \| null | yes |  |  |

### `SimilarOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `matches` | SimilarComplaintItem[] | yes |  |  |

### `SnapshotSummary`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `departments` | integer | yes |  |  |
| `categories` | integer | yes |  |  |
| `local_rules` | integer | yes |  |  |
| `fields` | integer | yes |  |  |

### `StaffComplaintDetailOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `complaint_id` | string | yes |  |  |
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `filed_at` | string | yes |  | format: date-time |
| `sla_due_at` | string \| null | yes |  |  |
| `sensitive` | boolean | yes |  |  |
| `identity_hidden` | boolean | yes |  |  |
| `sealed` | boolean | yes |  |  |
| `text_masked` | string \| null | yes |  |  |
| `risk_level` | string \| null | no |  |  |
| `risk_score` | number \| null | no |  |  |
| `linked_earlier_cases` | LinkedEarlierCaseOut[] | no |  |  |

### `StaffComplaintItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `complaint_id` | string | yes |  |  |
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `category_id` | string \| null | yes |  |  |
| `department_id` | string \| null | yes |  |  |
| `filed_at` | string | yes |  | format: date-time |
| `sla_due_at` | string \| null | yes |  |  |
| `sensitive` | boolean | yes |  |  |
| `identity_hidden` | boolean | yes |  |  |
| `sealed` | boolean | yes |  |  |
| `masked_snippet` | string \| null | yes |  |  |
| `risk_level` | string \| null | no |  |  |
| `risk_score` | number \| null | no |  |  |

### `StaffComplaintListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | StaffComplaintItem[] | yes |  |  |
| `limit` | integer | yes |  |  |
| `offset` | integer | yes |  |  |

### `StaffListOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `items` | StaffOut[] | yes |  |  |
| `next_cursor` | string \| null | yes |  |  |

### `StaffOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `staff_id` | string | yes |  |  |
| `email` | string \| null | no |  |  |
| `name` | string \| null | no |  |  |
| `role` | string | yes |  |  |
| `active` | boolean | yes |  |  |
| `is_triage` | boolean | yes |  |  |
| `can_reveal_sealed` | boolean | yes |  |  |
| `department_ids` | string[] | no |  |  |
| `created_at` | string \| null | no |  |  |
| `role_request_id` | string \| null | no |  |  |
| `role_request_status` | string \| null | no |  |  |
| `role_request_expires_at` | string \| null | no |  |  |

### `StaffPatch`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `is_triage` | boolean \| null | no |  |  |
| `role` | enum(`officer`, `admin`) \| null | no |  |  |
| `department_ids` | string[] \| null | no |  |  |
| `active` | boolean \| null | no |  |  |
| `can_reveal_sealed` | boolean \| null | no |  |  |

### `StaffRequest`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `email` | string | yes |  | maxLength: 254 |

### `StaffVerify`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string | yes |  | maxLength: 26 |
| `email` | string | yes |  | maxLength: 254 |
| `code` | string | yes |  |  |

### `StartIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `language` | enum(`en`, `mr`, `hi`) | no | en | enum: `en`, `mr`, `hi` |
| `filed_for_other` | boolean | no | False |  |

### `StartOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `draft` | object | yes |  |  |
| `required_fields` | object[] | yes |  |  |
| `answers` | object | yes |  |  |
| `missing_required` | string[] | yes |  |  |
| `invalid_fields` | string[] | yes |  |  |
| `next_question_key` | string \| null | yes |  |  |
| `evidence_mode` | string \| null | yes |  |  |
| `session_id` | string | yes |  |  |
| `intake_token` | string \| null | no |  |  |

### `Status`

Type: `enum(`draft`, `submitted`, `triaged`, `assigned`, `in_progress`, `awaiting_info`, `resolved_pending_confirmation`, `closed`, `escalated`, `reopened`, `rejected`, `flagged_for_review`)`

### `StepUp`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string \| null | no |  |  |
| `code` | string \| null | no |  |  |

### `SubmitIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `discreet_messages` | boolean | no | True |  |
| `filed_for_other` | boolean | no | False |  |
| `consent_confirmed` | boolean | no | False |  |
| `email` | string \| null | no |  |  |
| `client_submission_id` | string \| null | no |  |  |

### `SubmitOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `promises` | PromiseOut[] | yes |  |  |
| `notification_queued` | boolean | yes |  |  |
| `replayed` | boolean | no | False |  |

### `TaskCreateIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `title` | string | yes |  | maxLength: 500 |
| `department_id` | string | yes |  | maxLength: 128 |
| `owner_staff_id` | string \| null | no |  |  |
| `due_at` | string \| null | no |  |  |
| `depends_on_task_ids` | string[] \| null | no |  |  |

### `TaskProgressIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `status` | enum(`in_progress`, `done`) \| null | no |  |  |
| `note` | string \| null | no |  |  |

### `TaskTransferIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `to_department_id` | string | yes |  | maxLength: 128 |
| `to_staff_id` | string \| null | no |  |  |
| `reason` | string \| null | no |  |  |

### `TimelineItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `at` | string | yes |  | format: date-time |
| `label` | string | yes |  |  |

### `ToolCallIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `arguments` | object | no | {} |  |

### `ToolCallOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `tool_name` | string | yes |  |  |
| `status` | string | yes |  |  |
| `duration_ms` | integer | yes |  |  |
| `error_code` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |
| `args_masked` | object | no |  |  |
| `result_masked` | object \| null | no |  |  |

### `ToolCallSummaryOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `name` | string | yes |  |  |
| `ok` | boolean | yes |  |  |

### `TraceEventOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `event_id` | integer | yes |  |  |
| `complaint_id` | string \| null | yes |  |  |
| `actor_type` | string | yes |  |  |
| `action` | string | yes |  |  |
| `from_status` | string \| null | yes |  |  |
| `to_status` | string \| null | yes |  |  |
| `detail` | object \| null | yes |  |  |
| `policy_rule` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |

### `TraceLinkOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `complaint_id` | string | yes |  |  |
| `public_id` | string | yes |  |  |

### `TraceLinksOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `complaints` | TraceLinkOut[] | yes |  |  |
| `langfuse` | string \| null | yes |  |  |
| `masked` | boolean | no | True |  |

### `TraceOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `trace_id` | string | yes |  |  |
| `links` | TraceLinksOut | yes |  |  |
| `usage` | TraceUsageOut[] | yes |  |  |
| `events` | TraceEventOut[] | yes |  |  |

### `TraceUsageOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `usage_id` | string | yes |  |  |
| `route` | string | yes |  |  |
| `model` | string | yes |  |  |
| `provider` | string \| null | yes |  |  |
| `actor_role` | string \| null | yes |  |  |
| `latency_ms` | integer | yes |  |  |
| `outcome` | string | yes |  |  |
| `cache_status` | string | yes |  |  |
| `prompt_version` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |

### `TransitionIn`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `to_status` | Status | yes |  |  |
| `reason` | string \| null | no |  |  |
| `resolution_note` | string \| null | no |  |  |

### `TransitionOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `public_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `status_changed_at` | string | yes |  | format: date-time |

### `TurnOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `role` | string | yes |  |  |
| `text_masked` | string | yes |  |  |
| `intent` | string \| null | yes |  |  |
| `tier` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |

### `UploadOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `job_id` | string | yes |  |  |
| `status` | string | yes |  |  |
| `document_id` | string | yes |  |  |
| `deduplicated` | boolean | no | False |  |

### `UsageGroup`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `calls` | integer | yes |  |  |
| `tokens_in` | integer | yes |  |  |
| `tokens_out` | integer | yes |  |  |
| `tokens_cached` | integer | yes |  |  |
| `tokens_total` | integer | yes |  |  |
| `cost_estimate` | number | yes |  |  |
| `route` | string \| null | no |  |  |
| `model` | string \| null | no |  |  |
| `provider` | string \| null | no |  |  |
| `actor_role` | string \| null | no |  |  |

### `UsageOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `period_days` | integer | yes |  |  |
| `calls` | integer | yes |  |  |
| `tokens_in` | integer | yes |  |  |
| `tokens_out` | integer | yes |  |  |
| `tokens_cached` | integer | yes |  |  |
| `tokens_total` | integer | yes |  |  |
| `cost_estimate` | number | yes |  |  |
| `budget_mode` | string | yes |  |  |
| `global_tokens_used` | integer | yes |  |  |
| `global_token_cap` | integer | yes |  |  |
| `totals` | UsageTotals | yes |  |  |
| `by_route` | UsageGroup[] | yes |  |  |
| `by_model` | UsageGroup[] | yes |  |  |
| `by_role` | UsageGroup[] | yes |  |  |
| `budget` | BudgetOut | yes |  |  |

### `UsageTotals`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `calls` | integer | yes |  |  |
| `tokens_in` | integer | yes |  |  |
| `tokens_out` | integer | yes |  |  |
| `tokens_cached` | integer | yes |  |  |
| `tokens_total` | integer | yes |  |  |
| `cost_estimate` | number | yes |  |  |

### `ValidationError`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `loc` | string \| integer[] | yes |  |  |
| `msg` | string | yes |  |  |
| `type` | string | yes |  |  |
| `input` | any | no |  |  |
| `ctx` | object | no |  |  |

### `app__api__admin_knowledge__DeleteOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `document_key` | string | yes |  |  |
| `documents_deleted` | integer | yes |  |  |
| `chunks_deactivated` | integer | yes |  |  |

### `app__api__assistant__DeleteOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `deleted` | boolean | yes |  |  |

## Appendix A - Review queue (`GET /v1/staff/review_queue`) item union

`QueueOut.items` is `QueueItem | SealedItem[]` (OpenAPI `anyOf`), with no discriminator field. Rules from the implementation:

- `QueueOut.items`: array of either shape; `next_cursor`: string | null.
- **`QueueItem`** fields: `review_id`, `public_id`, `rule`, `status`, `category_id`, `department_id`, `sealed`, `created_at`, `text_masked`.
- **`SealedItem`** fields: `review_id`, `public_id`, `created_at`, `language`, `sensitive`, `identity_hiding`, `status`.
- **When which is returned:**
  - Normal department queue (`unclassified=false`): always `QueueItem` (even when sealed: `sealed=true`, `text_masked=null`).
  - Unclassified queue (`unclassified=true`, requires triage officer + fresh step-up): sealed complaints (`sensitive=true` OR `identity_hidden=true`) return `SealedItem`; all others return `QueueItem` with `text_masked` populated.
- **Frontend type guard:** treat an item as `QueueItem` when it has `rule` (or `sealed`/`text_masked` keys); otherwise `SealedItem`.
- **`status` values** (DB constraint): `open`, `approved`, `edited`, `overridden`.
- **Sidebar "open" badge:** count only `status === "open"` (undecided). `approved`/`edited`/`overridden` are already decided but remain in the queue while the complaint is still `flagged_for_review` and waiting to be assigned. `POST /v1/staff/review_queue/{review_id}/decision` only allows deciding when `item.status === "open"`.

## Appendix B - Reference endpoints (shared with citizen doc)

- `GET /v1/reference/categories` returns a loose `object[]` in OpenAPI. Actual item shapes:
  - Policy snapshot: `{ category_id, category, subcategory, required_fields: [{ field_id, prompt, type, constraint }], evidence_mode, policy_version }`
  - Legacy fallback: `{ category_id, category, subcategory }`
  - Field is `subcategory` (lowercase c). This is NOT admin `CategoryOut` (which also has `responsible_department_id`, `default_assignee`, `sla_days`, `sensitive`, `identity_hiding`, `priority`, `auto_resolution_allowed`).
- `GET /v1/reference/localities`: array of `{ taluka, locality }`.

## Appendix C - Staff assistant tools (`POST /v1/staff/assistant/tools/{tool_name}`)

Access: `STAFF_ASSISTANT` (officer/admin). Request body: `{ "arguments": { ... } }` (`ToolCallIn`, extra fields forbidden at top level; each tool validates its own strict input model).
Success response (200): `{ "tool_name": "<name>", "data": { ...output fields... } }`.
Tools are registered with `permissions=("officer","admin")` and department-scoped (admin unscoped).

| Tool name | Input `arguments` | Output `data` | Side effects / notes |
|---|---|---|---|
| `summarize_case` | `public_id` (string, required), `language` (`en`/`mr`/`hi`, optional) | `summary_text` (string), `ai_generated` (bool), `facts` (object), `source_ids` (string[]) | Read-only. Refuses sealed complaints (409 POLICY_BLOCKED). Rate: 20/min. |
| `draft_reply` | `public_id` (string, required), `tone` (`formal`/`simple`, default `simple`), `language` (`en`/`mr`/`hi`, optional), `key_points` (string[], max 5) | `draft_text` (string), `ai_draft` (bool), `policy_citations` (string[]), `reading_level_note` (string), `output_id` (string | null) | Writes an `ai_outputs` row; never sends anything. Refuses sealed and sensitive complaints (409). Rate: 20/min. |
| `get_decision_trace` | `public_id` (string, required) | `steps` (`{step, rule, result, at}[]`), `policy_rule_ids` (string[]), `trace_url` (string | null; only for admin) | Read-only. Refuses sealed complaints. Rate: 30/min. |
| `get_cluster_summary` | `cluster_id` (string, required, 1-64 chars) | `cluster_id`, `category_id` (nullable), `category_label` (nullable), `department_id` (nullable), `status`, `size` (int), `sealed` (bool), `sealed_member_count` (int), `shared_summary` (nullable), `risk_level` (nullable), `risk_score` (nullable), `root_cause_review_flagged` (bool), `masked_members` (`{public_id, status, filed_at, masked_snippet}[]`), `source_ids` (string[]) | Read-only; sealed/sensitive members omitted from `masked_members`. Rate: 30/min. |
| `apply_cluster_action` | `cluster_id` (string, required), `action` (one of `merge_members`, `mark_duplicate`, `assign_officer`, `escalate`, `confirm`, `reject`, `split`), `complaint_ids` (string[], optional, max 200), `staff_id` (string | null, optional, max 64) | `cluster_id`, `action`, `status`, `member_count` (int), `outcome`, `rule_id`, `applied` (bool), `review_id` (string | null) | Requires confirmation (`confirmation_mode="required"`), refused for sealed/sensitive clusters. NOTE: this direct endpoint does not pass a confirmation id, so it cannot execute this tool; expect a failure. |

Error mapping for the direct endpoint (`_raise_for_envelope`):
`VALIDATION_ERROR` -> 422, `NOT_FOUND` -> 404, `FORBIDDEN` -> 403, `CONFLICT`/`POLICY_BLOCKED` -> 409, `RATE_LIMITED` -> 429, `TOOL_TIMEOUT`/`UPSTREAM_UNAVAILABLE`/`CIRCUIT_OPEN` -> 503. Unmapped codes (`CONFIRMATION_REQUIRED`, `INTERNAL`) currently fall through to 500 `INTERNAL_ERROR`.
Note: the wrapper's `meta` and `trace_id` from `ToolSuccess` are NOT included in the HTTP response; only `tool_name` and `data`.
