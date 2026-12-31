# Constellation Civic - Citizen API Reference

> Citizen-side contract extracted from the FastAPI OpenAPI schema. Covers the public website and the signed-in citizen experience (auth, reference data, intake, complaints, assistant). Admin and officer endpoints are in `API_REFERENCE.md`.

## Conventions

- **Base URL:** business endpoints live under `/v1`.
- **Auth transport:** either `Authorization: Bearer <session_token>` or the `cc_session` cookie.
- **CSRF:** with cookie auth, every non-GET request must send `X-CSRF-Token: <token>` matching the `cc_csrf` cookie. Bearer auth does not need it.
- **Anonymous use:** OTP request/verify and category/locality lookup are public. Intake drafts can be started anonymously; submitting requires a signed-in citizen.
- **Session response:** OTP verify sets the session cookie and/or returns a bearer token (check the verify response schema).
- **Errors:** RFC 9457 problem+json (`type`, `title`, `status`, `detail`, `instance`, `code`, `trace_id`, optional `errors`). `Retry-After` on 429/503. Status codes: 200, 201, 202, 204, 400, 401, 403, 404, 409, 422, 429, 500, 503.
- **Media type:** JSON, except file uploads/evidence which use `multipart/form-data`.

### Error response

```json
{
  "type": "about:blank",
  "title": "Not Found",
  "status": 404,
  "detail": "Not found.",
  "instance": "/v1/complaints/abc123",
  "code": "not_found",
  "trace_id": "..."
}
```

---

## Endpoint index

| Method | Path | Summary | Access |
|---|---|---|---|
| POST | `/v1/auth/citizen/otp/request` | Citizen Request | Public (rate-limited) |
| POST | `/v1/auth/citizen/otp/verify` | Citizen Verify | Public (rate-limited; issues session) |
| GET | `/v1/auth/me` | Me | Citizen (signed in) |
| GET | `/v1/auth/sessions` | List Sessions | Citizen (signed in) |
| DELETE | `/v1/auth/sessions` | Revoke Other Sessions | Citizen (signed in) |
| POST | `/v1/auth/logout` | Logout | Citizen (signed in) |
| GET | `/v1/reference/categories` | List Categories | Public |
| GET | `/v1/reference/localities` | List Localities | Public |
| GET | `/v1/knowledge/search` | Knowledge Search | Public or citizen (citizen session widens ACL) |
| POST | `/v1/intake/sessions` | Start Intake | Public (anonymous draft) or citizen |
| GET | `/v1/intake/sessions/{session_id}` | Resume Intake | Public (with intake token) or citizen owner |
| PATCH | `/v1/intake/sessions/{session_id}` | Edit Intake | Public (with intake token) or citizen owner |
| POST | `/v1/intake/sessions/{session_id}/submit` | Submit Intake | Citizen (signed in) |
| GET | `/v1/me/complaints` | List My Complaints | Citizen (signed in) |
| GET | `/v1/complaints/{public_id}` | Read Complaint | Citizen owner |
| POST | `/v1/complaints/{public_id}/messages` | Add Message | Citizen owner |
| POST | `/v1/complaints/{public_id}/evidence` | Upload evidence image and run quality checks | Citizen owner |
| POST | `/v1/complaints/{public_id}/confirm` | Confirm Resolution | Citizen owner |
| POST | `/v1/assistant/chat` | Chat | Citizen (signed in) |
| GET | `/v1/assistant/conversations/{conversation_id}` | Get Conversation | Citizen owner |
| DELETE | `/v1/assistant/conversations/{conversation_id}` | Delete Conversation | Citizen owner |
| GET | `/v1/assistant/conversations/{conversation_id}/confirmations` | Get Confirmations | Citizen owner |
| POST | `/v1/assistant/confirmations/{confirmation_id}/confirm` | Confirm Pending | Citizen owner |
| POST | `/v1/assistant/confirmations/{confirmation_id}/cancel` | Cancel Pending | Citizen owner |

---

## Endpoint details

## 1. Sign in, session and profile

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
| 422 | Validation error (problem details) |  |

---

### `POST /v1/auth/citizen/otp/verify`

**Summary:** Citizen Verify  
**Access:** Public (rate-limited; issues session)  

**Request body** (`application/json`, required)

Schema: [`CitizenVerify`](#citizenverify)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `challenge_id` | string | yes |  | maxLength: 26; minLength: 26 |
| `phone` | string | yes |  |  |
| `code` | string | yes |  |  |
| `remember` | boolean | no | False |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | SessionOut | Successful Response |
| 422 | Validation error (problem details) |  |

---

### `GET /v1/auth/me`

**Summary:** Me  
**Access:** Citizen (signed in)  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | MeOut | Successful Response |

---

### `GET /v1/auth/sessions`

**Summary:** List Sessions  
**Access:** Citizen (signed in)  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | SessionInfo[] | Successful Response |

---

### `DELETE /v1/auth/sessions`

**Summary:** Revoke Other Sessions  
**Access:** Citizen (signed in)  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 204 | no body | Successful Response |

---

### `POST /v1/auth/logout`

**Summary:** Logout  
**Access:** Citizen (signed in)  

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 204 | no body | Successful Response |

---

## 2. Reference data and knowledge search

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

### `GET /v1/knowledge/search`

**Summary:** Knowledge Search  
**Access:** Public or citizen (citizen session widens ACL)  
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
| 422 | Validation error (problem details) |  |

---

## 3. Intake (draft -> submit complaint)

### `POST /v1/intake/sessions`

**Summary:** Start Intake  
**Access:** Public (anonymous draft) or citizen  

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
| 422 | Validation error (problem details) |  |

---

### `GET /v1/intake/sessions/{session_id}`

**Summary:** Resume Intake  
**Access:** Public (with intake token) or citizen owner  
**Description:** Resume a draft for its signed-in owner or with the matching anonymous token.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `session_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | DraftOut | Successful Response |
| 422 | Validation error (problem details) |  |

---

### `PATCH /v1/intake/sessions/{session_id}`

**Summary:** Edit Intake  
**Access:** Public (with intake token) or citizen owner  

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
| 422 | Validation error (problem details) |  |

---

### `POST /v1/intake/sessions/{session_id}/submit`

**Summary:** Submit Intake  
**Access:** Citizen (signed in)  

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
| 422 | Validation error (problem details) |  |

---

## 4. My complaints

### `GET /v1/me/complaints`

**Summary:** List My Complaints  
**Access:** Citizen (signed in)  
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
| 422 | Validation error (problem details) |  |

---

### `GET /v1/complaints/{public_id}`

**Summary:** Read Complaint  
**Access:** Citizen owner  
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
| 422 | Validation error (problem details) |  |

---

### `POST /v1/complaints/{public_id}/messages`

**Summary:** Add Message  
**Access:** Citizen owner  
**Description:** Add information to an open complaint. Moves awaiting_info back to in_progress.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `public_id` | path | yes | string |  |

**Request body** (`application/json`, required)

Schema: [`MessageIn`](#messagein)

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `note` | string | yes |  | Information for the department. No names or addresses.; maxLength: 1500; minLength: 1 |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | MessageOut | Successful Response |
| 422 | Validation error (problem details) |  |

---

### `POST /v1/complaints/{public_id}/evidence`

**Summary:** Upload evidence image and run quality checks  
**Access:** Citizen owner  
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
| 422 | Validation error (problem details) |  |

---

### `POST /v1/complaints/{public_id}/confirm`

**Summary:** Confirm Resolution  
**Access:** Citizen owner  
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
| 422 | Validation error (problem details) |  |

---

## 5. Assistant chat and confirmations

### `POST /v1/assistant/chat`

**Summary:** Chat  
**Access:** Citizen (signed in)  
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
| 422 | Validation error (problem details) |  |

---

### `GET /v1/assistant/conversations/{conversation_id}`

**Summary:** Get Conversation  
**Access:** Citizen owner  
**Description:** Return the caller's own conversation with masked turns only.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `conversation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ConversationOut | Successful Response |
| 422 | Validation error (problem details) |  |

---

### `DELETE /v1/assistant/conversations/{conversation_id}`

**Summary:** Delete Conversation  
**Access:** Citizen owner  
**Description:** Data-deletion request (spec 8.1): remove the conversation and its masked turns.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `conversation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | app__api__assistant__DeleteOut | Successful Response |
| 422 | Validation error (problem details) |  |

---

### `GET /v1/assistant/conversations/{conversation_id}/confirmations`

**Summary:** Get Confirmations  
**Access:** Citizen owner  
**Description:** List the caller's pending confirmations, lazily expiring stale ones.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `conversation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | PendingConfirmationOut[] | Successful Response |
| 422 | Validation error (problem details) |  |

---

### `POST /v1/assistant/confirmations/{confirmation_id}/confirm`

**Summary:** Confirm Pending  
**Access:** Citizen owner  
**Description:** Execute one pending write exactly once (owner only, single use, expiry checked).

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `confirmation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ConfirmationResultOut | Successful Response |
| 422 | Validation error (problem details) |  |

---

### `POST /v1/assistant/confirmations/{confirmation_id}/cancel`

**Summary:** Cancel Pending  
**Access:** Citizen owner  
**Description:** Cancel one pending confirmation without executing it.

**Parameters**

| Name | In | Required | Type | Notes |
|---|---|---|---|---|
| `confirmation_id` | path | yes | string |  |

**Responses**

| Status | Body schema | Description |
|---|---|---|
| 200 | ConfirmationCancelOut | Successful Response |
| 422 | Validation error (problem details) |  |

---

## Schemas

Field tables for every schema used by the citizen endpoints.

### `Body_upload_evidence_v1_complaints__public_id__evidence_post`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `upload` | string | yes |  | format: binary |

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
| `challenge_id` | string | yes |  | maxLength: 26; minLength: 26 |
| `phone` | string | yes |  |  |
| `code` | string | yes |  |  |
| `remember` | boolean | no | False |  |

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

### `HTTPValidationError`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `detail` | ValidationError[] | no |  |  |

### `KnowledgeSearchOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `passages` | PassageOut[] | yes |  |  |
| `used_dense` | boolean | yes |  |  |
| `used_lexical` | boolean | yes |  |  |
| `index_version` | integer | yes |  |  |
| `evidence_sufficient` | boolean | yes |  |  |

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
| `note` | string | yes |  | Information for the department. No names or addresses.; maxLength: 1500; minLength: 1 |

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

### `TimelineItem`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `at` | string | yes |  | format: date-time |
| `label` | string | yes |  |  |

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

### `TurnOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `role` | string | yes |  |  |
| `text_masked` | string | yes |  |  |
| `intent` | string \| null | yes |  |  |
| `tier` | string \| null | yes |  |  |
| `created_at` | string | yes |  | format: date-time |

### `ValidationError`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `loc` | string \| integer[] | yes |  |  |
| `msg` | string | yes |  |  |
| `type` | string | yes |  |  |
| `input` | any | no |  |  |
| `ctx` | object | no |  |  |

### `app__api__assistant__DeleteOut`

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `deleted` | boolean | yes |  |  |

## Appendix - Reference endpoint payload shapes (public vs admin)

The public reference endpoints have loose OpenAPI types (`object[]` / `list[dict]`). Actual shapes:

### `GET /v1/reference/categories` -> array of objects (two variants)

1. **Policy snapshot shape** (returned when an active policy version exists):
   - `category_id` (string)
   - `category` (string)
   - `subcategory` (string | null)  <-- lowercase `c`, not `subCategory`
   - `required_fields` (array of objects): `field_id` (string), `prompt` (string), `type` (string), `constraint` (string | null)
   - `evidence_mode` (string)
   - `policy_version` (string)
2. **Legacy fallback shape** (no active policy version):
   - `category_id` (string)
   - `category` (string)
   - `subcategory` (string | null)

This is NOT the admin `CategoryOut`. Admin `GET /v1/admin/categories` returns objects with:
`category_id, category, subcategory, responsible_department_id, default_assignee, sla_days, sensitive, identity_hiding, priority, auto_resolution_allowed`.
Citizen app should type categories as: `{ category_id: string; category: string; subcategory: string | null; required_fields?: {field_id: string; prompt: string; type: string; constraint: string | null}[]; evidence_mode?: string; policy_version?: string }`.

### `GET /v1/reference/localities` -> array of objects
- `taluka` (string)
- `locality` (string)

### Citizen assistant tool names (internal, for `tool_calls[].name` / `tool_name`)
Read tools: `lookup_complaint`, `list_my_complaints` (citizen only), `get_policy_info`.
Write tools (require confirmation): `submit_complaint`, `add_complaint_info`, `confirm_resolution`, `update_preferences`.
No-confirmation write: `escalate_to_human`.
