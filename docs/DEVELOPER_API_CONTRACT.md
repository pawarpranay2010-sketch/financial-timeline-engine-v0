# Platrixa Developer API — Stable Contract (v1, private beta)

This document describes **what the deployed code implements**. Anything not
listed here is not part of the contract. The OpenAPI document served at
`/openapi.json` is generated from the same route definitions.

The deterministic kernel is the sole authority. `status`, `api_status` and
every accounting field are produced by the kernel; the transport layer maps and
forwards them and can never create or upgrade a state.

---

## 1. Authentication

| Header | Required | Notes |
| --- | --- | --- |
| `X-Platrixa-API-Key` | yes | A **customer tenant key** on developer routes, or a **worker credential** on worker routes (see §1.1). Server-derived tenant scope; never logged or echoed. |
| `X-Platrixa-Management-Token` | owner routes only | The owner-plane credential. Never a developer key; bound server-side to one tenant. |
| `Idempotency-Key` | no | Creation requests only. 16–200 characters from `A-Za-z0-9._~-`. |
| `X-Request-Id` | no | Correlation id echoed in the response / logs (bounded). |

A missing/invalid/revoked credential is refused before any handler runs. A
caller can never supply a tenant id.

### 1.1 Two data-plane credential classes (never interchangeable)

Both are transported in `X-Platrixa-API-Key`; the **credential class** decides
which routes accept them.

| Class | Format | Accepted on | Stored as |
| --- | --- | --- | --- |
| Customer tenant key | `plx_<env>_…` | developer routes (`/v1/inference-jobs`, `/v1/jobs`, `/v1/results`, `/v1/process`, `/v1/ready`, `/v1/usage`) | SHA-256 digest in `platrixa_api_keys` |
| Worker credential | `<tenant_id>:<secret>` (exactly one `:`; secret 16–256 printable ASCII, no whitespace) | worker routes (`/v1/worker/jobs/*`) only | SHA-256 digest in `platrixa_worker_credentials` |

There is **no fallback**: a customer key is not in the worker registry (401 on
worker routes) and a worker credential is not in the customer registry (401 on
developer routes). Worker routes have no anonymous or development mode, and a
revoked worker credential stops authenticating at commit.

`X-Platrixa-Management-Token` is a third, separate plane: it authorizes the
`/v1/developer/*` management routes and the `/v1/owner/*` routes, and a
developer key presented there is `403`.

---

## 2. Endpoints

### Developer (tenant key)

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/v1/inference-jobs` | Create one durable inference job (single transaction or bounded batch). |
| `GET` | `/v1/jobs` | List your tenant's jobs, newest first (cursor paginated). |
| `GET` | `/v1/jobs/{job_id}` | Poll job status (batch jobs include a `batch` block). |
| `GET` | `/v1/results/{result_id}` | The authoritative result envelope (single) or batch envelope (batch). |
| `GET` | `/v1/results/{result_id}/transactions` | Batch only: per-transaction summaries, paginated. |
| `GET` | `/v1/results/{result_id}/transactions/{transaction_id}` | Batch only: one transaction's full envelope. |
| `POST` | `/v1/process` | Synchronous single transaction (unchanged pre-batch contract). |
| `GET` | `/v1/ready` | Admission readiness. |

### Device worker (dedicated worker credential — never a customer key)

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/v1/worker/jobs/claim` | Claim at most one runnable job for this tenant. |
| `POST` | `/v1/worker/jobs/{job_id}/lease` | Renew the lease (fenced). |
| `POST` | `/v1/worker/jobs/{job_id}/result` | Single: submit a candidate. Independent batch: submit all candidates in one fenced call. |
| `POST` | `/v1/worker/jobs/{job_id}/transactions/{transaction_id}/result` | Ordered batch: submit one link; returns the approved state for the next. |
| `POST` | `/v1/worker/jobs/{job_id}/failure` | Report that this generation produced no submittable candidate. |
| `POST` | `/v1/worker/jobs/{job_id}/release` | Return the claim to the queue because the device slot was busy (attempt budget refunded). |

The worker authenticates with `X-Platrixa-API-Key: <tenant_id>:<secret>`, a
credential issued by the owner plane (§2.2). Its tenant scope is derived from
the stored credential row, never from a header, body or path. Issuing,
listing, revoking and replacing it is owner-plane work; see §10.

### Owner (management token, never a developer key)

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/v1/developer/tenants` | Provision one tenant + key + quotas. |
| `GET` | `/v1/developer/api-keys` | List masked keys. |
| `POST` | `/v1/developer/api-keys/{key_id}/rotate` | Rotate a key (new raw key shown once). |
| `POST` | `/v1/developer/tenants/{tenant_id}/keys/{key_id}/revoke` | Revoke a tenant key. |
| `POST` | `/v1/developer/api-keys/{key_id}/recover` | Recovery in the management tenant's scope: replace a lost key, reveal the new secret once (§2.1). |
| `POST` | `/v1/developer/tenants/{tenant_id}/keys/{key_id}/recover` | Same, naming the tenant explicitly (§2.1). |
| `POST` | `/v1/owner/worker-credentials` | Issue one worker credential for a tenant; secret shown once (§2.2). |
| `GET` | `/v1/owner/worker-credentials?tenant_id=…` | List masked worker-credential metadata (§2.2). |
| `POST` | `/v1/owner/worker-credentials/{credential_id}/revoke?tenant_id=…` | Revoke one worker credential (§2.2). |
| `PATCH` | `/v1/owner/tenants/{tenant_id}/quotas` | Atomically adjust both quota meters (§2.3). |
| `GET` | `/v1/owner/tenants/{tenant_id}/quotas/adjustments` | Audit trail of quota changes (§2.3). |
| `GET` | `/v1/owner/queue/status` | Queue depth, reconciliation, lease-derived workers. |
| `GET` | `/v1/owner/usage` | Per-tenant jobs, transactions, quotas, throttling events. |

### 2.1 Key recovery — `POST /v1/developer/…/recover`

Two paths, one implementation:

- `POST /v1/developer/api-keys/{key_id}/recover` — scoped to the management
token's tenant. The caller never names a tenant.
- `POST /v1/developer/tenants/{tenant_id}/keys/{key_id}/recover` — owner-scoped;
  `tenant_id` must be a lowercase slug (3–64 chars) or `400 TENANT_ID_INVALID`.

| Item | Value |
| --- | --- |
| Authentication | `X-Platrixa-Management-Token` |
| Permission | Owner plane only. A developer key is `403`. |
| Request body | none |
| Success | `201` with the replacement credential, whose `key` field is shown **exactly once** |

```json
{
  "id": "3f1c8e42-…",
  "name": "acme-books primary (recovered)",
  "environment": "test",
  "key": "plx_test_EXAMPLE_ONLY_NOT_A_REAL_KEY",
  "key_prefix": "plx_test_ab12",
  "status": "ACTIVE",
  "created_at": "2026-12-06T09:12:44+00:00",
  "recovered_from": "8d2a4b90-…",
  "usage_preserved": true
}
```

Errors: `403` management authorization failed; `404 API_KEY_NOT_FOUND` (unknown
key **or** another tenant's key — indistinguishable); `409
API_KEY_ALREADY_RECOVERED` when this key already has a replacement (the body
carries `replacement_key_id` and `recovered_from`, **never** a secret); `503`
store unavailable (fail closed).

Ownership and consequences:

- a lost secret is never re-readable — only its SHA-256 digest was stored, so
  recovery cannot reveal the original;
- the lost key is revoked in the **same transaction** that creates the
  replacement; a recovered key is never left active beside its successor;
- the replacement inherits the tenant, environment and **monthly usage**
  (`usage_preserved: true`): recovery is not a quota reset;
- jobs, results and history are untouched (they are owned by `tenant_id`);
- **idempotent by lineage**: repeated or concurrent recovery of the same key
  produces exactly one replacement; every later call is the `409` above;
- worker credentials are a separate registry and are unaffected until revoked.

### 2.2 Worker credentials — issue / list / revoke

**`POST /v1/owner/worker-credentials`** — issue one credential.

| Item | Value |
| --- | --- |
| Authentication | `X-Platrixa-Management-Token` |
| Permission | Owner plane only (`403` otherwise) |
| Request | `{"tenant_id": "acme-books", "label": "pixel-7-termux"}` — `label` optional, ≤120 chars, never a secret |
| Success | `201` |

```json
{
  "api_version": "v1",
  "credential": {
    "credential_id": "c1d2e3f4-…",
    "tenant_id": "acme-books",
    "label": "pixel-7-termux",
    "credential": "acme-books:EXAMPLE_ONLY_NOT_A_REAL_SECRET",
    "created_at": "2026-12-06T09:20:01+00:00"
  },
  "reveal": "returned exactly once; place it in the worker's PLATRIXA_WORKER_SERVICE_KEY (format <tenant_id>:<secret>). It cannot be retrieved again."
}
```

Errors: `400 WORKER_CREDENTIAL_INVALID` / `400 TENANT_ID_INVALID`;
`404 TENANT_NOT_FOUND` (the tenant must exist in the key registry before a
worker credential can be bound to it); `403`; `503`.

**`GET /v1/owner/worker-credentials?tenant_id=…`** — masked metadata, no secret
and no hash: `credential_id`, `tenant_id`, `label`, `created_at`, `revoked_at`,
`last_used_at`, `revoked`. Errors: `400 TENANT_ID_INVALID`, `403`, `503`. There
is no way to read a secret back.

**`POST /v1/owner/worker-credentials/{credential_id}/revoke?tenant_id=…`** —
revokes one credential and returns the same view. Idempotent (an already
revoked credential returns its unchanged row). A credential id belonging to
another tenant is `404 WORKER_CREDENTIAL_NOT_FOUND`, indistinguishable from a
nonexistent one. Errors: `400 TENANT_ID_INVALID`, `403`, `404`, `503`.

Ownership: every one of these routes is authorized by the management token and
scoped by the `tenant_id` argument; a worker credential can never be issued for,
listed under, or revoked through another tenant.

### 2.3 Quota adjustment — `PATCH /v1/owner/tenants/{tenant_id}/quotas`

| Item | Value |
| --- | --- |
| Authentication | `X-Platrixa-Management-Token` |
| Permission | Owner plane only (`403` otherwise) |
| Request | `{"monthly_limit": 250, "monthly_transaction_limit": 500}` — at least one field; integers `0…1,000,000` |
| Success | `200` with the effective ceilings and the audit ids written |

```json
{
  "api_version": "v1",
  "tenant_id": "acme-books",
  "adjusted_by": "owner-tenant",
  "adjustments": [
    {"field": "monthly_limit", "old_value": 100, "new_value": 250,
     "quota_rows_updated": 1, "adjustment_id": "…", "actor": "owner-tenant"},
    {"field": "monthly_transaction_limit", "old_value": 1000, "new_value": 500,
     "adjustment_id": "…", "actor": "owner-tenant"}
  ],
  "job_quota": {"monthly_limit": 250, "credential_buckets": 1,
                "usage_note": "job usage is counted per credential; the limit is tenant-wide"},
  "transaction_quota": {"monthly_limit": 500, "used": 12,
                        "usage_month": "2026-12", "remaining": 488}
}
```

Errors: `400 QUOTA_ADJUSTMENT_INVALID` (negative, above 1,000,000, non-integer,
booleans, or no field supplied); `404 TENANT_NOT_FOUND`; `409
QUOTA_ROW_MISSING` — the tenant exists but has **no** job-quota row, so the job
ceiling cannot be adjusted (its credential must be reprovisioned first); `403`;
`503`.

Guarantees:

- **one transaction** updates both meters and appends the audit rows; there is
  no window where only one meter moved and no audit row without its change;
- **usage is preserved** — `used` / `current_month_usage` / `usage_month` are
  never rewritten, and a bucket is never reset;
- `0` is a legitimate value (pause admissions) and is not treated as "unset";
- the job ceiling is tenant-wide; every one of the tenant's quota rows is
  locked (`FOR UPDATE`) and moved together, so concurrent adjustments cannot
  interleave a stale read into the audit trail;
- a `200` always means the change **committed**: if no row would be updated the
  call fails (`409`/`503`) instead of reporting success;
- the effective limit is read back inside the same transaction, and it is what
  admission enforces on the next request — the response cannot promise a limit
  the committed state does not apply.

**`GET /v1/owner/tenants/{tenant_id}/quotas/adjustments?limit=50`** — the audit
trail, newest first (`limit` clamped to 1–200): `adjustment_id`, `tenant_id`,
`actor`, `field`, `old_value`, `new_value`, `created_at`. Read-only, consumes
no quota. Errors: `400 TENANT_ID_INVALID`, `403`, `503`.

---

## 3. Create a job

### 3.1 Single transaction (unchanged)

```json
{ "raw_input": "Purchased furniture for cash Rs. 15,000" }
```

`raw_input`: 1–2000 characters.

### 3.2 Batch

```json
{
  "mode": "independent",
  "transactions": [
    {"transaction_id": "tx-001", "input": "Started business with cash Rs. 10000"},
    {"transaction_id": "tx-002", "input": "Purchased goods for cash Rs. 2000"}
  ]
}
```

| Field | Rule |
| --- | --- |
| `mode` | `independent` (default) or `ordered`. |
| `transactions` | Non-empty list. Length ≤ `PLATRIXA_BATCH_MAX_TRANSACTIONS` (default 10, hard ceiling 50). |
| `transactions[].transaction_id` | `^[A-Za-z0-9._:-]{1,64}$`, unique within the batch. |
| `transactions[].input` | 1–2000 characters. |
| Summed input | ≤ `PLATRIXA_BATCH_MAX_INPUT_CHARS` (default 20,000). |
| Request bytes | ≤ `PLATRIXA_BATCH_MAX_BYTES` (default 262,144). |

`raw_input` and `transactions` are mutually exclusive.

### 3.3 Response (202)

```json
{
  "api_version": "v1",
  "request_id": "req-1",
  "job_id": "job_...",
  "result_id": "res_...",
  "status": "PROCESSING",
  "status_label": "Processing",
  "status_url": "/v1/jobs/job_...",
  "result_url": "/v1/results/res_...",
  "created_at": "2026-11-19T09:00:00+00:00",
  "mode": "independent",
  "transaction_count": 2,
  "batch_url": "/v1/results/res_.../transactions"
}
```

`mode`, `transaction_count` and `batch_url` are present **only** for batches.

### 3.4 Rejection codes (before admission; nothing is created or charged)

`REQUEST_MALFORMED`, `BATCH_EMPTY`, `BATCH_MALFORMED`, `BATCH_TOO_LARGE`,
`BATCH_TOO_MANY_TRANSACTIONS`, `BATCH_INPUT_TOO_LARGE`,
`BATCH_TRANSACTION_INVALID`, `BATCH_DUPLICATE_TRANSACTION_ID`,
`BATCH_MODE_INVALID`, `BATCH_AMBIGUOUS`, `IDEMPOTENCY_KEY_INVALID`.

Rejections carry `error.details` with **structural** information only (the
offending index, the limit, the caller's own duplicate ids).

---

## 4. Job status

```json
{
  "api_version": "v1",
  "job_id": "job_...",
  "request_id": "req-1",
  "status": "PROCESSING | RETRY_WAIT | FAILED | <engine status once a result exists>",
  "status_label": "...",
  "retryable": true,
  "reason_codes": [],
  "result_url": "/v1/results/res_...",
  "created_at": "...",
  "updated_at": "...",
  "batch": {
    "mode": "independent",
    "total_transactions": 2,
    "counts": {"verified": 1, "review_required": 0, "unsupported": 0,
               "failed": 1, "blocked": 0, "deferred": 0, "pending": 0},
    "transactions_url": "/v1/results/res_.../transactions"
  }
}
```

`batch` is present only for batch jobs. `RETRY_WAIT` is not a terminal verdict.

A job whose result has been stored does **not** report `COMPLETED` here: it
reports the engine's own terminal status (`VERIFIED`, `REVIEW_REQUIRED`,
`UNSUPPORTED`, `INVALID_INPUT`), because completion is not a verdict. The
stored job state is still `COMPLETED` (`GET /v1/jobs` shows it, and the
`status=COMPLETED` filter matches it); `retryable` is `false` and the result
envelope at `result_url` carries the same status.

### 4.1 Job history — `GET /v1/jobs`

```http
GET /v1/jobs?limit=20&cursor=<opaque>&status=COMPLETED
X-Platrixa-API-Key: <tenant key>
```

```json
{
  "api_version": "v1",
  "tenant_id": "acme-books",
  "jobs": [
    {
      "job_id": "job_9f3c1d2a4b5c6d7e8f901234",
      "status": "COMPLETED",
      "status_label": "Completed",
      "api_status": null,
      "retryable": false,
      "kind": "inference",
      "created_at": "2026-11-19T09:30:00.123456+00:00",
      "updated_at": "2026-11-19T09:30:41.987654+00:00",
      "completed_at": "2026-11-19T09:30:41.987654+00:00",
      "transaction_count": 5,
      "batch": {"mode": "independent", "transaction_count": 5},
      "result_available": true,
      "result_url": "/v1/results/res_4b5c6d7e8f9012345678abcd",
      "reason_code": null,
      "request_id": "req-1"
    }
  ],
  "count": 1,
  "limit": 20,
  "order": "created_at DESC, job_id DESC",
  "has_more": true,
  "next_cursor": "eyJjIjoiMjAyNi0xMS0xOVQwOTozMDowMC4xMjM0NTYrMDA6MDAiLCJqIjoiam9iXzlmM2MxZDJhNGI1YzZk N2U4ZjkwMTIzNCIsInYiOjF9"
}
```

Guarantees:

- **Tenant-scoped from the key only.** No query parameter can select a tenant;
  a foreign job is never selected, so its existence is not revealed.
- **Stable keyset order** `created_at DESC, job_id DESC` — no `OFFSET`, so
  pages cannot skip or duplicate while new jobs are submitted.
- **No payloads.** `result_json`/`request_json` are never returned;
  `result_available` is a server-side projection and the result itself is
  fetched from `result_url`.
- **`api_status` is null for `COMPLETED`:** the authoritative outcome
  (`VERIFIED` / `REVIEW_REQUIRED` / …) lives in the result envelope, and the
  list does not re-read payloads to guess it. For `FAILED` it is mapped from
  the stored `reason_code`.
- Reading the list consumes **no quota**.

Pagination:

| Rule | Value |
| --- | --- |
| Default page size | 20 |
| Hard maximum | 100 (larger → `400 INPUT_INVALID`) |
| Cursor | opaque `next_cursor`; pass it back verbatim |
| Cursor expiry | none; cursors carry no authority |
| Malformed cursor | `400 INVALID_CURSOR` (never a silent restart at page 1) |
| `has_more` | false on the last page; `next_cursor` is then `null` |
| Status filter | `QUEUED`, `PROCESSING`, `RETRY_WAIT`, `COMPLETED`, `FAILED` |
| Invalid filter | `400 INVALID_STATUS_FILTER` |

Building a history screen: request `limit=20`, render `jobs`, keep
`next_cursor`, and request again only when the user scrolls/pages. Treat
`result_available` as "there is a result to fetch", not as "it passed".

---

## 5. Results

### 5.1 Single (canonical Phase 5D envelope)

Unchanged: `status` (engine verbatim), `api_status` (six-state mapping),
`engine_status`, `success`, `retryable`, `reason_codes`, `interpretation`,
`accounting`, `issues`, `grounding_issues`, `rule_evidence`, `evidence`,
`metadata`.

### 5.2 Batch envelope

```json
{
  "api_version": "v1",
  "request_id": "req-1",
  "job_id": "job_...",
  "batch_id": "job_...",
  "result_id": "res_...",
  "mode": "ordered",
  "batch_status": "COMPLETE | PARTIAL | HALTED",
  "status": "VERIFIED",
  "api_status": "VERIFIED",
  "engine_status": "VERIFIED",
  "success": true,
  "retryable": false,
  "reason_codes": [],
  "total_transactions": 3,
  "processed_transactions": 3,
  "verified_count": 3,
  "review_required_count": 0,
  "unsupported_count": 0,
  "failed_count": 0,
  "blocked_count": 0,
  "deferred_count": 0,
  "counts": {"total": 3, "processed": 3, "verified": 3, "...": 0},
  "state_chain": [
    {"batch_index": 0, "transaction_id": "tx-001",
     "prior_state_hash": null, "state_hash": "9f3c..."}
  ],
  "final_state_hash": "9f3c...",
  "created_at": "...",
  "completed_at": "...",
  "transactions": [
    {"batch_index": 0, "transaction_id": "tx-001", "status": "VERIFIED",
     "api_status": "VERIFIED", "engine_status": "VERIFIED", "error_code": null,
     "http_status": 200, "prior_state_hash": null, "state_hash": "9f3c...",
     "result_url": "/v1/results/res_.../transactions/tx-001"}
  ],
  "quota": {"transactions_admitted": 3},
  "metadata": {"authority": "deterministic-kernel", "mode": "ordered"}
}
```

Aggregation is deterministic and order-stable:

- `api_status` is `VERIFIED` only when **every processed** transaction is
  `VERIFIED`; otherwise it is the **first** non-verified transaction in batch
  order, carried verbatim;
- if nothing was processed (every transaction deferred), `api_status` is
  `FAILED` with `BATCH_NOT_PROCESSED` and `retryable: true` — nothing was
  evaluated, so resubmitting is meaningful;
- `success` requires `batch_status == COMPLETE`, every transaction processed,
  and every one `VERIFIED`;
- `batch_status` is `PARTIAL` when any transaction is `DEFERRED`, `HALTED` when
  any is `BLOCKED`, otherwise `COMPLETE`.

### 5.3 Per-transaction states

| State | Meaning |
| --- | --- |
| `PENDING` | not yet evaluated |
| `VERIFIED` | kernel approved; accounting present |
| `REVIEW_REQUIRED` | insufficient evidence/capability; a human must decide |
| `UNSUPPORTED` | outside the supported boundary |
| `INVALID_INPUT` | the input/candidate failed validation |
| `FAILED` | the engine reported failure (see `error_code`) |
| `BLOCKED` | ordered mode only: an earlier link was not `VERIFIED`, so this transaction was never evaluated (`BLOCKED_BY_PRIOR_UNVERIFIED_STATE`) |
| `DEFERRED` | admitted but not evaluated because the device budget ran out (`BATCH_BUDGET_EXHAUSTED`); resubmit it |

A per-transaction envelope is available at `result_url`. `BLOCKED` and
`DEFERRED` transactions have **no** fabricated envelope (`RESULT_NOT_READY`).

### 5.4 Pagination

`GET /v1/results/{result_id}/transactions?limit=50&offset=0`

`limit` is clamped to 1–200. The response reports `total`, `limit`, `offset`.

---

## 6. Limits and quotas

| Limit | Default | Configuration |
| --- | --- | --- |
| Transactions per batch | 10 | `PLATRIXA_BATCH_MAX_TRANSACTIONS` (1–50) |
| Batch request bytes | 262,144 | `PLATRIXA_BATCH_MAX_BYTES` |
| Batch summed input chars | 20,000 | `PLATRIXA_BATCH_MAX_INPUT_CHARS` |
| Device budget per batch | 180 s | `PLATRIXA_BATCH_MAX_SECONDS` |
| Pending jobs (global) | 100 | `PLATRIXA_QUEUE_GLOBAL_LIMIT` |
| Pending jobs (per tenant) | 10 | `PLATRIXA_QUEUE_PER_TENANT_LIMIT` |
| Requests per tenant window | 120 / 60 s | `PLATRIXA_TENANT_RATE_LIMIT`, `PLATRIXA_TENANT_RATE_WINDOW_SECONDS` |
| Monthly jobs per tenant | 100 (provisioning) | owner provisioning `monthly_limit`, or `PATCH /v1/owner/tenants/{tenant_id}/quotas` (§2.3) |
| Monthly transactions per tenant | 1000 | `PLATRIXA_TENANT_TX_MONTHLY_LIMIT`, owner override |

Two quota units are tracked independently: **jobs admitted** and
**accounting transactions admitted**. A batch of N transactions costs 1 job
unit and N transaction units.

---

## 7. Idempotency

- Scope: `(tenant, endpoint, key)`.
- Fingerprint for a single job: `raw_input`. For a batch: `mode` plus every
  `(transaction_id, input)` pair.
- Same key + same fingerprint → the original job reference (202,
  `Idempotent-Replayed: true`); no new job, no new charge.
- Same key + different fingerprint → `409 IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST`.
- A claim that is still in flight → `409`/`202` with `IDEMPOTENCY_REQUEST_IN_PROGRESS`
  (retry the same key shortly).
- Retention: 72 hours.
- Worker retries of an admitted job never re-charge.

---

## 8. Authentication, ownership and errors

- Results, jobs and per-transaction envelopes are tenant-scoped; a foreign id
  is the same non-disclosing `404` as a nonexistent one.
- **Website surface ownership.** A request marked `x-platrixa-surface: website`
  carries a signed visitor assertion; the proxy binds that visitor scope and it
  cannot be supplied by a browser. A visitor-scoped read sees **its own visitor
  rows plus the tenant's non-visitor rows** — a job the same tenant created
  through the API is readable, and another visitor's job is `404`. Job listing
  (`GET /v1/jobs`), job status, result retrieval and stored-payload reads all
  use that one predicate, so a job can never be listed and then `404` (or the
  reverse). A tenant credential with no visitor scope sees every row of its own
  tenant and nothing else.
- A visitor identity that is not a canonical UUID is refused at the edge
  (`403 VISITOR_AUTH_REQUIRED`, reason `MALFORMED_VISITOR_ID`) before any store
  access, instead of surfacing as a false `503`.
- The owner plane requires `X-Platrixa-Management-Token`; a developer key is
  `403` there.
- Errors use one envelope:

```json
{"api_version": "v1", "request_id": "req-1",
 "error": {"code": "BATCH_EMPTY", "message": "...",
           "api_status": "INVALID_INPUT", "retryable": false}}
```

- No error body contains key material, another tenant's data, transaction
  text, prompts or model output.

---

## 9. Usage reporting semantics

`GET /v1/usage` (tenant key) reports two different meters. They are never
interchangeable:

| Field | Unit | What it counts |
| --- | --- | --- |
| `used`, `monthly_limit`, `remaining` | job quota units | Units consumed by **this credential**: one per admitted API job, regardless of batch size |
| `key_quota.*` | job quota units | The same numbers, explicitly labelled (scope = this credential) |
| `tenant_usage.jobs.submitted` | jobs | Inference jobs **admitted this UTC month** |
| `tenant_usage.jobs.completed` / `failed` | jobs | Inference jobs currently in that terminal state, admitted this month |
| `tenant_usage.jobs.pending` / `retry_wait` | jobs | `QUEUED`/`PROCESSING`/`RETRY_WAIT`, admitted this month |
| `tenant_usage.jobs.document_jobs_submitted` | jobs | Document jobs admitted this month (reported separately, never merged) |
| `tenant_usage.transactions.admitted` | accounting transactions | `sum(transaction_count)` over this month's jobs; equals what the transaction quota charges |
| `tenant_usage.transactions.verified` / `review_required` / `unsupported` / `invalid_input` / `failed` | accounting transactions | **Batch rows only** currently in that state |
| `tenant_usage.transactions.blocked` / `deferred` / `pending` | accounting transactions | Admitted (charged) but never evaluated |
| `tenant_usage.transactions.tracked_rows` | rows | Per-transaction rows that exist (batch jobs only) |
| `tenant_usage.transactions.coverage` | — | Explains the difference between `admitted` and `tracked_rows` |

Accounting rules, stated exactly:

- a **batch of N transactions is 1 job and N transaction units** — never N
  jobs, never 1 transaction;
- a single-transaction job is 1 job and 1 transaction unit;
- rejected-before-admission requests (malformed, over a limit, bad key, quota
  exhausted, queue full) charge **nothing**;
- an **idempotent replay** charges nothing and creates no job;
- a **worker retry** of an already-admitted job charges nothing;
- `BLOCKED` (ordered, prior link unverified), `DEFERRED` (device budget) and
  `PENDING` were admitted and **are charged** — the unit bought admission to
  bounded work;
- **single-transaction jobs do not materialize a per-transaction row.** Their
  transaction unit is counted from the job's `transaction_count`, and their
  outcome is the job status. Per-state transaction counts therefore cover
  batch rows only and are never extrapolated;
- counters are scoped to the **current UTC calendar month by admission time**
  and are not lifetime totals;
- `GET /v1/developer/usage` (management token) is bound to the management
  tenant and reports the same counters plus both quota meters;
- `GET /v1/owner/usage` (management token) reports, per tenant, **all-time**
  job/transaction counts and **monthly** quota consumption, with both windows
  labelled (`reporting_windows`).

Limitations reported rather than hidden:

- job rows do not record which credential admitted them, so a **per-key** job
  or transaction count cannot be produced; only the quota row is per-key;
- when transaction rows exceed the jobs' admitted transaction count (which the
  admission path cannot produce), the response says so instead of adjusting
  either figure.

---

## 10. Worker credential lifecycle (Android / Termux)

### 10.1 Creation

The owner issues a credential with `POST /v1/owner/worker-credentials` (§2.2)
and receives `<tenant_id>:<secret>` **exactly once**. The server persists only
`sha256(secret)`; the raw value cannot be listed, logged or recovered.

```bash
curl -sS -X POST https://api.example.com/v1/owner/worker-credentials \
  -H "X-Platrixa-Management-Token: $PLATRIXA_MANAGEMENT_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"tenant_id":"acme-books","label":"pixel-7-termux"}'
```

### 10.2 Secure local storage on the device

- Put the value in the worker's environment as `PLATRIXA_WORKER_SERVICE_KEY`
  (see `device/termux/worker.env.example`), in a file readable only by the
  Termux user: `chmod 600 ~/.platrixa/worker.env`.
- Never place it in shell history, a command line argument, a screenshot, a
  chat message or a Git repository. Do not echo it; do not log it.
- The device stores the credential; it does not mint one. There is no
  self-service issuance endpoint for the worker.

### 10.3 Worker startup

The worker reads `PLATRIXA_WORKER_SERVICE_KEY`, checks the format
`<tenant_id>:<secret>` with exactly one `:`, and fails fast if it is absent or
malformed — it must not start in a state where it would claim work it cannot
submit. It then calls `POST /v1/worker/jobs/claim`; the tenant scope comes from
the credential row on the server. A `200 NO_WORK` (with `retry_after_seconds`)
means the queue is empty for this tenant: wait, do not spin.

### 10.4 Credential failure behaviour

| Condition | HTTP | Worker action |
| --- | --- | --- |
| No credential / malformed / unknown secret | `401` (indistinguishable) | Stop claiming; report a configuration error. Do **not** fall back to a customer key. |
| Credential revoked | `401` | Stop; request a replacement credential from the owner. |
| Credential store unavailable | `503 WORKER_CREDENTIAL_STORE_UNAVAILABLE` | Retry with backoff; this is an outage, not a verdict. |
| Lease expired or lost | `409 LEASE_LOST` / `LEASE_EXPIRED` | Nothing was committed; re-claim the job. |

A customer key on a worker route is always `401`, and a worker credential on a
developer route is always `401`: neither class can substitute for the other.

### 10.5 Revocation

`POST /v1/owner/worker-credentials/{credential_id}/revoke?tenant_id=…` takes
effect at commit: the lookup filters `revoked_at IS NULL`, so the very next
request with that credential is `401`. Revocation is idempotent. It does not
touch customer keys, jobs, results or usage.

### 10.6 Losing a worker credential

There is no recovery: the secret was never stored in recoverable form. Issue a
new credential (§10.1), install it on the device, then revoke the lost one.
Customer keys have their own recovery path (§2.1), which never affects worker
credentials.

### 10.7 Cutover from tenant keys, and rollback

Before this candidate, the Android worker authenticated with a **customer
tenant key**. After activation it must present a worker credential: a tenant key
on `/v1/worker/jobs/*` is `401` from the first request after the deployment.

Practical order (no production change is made by this document):

1. Issue a worker credential for each tenant whose device runs work.
2. Install it on the device, restart the worker, and confirm one claim succeeds.
3. Keep the customer key only for the application's own developer calls.
4. Revoke the old worker credential when the device no longer uses it.

Rollback of the worker *binary* alone does not restore tenant-key access — the
server decides. Rolling back to a build without worker-credential support does
restore tenant-key authentication on worker routes, and any credential issued
meanwhile simply stops being accepted; no job, result or usage row is affected
either way. Jobs left `PROCESSING` by a stopped worker are reclaimable once
their lease lapses.

---

## 11. Job lifecycle

| Step | Who | Call | Result |
| --- | --- | --- | --- |
| 1. Submit | developer | `POST /v1/inference-jobs` | `202` + `job_id`, `result_id`; one job unit + N transaction units charged |
| 2. Replay | developer | same request + same `Idempotency-Key` | `202`, same job, `Idempotent-Replayed: true`, nothing charged |
| 3. Claim | worker | `POST /v1/worker/jobs/claim` | the job payload + lease (`owner`, `generation`) |
| 4. Renew | worker | `POST /v1/worker/jobs/{job_id}/lease` | `200`, or `409 LEASE_LOST` if fenced out |
| 5. Submit | worker | `POST /v1/worker/jobs/{job_id}/result` | kernel-validated envelope; job reaches a terminal state |
| 6. Poll | developer | `GET /v1/jobs/{job_id}` | `COMPLETED` / `FAILED` / `RETRY_WAIT` (never a verdict — that is the result) |
| 7. Read | developer | `GET /v1/results/{result_id}` | the authoritative kernel outcome (`VERIFIED` / `REVIEW_REQUIRED` / …) |

Rules that hold on every step: the worker proves its lease (`owner` +
`generation`) on commit, so a stale worker cannot overwrite a newer one; the
kernel is the final authority and no model output can make a transaction
`VERIFIED`; a duplicate result submission returns the stored envelope without
re-running the kernel; and the server uses its own stored `raw_input`, never a
client-supplied one.

---

## 12. Owner management and usage reporting

Owner-plane operations, all with `X-Platrixa-Management-Token`:

| Operation | Route |
| --- | --- |
| Provision a tenant | `POST /v1/developer/tenants` |
| List / rotate / revoke customer keys | §2 tables |
| Recover a lost customer key | §2.1 |
| Issue / list / revoke worker credentials | §2.2 |
| Adjust job and transaction ceilings | §2.3 |
| Read the quota audit trail | §2.3 |
| Queue depth and lease-derived workers | `GET /v1/owner/queue/status` |
| Per-tenant usage and quota consumption | `GET /v1/owner/usage` |

Usage is reported by `GET /v1/usage` (tenant key) and
`GET /v1/owner/usage` (owner). The two meters — jobs and accounting
transactions — are never interchangeable; §9 defines every field, what is
charged, what a replay costs and which windows are used.
