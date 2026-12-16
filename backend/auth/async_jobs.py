"""Durable async document jobs + webhook endpoint registry (Phase 5E).

Storage lives in the SAME metering PostgreSQL store as the Phase 16 gate
and the Phase 5C idempotency records — one durable store for the whole
developer API, no second infrastructure.

Job lifecycle (all states are real engine outcomes; completion is never
equated to VERIFIED):

    POST /v1/documents            GET /v1/jobs/{job_id}
        ↓ 202 (job created,         ↓ QUEUED / PROCESSING / COMPLETED
          quota reserved)             / FAILED (verbatim engine state)
        ↓
    in-process worker: claim_next_job (FOR UPDATE SKIP LOCKED + lease)
        ↓
    EXISTING document pipeline (DocumentProcessor → Kernel) — reused,
    never replaced; the worker adds no financial logic
        ↓
    COMPLETED (5D envelope stored verbatim, retrievable via
    GET /v1/results/{result_id}) or FAILED (error envelope + retryable).

Durability contract (honest):
  * Jobs live in PostgreSQL — a process restart never erases a submitted
    job. QUEUED jobs are picked up again; a job whose worker died
    mid-flight is recovered after its lease expires and reprocessed.
  * Delivery of results is via polling; no distributed queue exists in
    this deployment, so webhook delivery is a best-effort in-process
    foundation (single attempt, signed, documented) — NOT an
    at-least-once production guarantee.
  * Exactly-once execution is NOT promised (same as Phase 5C).

Security boundary (mirrors backend.auth.gate / idempotency):
  * Job rows are tenant-scoped; every read path filters by tenant_id, so
    no cross-tenant read exists.
  * Webhook secrets are stored SHA-256-hashed only; the plaintext secret
    is returned exactly once at registration and never logged or stored.
  * No financial logic in this module — it never interprets a document.
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from backend.auth import queue_capacity

logger = logging.getLogger("platrixa.api")

# ---------------------------------------------------------------------------
# Request-scoped visitor identity (Phase 1B V2 ownership enforcement)
# ---------------------------------------------------------------------------
# The edge proxy sets ``x-platrixa-visitor-id`` from the HttpOnly visitor
# cookie; api/main.py binds it here for the lifetime of one request. Worker
# and developer paths never bind a scope, so they keep the pre-existing
# tenant-only behaviour exactly.
_VISITOR_SCOPE: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "platrixa_visitor_scope", default=None
)


def set_visitor_scope(visitor_id: Optional[str]):
    """Bind the verified website visitor id for THIS request/task."""
    return _VISITOR_SCOPE.set(visitor_id)


def reset_visitor_scope(token) -> None:
    """Restore the previous visitor scope (call in a ``finally``)."""
    _VISITOR_SCOPE.reset(token)


def current_visitor_scope() -> Optional[str]:
    """The bound website visitor id, or None for developer/worker callers."""
    return _VISITOR_SCOPE.get()


# Worker lease: a PROCESSING job whose lease expired is considered
# orphaned (worker crashed) and is claimed again for reprocessing.
JOB_LEASE_SECONDS = 120

# Phase 5K retry policy (5K §10). THESE ARE ENGINEERING DEFAULTS, NOT
# MEASURED PRODUCTION VALUES — they must be tuned against real traffic
# before being treated as capacity numbers.
#
#   initial delay  : RETRY_BASE_DELAY_SECONDS
#   backoff        : exponential, RETRY_BACKOFF_FACTOR per attempt
#   maximum delay  : RETRY_MAX_DELAY_SECONDS (ceiling)
#   max attempts   : RETRY_MAX_ATTEMPTS (per job, stored in the row)
#
# Deliberately conservative: a deterministic user-input failure is NEVER
# retried, so the budget only ever applies to infrastructure conditions.
RETRY_BASE_DELAY_SECONDS = 5
RETRY_BACKOFF_FACTOR = 2
RETRY_MAX_DELAY_SECONDS = 300
RETRY_MAX_ATTEMPTS = 3

# Lease renewal cadence: renew at a third of the lease, so two
# consecutive renewal failures are still absorbed before expiry.
LEASE_RENEW_FRACTION = 3.0

# Outbound inference (device) jobs get their OWN, CONFIGURABLE lease.
#
# This is a PROVISIONAL ENGINEERING DEFAULT, not a measured production value.
# The device model runs off-process, so the correct lease depends on device
# hardware that Platrixa cannot observe; no number here is claimed to be
# production-proven. The default deliberately REUSES the existing document
# lease rather than inventing a fresh figure — a deployment that has measured
# its device must tune it with PLATRIXA_INFERENCE_LEASE_SECONDS.
#
# Why a lease is safe even when inference is slow: the worker heartbeats
# (renewing at LEASE_RENEW_FRACTION of the lease), so a legitimately long
# inference is never re-claimed; and a lease that IS lost can never commit
# (the fencing generation must still match). A larger value trades faster
# crash recovery for fewer duplicate inferences.
INFERENCE_LEASE_ENV_VAR = "PLATRIXA_INFERENCE_LEASE_SECONDS"


def inference_lease_seconds() -> int:
    """Lease used for inference (device) jobs — configurable, provisional.

    Returns ``PLATRIXA_INFERENCE_LEASE_SECONDS`` when it is a positive
    integer, else the shared document lease default (``JOB_LEASE_SECONDS``).
    A malformed/zero value is logged and ignored rather than accepted, so a
    typo cannot create an unusable (zero-length) lease.
    """
    raw = (os.getenv(INFERENCE_LEASE_ENV_VAR, "") or "").strip()
    if not raw:
        return JOB_LEASE_SECONDS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "invalid %s=%r; using the default lease %ds",
            INFERENCE_LEASE_ENV_VAR, raw[:20], JOB_LEASE_SECONDS,
        )
        return JOB_LEASE_SECONDS
    if value <= 0:
        logger.warning(
            "non-positive %s=%d; using the default lease %ds",
            INFERENCE_LEASE_ENV_VAR, value, JOB_LEASE_SECONDS,
        )
        return JOB_LEASE_SECONDS
    return value


def retry_backoff_seconds(attempt: int) -> int:
    """Deterministic bounded exponential backoff for a 1-based attempt."""
    try:
        n = max(1, int(attempt))
    except (TypeError, ValueError):
        n = 1
    delay = RETRY_BASE_DELAY_SECONDS * (RETRY_BACKOFF_FACTOR ** (n - 1))
    return int(min(delay, RETRY_MAX_DELAY_SECONDS))


def classify_failure(*, error_code: Optional[str], api_status: Optional[str]) -> bool:
    """Is this failure worth retrying? (5K §9)

    Deterministic and explicit — NEVER inferred from an HTTP status alone.
    The rule is: a failure is retryable ONLY when the outcome is still
    unknown because an infrastructure dependency was unavailable. A
    deterministic user-input outcome (invalid input, unsupported
    capability, grounding/schema rejection, authentication failure) is
    permanently NOT retryable, because retrying it can only ever produce
    the same answer.

    Reuses the existing Platrixa status/reason-code vocabulary
    (``api.status``) rather than inventing a parallel scheme.
    """
    from api.status import STATUS_INVALID_INPUT, STATUS_UNSUPPORTED

    # Permanent: the request itself is the problem.
    if api_status in (STATUS_INVALID_INPUT, STATUS_UNSUPPORTED):
        return False
    if error_code in PERMANENT_ERROR_CODES:
        return False
    # Infrastructure: the outcome is genuinely unknown right now.
    if error_code in RETRYABLE_ERROR_CODES:
        return True
    # Unknown code: fail safe toward NOT retrying, so a new deterministic
    # rejection can never spin in a retry loop.
    return False


# Error codes that mean "infrastructure was unavailable" — the job's
# outcome is unknown and a later attempt may genuinely differ.
RETRYABLE_ERROR_CODES = frozenset({
    "PROVIDER_UNAVAILABLE",
    "MODEL_UNAVAILABLE",
    "METERING_UNAVAILABLE",
    "ASYNC_UNAVAILABLE",
    "INTERNAL_ERROR",
    "RESULT_PENDING",
})

# Error codes that are permanently the caller's fault.
PERMANENT_ERROR_CODES = frozenset({
    "INPUT_INVALID",
    "INPUT_MISSING",
    "INPUT_AMBIGUOUS",
    "REQUEST_MALFORMED",
    "REQUEST_TOO_LARGE",
    "FILE_EMPTY",
    "FILE_TYPE_UNSUPPORTED",
    "FILE_TOO_LARGE",
    "FILE_NAME_MISSING",
    "CONTENT_TYPE_UNSUPPORTED",
    "UNAUTHORIZED",
    "VALIDATION_FAILED",
    "GROUNDING_FAILED",
    "BATCH_EMPTY",
    "BATCH_TOO_LARGE",
    "BATCH_ITEM_INVALID",
    "BATCH_ITEM_ID_INVALID",
    "BATCH_DUPLICATE_ITEM_ID",
    "JOB_NOT_FOUND",
    "RESULT_NOT_FOUND",
})

_WORKER_ID: Optional[str] = None


def _default_worker_id() -> str:
    """Stable per-process worker identity used as the lease owner."""
    global _WORKER_ID
    if _WORKER_ID is None:
        _WORKER_ID = f"w_{secrets.token_hex(6)}"
    return _WORKER_ID


def worker_id() -> str:
    """This process's worker identity (stable for the process lifetime)."""
    return _default_worker_id()

# The documented webhook signature scheme (Stripe-style):
#   Platrixa-Signature: t=<unix_seconds>,v1=<hex hmac-sha256>
SIGNATURE_TOLERANCE_SECONDS = 300  # verifier-side replay window

# Event vocabulary (closed; deterministic mapping from terminal status).
EVENT_PROCESSING = "document.processing"
EVENT_COMPLETED = "document.completed"
EVENT_REVIEW_REQUIRED = "document.review_required"
EVENT_UNSUPPORTED = "document.unsupported"
EVENT_FAILED = "document.failed"
ALL_EVENTS = (
    EVENT_PROCESSING,
    EVENT_COMPLETED,
    EVENT_REVIEW_REQUIRED,
    EVENT_UNSUPPORTED,
    EVENT_FAILED,
)

EVENT_BY_API_STATUS = {
    "VERIFIED": EVENT_COMPLETED,
    "REVIEW_REQUIRED": EVENT_REVIEW_REQUIRED,
    "UNSUPPORTED": EVENT_UNSUPPORTED,
    "INVALID_INPUT": EVENT_FAILED,
    "FAILED": EVENT_FAILED,
}


class AsyncStoreUnavailableError(Exception):
    """Async job/webhook store unavailable while operating (fail closed)."""


# Webhook signing secrets are sealed at rest (the worker must recover the
# plaintext to sign deliveries, so a one-way hash is not enough). The
# sealing key comes from server configuration ONLY:
#   PLATRIXA_WEBHOOK_SIGNING_KEY  (required to register endpoints)
# Scheme: SHA-256-CTR stream seal — keystream blocks are
#   SHA256(key || nonce || counter_be32)
# XORed with the plaintext; nonce is per-record CSPRNG. This is a
# stdlib-only authenticated-confidentiality-*partial* design (integrity
# is provided by the DB trust boundary, confidentiality by the seal);
# documented honestly in docs/HOSTED_API.md.
WEBHOOK_SEALING_ENV_VAR = "PLATRIXA_WEBHOOK_SIGNING_KEY"


def webhook_signing_configured() -> bool:
    return bool((os.getenv(WEBHOOK_SEALING_ENV_VAR, "") or "").strip())


def _seal_keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """LEGACY v1 keystream — RETAINED FOR REFERENCE ONLY.

    Security hardening (audit M-03, 2026-09-29): this SHA256 counter-mode
    XOR keystream is UNAUTHENTICATED. It is malleable — flipping bit n of
    the ciphertext flips bit n of the plaintext — and unsealing detects
    nothing. It is no longer used to protect webhook signing secrets.

    Kept ONLY so the v1 refusal path is readable and testable. Do not use
    it for new data.
    """
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(
            key + nonce + counter.to_bytes(4, "big")
        ).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


_SEAL_VERSION = "v2"


def _seal_key() -> bytes:
    """Derive a 32-byte AES key from the configured signing key.

    The configured value is an arbitrary operator string, not a 32-byte
    key, so it is stretched with HKDF-SHA256 into a fixed-length key. HKDF
    is a standard primitive from the ``cryptography`` library; this
    repository does not implement a custom KDF.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    raw = (os.getenv(WEBHOOK_SEALING_ENV_VAR, "") or "").strip()
    if not raw:
        raise AsyncStoreUnavailableError("webhook signing key not configured")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"platrixa-webhook-secret-seal-v2",
    ).derive(raw.encode("utf-8"))


def seal_webhook_secret(plain: str) -> str:
    """
    Seal a webhook signing secret for at-rest storage.

    Uses AES-256-GCM (an AEAD): the ciphertext carries an authentication
    tag, so any modification is detected BEFORE the plaintext is accepted.
    Format: ``v2:<base64url(nonce || ciphertext || tag)>``.

    Replaces the unauthenticated XOR scheme of audit M-03, where a one-bit
    ciphertext edit yielded a well-formed but wrong signing secret.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = _seal_key()
    nonce = secrets.token_bytes(12)          # 96-bit nonce, unique per seal
    blob = nonce + AESGCM(key).encrypt(nonce, plain.encode("utf-8"), None)
    return f"{_SEAL_VERSION}:{base64.urlsafe_b64encode(blob).decode('ascii')}"


def unseal_webhook_secret(sealed: str) -> str:
    """
    Recover a sealed webhook signing secret (worker-side signing).

    FAILS CLOSED on a malformed blob, an unsupported version, or a failed
    AEAD authentication tag (tampered ciphertext).

    MIGRATION NOTE (audit M-03): legacy ``v1`` blobs used an unauthenticated
    XOR scheme and therefore cannot be verified. They are REFUSED rather
    than accepted, because accepting them would silently restore the
    malleability this change removes. A v1 webhook secret must be
    re-registered (POST /v1/webhook-endpoints) to obtain a v2 seal. The
    consequence is bounded: webhook DELIVERY is best-effort by design and a
    refused seal is logged, never raised into the job path.
    """
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = _seal_key()
    try:
        version, payload = sealed.split(":", 1)
    except Exception as exc:
        raise AsyncStoreUnavailableError("webhook secret seal corrupt") from exc

    if version != _SEAL_VERSION:
        if version == "v1":
            raise AsyncStoreUnavailableError(
                "legacy v1 webhook secret seal cannot be authenticated; "
                "re-register the webhook endpoint to migrate to v2"
            )
        raise AsyncStoreUnavailableError("unsupported seal version")

    try:
        blob = base64.urlsafe_b64decode(payload.encode("ascii"))
    except Exception as exc:
        raise AsyncStoreUnavailableError("webhook secret seal corrupt") from exc

    if len(blob) < 12:
        raise AsyncStoreUnavailableError("webhook secret seal corrupt")

    nonce, ct_and_tag = blob[:12], blob[12:]
    try:
        return AESGCM(key).decrypt(nonce, ct_and_tag, None).decode("utf-8")
    except InvalidTag as exc:
        raise AsyncStoreUnavailableError(
            "webhook secret seal failed authentication — ciphertext was "
            "modified or was sealed under a different key"
        ) from exc
    except Exception as exc:
        raise AsyncStoreUnavailableError("webhook secret seal corrupt") from exc


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------





_DDL = """
CREATE TABLE IF NOT EXISTS platrixa_async_jobs (
    job_id        VARCHAR(64)  NOT NULL,
    tenant_id     VARCHAR(64)  NOT NULL,
    result_id     VARCHAR(64)  NOT NULL,
    request_hash  VARCHAR(64)  NOT NULL,
    status        VARCHAR(16)  NOT NULL DEFAULT 'QUEUED',
    kind          VARCHAR(16)  NOT NULL DEFAULT 'document',
    request_json  TEXT         NOT NULL,
    result_json   TEXT,
    http_status   INTEGER,
    error_json    TEXT,
    retryable     BOOLEAN      NOT NULL DEFAULT false,
    request_id    VARCHAR(128),
    lease_expires_at TIMESTAMPTZ,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id)
);
CREATE INDEX IF NOT EXISTS idx_async_jobs_tenant ON platrixa_async_jobs (tenant_id);
-- Job history (GET /v1/jobs): the listing is TENANT-scoped and keyset-ordered
-- (created_at DESC, job_id DESC). This index serves both the tenant predicate
-- and the ordering, so a page never scans the whole table. It references only
-- pre-existing columns, so it is safe to create on an upgraded store.
CREATE INDEX IF NOT EXISTS idx_async_jobs_tenant_cursor
    ON platrixa_async_jobs (tenant_id, created_at DESC, job_id DESC);
CREATE INDEX IF NOT EXISTS idx_async_jobs_status ON platrixa_async_jobs (status, created_at);
CREATE INDEX IF NOT EXISTS idx_async_jobs_result ON platrixa_async_jobs (result_id);
-- NOTE: the kind index is created by _MIGRATION_INFERENCE (after its
-- ADD COLUMN), never here: this DDL block runs against an ALREADY EXISTING
-- table on an upgraded store, where CREATE TABLE IF NOT EXISTS is a no-op and
-- an index on the not-yet-added column would abort startup.
CREATE TABLE IF NOT EXISTS platrixa_webhook_endpoints (
    webhook_id    VARCHAR(64) NOT NULL,
    tenant_id     VARCHAR(64) NOT NULL,
    url           TEXT        NOT NULL,
    events        TEXT        NOT NULL,
    secret_sealed TEXT        NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (webhook_id)
);
CREATE INDEX IF NOT EXISTS idx_webhook_endpoints_tenant ON platrixa_webhook_endpoints (tenant_id);
CREATE TABLE IF NOT EXISTS platrixa_webhook_deliveries (
    delivery_id  VARCHAR(80) NOT NULL,
    job_id       VARCHAR(64) NOT NULL,
    tenant_id    VARCHAR(64) NOT NULL,
    webhook_id   VARCHAR(64) NOT NULL,
    event        VARCHAR(48) NOT NULL,
    status       VARCHAR(16) NOT NULL DEFAULT 'PENDING',
    attempt_count INTEGER    NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ,
    last_attempt_at  TIMESTAMPTZ,
    last_http_status INTEGER,
    last_error     TEXT,
    delivered_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (delivery_id)
);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_pending
    ON platrixa_webhook_deliveries (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_job
    ON platrixa_webhook_deliveries (job_id);
CREATE TABLE IF NOT EXISTS platrixa_batch_transactions (
    job_id            VARCHAR(64)  NOT NULL,
    tenant_id         VARCHAR(64)  NOT NULL,
    batch_index       INTEGER      NOT NULL,
    transaction_id    VARCHAR(64)  NOT NULL,
    status            VARCHAR(24)  NOT NULL DEFAULT 'PENDING',
    api_status        VARCHAR(24),
    engine_status     VARCHAR(32),
    error_code        VARCHAR(64),
    prior_state_hash  VARCHAR(64),
    state_hash        VARCHAR(64),
    state_summary     TEXT,
    result_json       TEXT,
    http_status       INTEGER,
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, transaction_id)
);
CREATE INDEX IF NOT EXISTS idx_batch_transactions_tenant
    ON platrixa_batch_transactions (tenant_id, job_id);
CREATE INDEX IF NOT EXISTS idx_batch_transactions_status
    ON platrixa_batch_transactions (job_id, status);
"""

# Phase 5K additive migration. The _DDL above is the fresh-install shape;
# this runs on stores created before 5K and is idempotent, so an upgraded
# deployment converges to the same schema as a fresh one.
#
#   lease_owner      — worker identity that currently owns the job
#   lease_generation — monotonic fencing token, bumped on EVERY claim.
#                     A commit is accepted only when both still match, so
#                     a worker that lost the lease can never publish.
#   attempt_count    — bounded retry budget (5K §10)
#   max_attempts     — the budget itself, stored per job
#   next_attempt_at  — backoff gate; a job is not claimable before this
#
# The result uniqueness constraint (5K §11) is created separately in
# _ensure_result_uniqueness, because building a unique index over an
# existing table fails if duplicates are already present.
_MIGRATION_5K = [
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "lease_owner VARCHAR(128)",
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "lease_generation BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "attempt_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "max_attempts INTEGER NOT NULL DEFAULT 3",
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "next_attempt_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS idx_async_jobs_claimable ON "
    "platrixa_async_jobs (status, next_attempt_at, created_at)",
]

# Outbound-inference-bridge additive migration. Same mechanism and same
# idempotence as _MIGRATION_5K above (ADD COLUMN IF NOT EXISTS / CREATE INDEX
# IF NOT EXISTS, applied once per store URL in _session_factory), so an
# upgraded deployment converges to the fresh-install shape and re-running it
# is a no-op.
#
#   kind — job-kind discriminator. NOT NULL DEFAULT 'document', so every row
#          that existed before this migration (and every caller that does not
#          pass a kind) remains a DOCUMENT job byte-for-byte. The inference
#          worker claims only kind='inference' and the document worker only
#          kind='document', so the two queues share one durable store without
#          ever consuming each other's work.
_MIGRATION_INFERENCE = [
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "kind VARCHAR(16) NOT NULL DEFAULT 'document'",
    "CREATE INDEX IF NOT EXISTS idx_async_jobs_kind_claimable ON "
    "platrixa_async_jobs (kind, status, next_attempt_at, created_at)",
]

# The closed job-kind vocabulary. An unknown kind is not accepted by
# create_job (fail closed) — a typo must not create an unclaimable row.
JOB_KIND_DOCUMENT = "document"
JOB_KIND_INFERENCE = "inference"
JOB_KINDS = (JOB_KIND_DOCUMENT, JOB_KIND_INFERENCE)

# Durable pending-capacity migration (Phase 1B correction).
#
#   capacity_held — TRUE from INSERT until the job reaches a TERMINAL state.
#                   Pending capacity is DERIVED from this column
#                   (SELECT count(*) ... WHERE capacity_held = TRUE), so the
#                   job table stays the single source of truth: there is no
#                   second counter to drift, and a process restart cannot
#                   lose accounting.
#
# The backfill is required for stores created before this column existed:
# ADD COLUMN ... DEFAULT TRUE marks EVERY historical row as holding capacity,
# including COMPLETED/FAILED rows, which would permanently shrink the queue.
# The UPDATE is idempotent and converges an upgraded store to the same shape
# a fresh install has.

# Phase 1B V2 — visitor ownership columns. The canonical DDL lives in
# backend/database/platrixa_visitor_schema.sql, but nothing on the store's own
# startup path applied it: production only has these columns because the file
# was run out of band. On a fresh database — a new environment, or a backup
# restored into a clean instance — create_job therefore failed with
# ProgrammingError: column "visitor_id" of relation "platrixa_async_jobs" does
# not exist, and every job creation returned 503 ASYNC_UNAVAILABLE.
#
# These statements are the DDL half of that file only — idempotent, and
# deliberately WITHOUT its data-backfill UPDATEs, so the schema-ensure path
# never writes rows.
_MIGRATION_VISITOR_SCOPE = [
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS visitor_id UUID NULL",
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "owner_type VARCHAR(32) NULL DEFAULT 'legacy'",
    "CREATE INDEX IF NOT EXISTS idx_paj_visitor_tenant "
    "ON platrixa_async_jobs (visitor_id, tenant_id) WHERE visitor_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_paj_tenant_visitor_status "
    "ON platrixa_async_jobs (tenant_id, visitor_id, status) WHERE visitor_id IS NOT NULL",
]

# Multi-transaction batch migration (additive, idempotent — same mechanism as
# every migration above, so an upgraded store converges to the fresh shape).
#
#   batch_mode        — 'single' (every pre-existing row), 'independent' or
#                       'ordered'. The DEFAULT keeps every historical job
#                       byte-for-byte a single-transaction job.
#   transaction_count — 1 for every pre-existing row.
#
# The batch transaction table itself is created by _DDL above (CREATE TABLE IF
# NOT EXISTS is safe on an existing store because it is a NEW table, not a new
# column on an existing one).
_MIGRATION_BATCH = [
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "batch_mode VARCHAR(16) NOT NULL DEFAULT 'single'",
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "transaction_count INTEGER NOT NULL DEFAULT 1",
    "CREATE TABLE IF NOT EXISTS platrixa_batch_transactions ("
    " job_id VARCHAR(64) NOT NULL, tenant_id VARCHAR(64) NOT NULL, "
    " batch_index INTEGER NOT NULL, transaction_id VARCHAR(64) NOT NULL, "
    " status VARCHAR(24) NOT NULL DEFAULT 'PENDING', api_status VARCHAR(24), "
    " engine_status VARCHAR(32), error_code VARCHAR(64), "
    " prior_state_hash VARCHAR(64), state_hash VARCHAR(64), state_summary TEXT, "
    " result_json TEXT, http_status INTEGER, "
    " created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
    " updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
    " PRIMARY KEY (job_id, transaction_id))",
    "CREATE INDEX IF NOT EXISTS idx_batch_transactions_tenant "
    "ON platrixa_batch_transactions (tenant_id, job_id)",
    "CREATE INDEX IF NOT EXISTS idx_batch_transactions_status "
    "ON platrixa_batch_transactions (job_id, status)",
]

_MIGRATION_QUEUE_CAPACITY = [
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "capacity_held BOOLEAN NOT NULL DEFAULT TRUE",
    "UPDATE platrixa_async_jobs SET capacity_held = FALSE "
    "WHERE capacity_held = TRUE AND status IN ('COMPLETED', 'FAILED')",
    "CREATE INDEX IF NOT EXISTS idx_async_jobs_capacity_held ON "
    "platrixa_async_jobs (capacity_held, tenant_id) WHERE capacity_held",
]

# Worker presence is an observational heartbeat, separate from job leases.
# The existing outbound worker already sends X-Platrixa-Worker-Id on every
# claim/renewal, so recording a heartbeat needs no device change. It stores
# no credential and no transaction content.
_MIGRATION_WORKER_HEARTBEATS = [
    (
        "CREATE TABLE IF NOT EXISTS platrixa_worker_heartbeats ("
        " tenant_id VARCHAR(64) NOT NULL,"
        " worker_id VARCHAR(128) NOT NULL,"
        " last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " PRIMARY KEY (tenant_id, worker_id))"
    ),
    "CREATE INDEX IF NOT EXISTS idx_worker_heartbeats_last_seen "
    "ON platrixa_worker_heartbeats (last_seen_at)",
]

# Multi-tenant shared-runner observability. Two additions, both additive:
#   * inference_latency_ms on the job row, recorded when the worker supplies
#     the measured model duration on a result submission (nullable: legacy
#     workers simply do not send it);
#   * a per-worker runtime status row that separates heartbeat liveness from
#     model availability and verified inference execution. No tenant input,
#     credential, or transaction text is stored here.
_MIGRATION_WORKER_RUNTIME = [
    "ALTER TABLE platrixa_async_jobs ADD COLUMN IF NOT EXISTS "
    "inference_latency_ms INTEGER",
    (
        "CREATE TABLE IF NOT EXISTS platrixa_worker_runtime_status ("
        " worker_id VARCHAR(128) PRIMARY KEY,"
        " credential_id VARCHAR(64) NULL,"
        " auth_mode VARCHAR(32) NOT NULL DEFAULT 'unknown',"
        " tenant_scopes TEXT NOT NULL DEFAULT '',"
        " state VARCHAR(48) NOT NULL DEFAULT '',"
        " model_ready BOOLEAN NULL,"
        " model_reason VARCHAR(200) NULL,"
        " model_ids TEXT NULL,"
        " inference_state VARCHAR(24) NOT NULL DEFAULT 'unknown',"
        " last_inference_ok BOOLEAN NULL,"
        " last_inference_at TIMESTAMPTZ NULL,"
        " last_latency_ms INTEGER NULL,"
        " last_error_code VARCHAR(64) NULL,"
        " last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    ),
    "CREATE INDEX IF NOT EXISTS idx_worker_runtime_last_seen "
    "ON platrixa_worker_runtime_status (last_seen_at)",
]

# Heartbeat freshness: the worker polls NO_WORK every few seconds and renews
# a processing lease every lease/3 seconds (default 40 s). 90 s tolerates two
# missed renewals without falsely declaring a busy worker offline.
WORKER_HEARTBEAT_ENV_VAR = "PLATRIXA_WORKER_HEARTBEAT_SECONDS"
WORKER_HEARTBEAT_DEFAULT_SECONDS = 90


def worker_heartbeat_seconds() -> int:
    raw = (os.getenv(WORKER_HEARTBEAT_ENV_VAR, "") or "").strip()
    if not raw:
        return WORKER_HEARTBEAT_DEFAULT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "invalid %s; using the default heartbeat window %ds",
            WORKER_HEARTBEAT_ENV_VAR, WORKER_HEARTBEAT_DEFAULT_SECONDS,
        )
        return WORKER_HEARTBEAT_DEFAULT_SECONDS
    if value < 10 or value > 3600:
        logger.warning(
            "out-of-range %s=%d; using the default heartbeat window %ds",
            WORKER_HEARTBEAT_ENV_VAR, value, WORKER_HEARTBEAT_DEFAULT_SECONDS,
        )
        return WORKER_HEARTBEAT_DEFAULT_SECONDS
    return value


def async_configured() -> bool:
    """Async documents require the durable store (the metering store)."""
    from backend.auth.gate import METERING_ENV_VAR

    return bool((os.getenv(METERING_ENV_VAR, "") or "").strip())


METERING_ENV_VAR = "PLATRIXA_METERING_DATABASE_URL"


def _session_factory():
    """Sessionmaker over the metering store with the schema ensured once.

    Phase 5I (audit C3): this store previously kept its OWN engine cache
    with the same lookup-raw/store-normalized defect ``gate.py`` already
    documented and fixed (2026-09-29 incident: 132 engines under the
    40-thread suite, connection-cap exhaustion, spurious fail-closed
    503s). The async store now delegates to the gate's single canonical,
    locked, normalize-first cache — one engine per process per store
    URL, never a third implementation.
    """
    url = (os.getenv(METERING_ENV_VAR, "") or "").strip()
    if not url:
        raise AsyncStoreUnavailableError("async store not configured")

    from backend.auth.gate import _session_factory as _canonical_factory

    if url not in _schema_ensured:
        from sqlalchemy import create_engine, text

        ddl_url = (
            url.replace("postgresql://", "postgresql+psycopg2://", 1)
            if url.startswith("postgresql://")
            else url
        )
        try:
            engine = create_engine(ddl_url, future=True)
            with engine.begin() as conn:
                conn.execute(text(_DDL))
                for stmt in _MIGRATION_VISITOR_SCOPE:
                    conn.execute(text(stmt))
                for stmt in _MIGRATION_5K:
                    conn.execute(text(stmt))
                for stmt in _MIGRATION_INFERENCE:
                    conn.execute(text(stmt))
                for stmt in _MIGRATION_QUEUE_CAPACITY:
                    conn.execute(text(stmt))
                for stmt in _MIGRATION_BATCH:
                    conn.execute(text(stmt))
                for stmt in _MIGRATION_WORKER_HEARTBEATS:
                    conn.execute(text(stmt))
                for stmt in _MIGRATION_WORKER_RUNTIME:
                    conn.execute(text(stmt))
                _ensure_result_uniqueness(conn)
        except Exception as exc:
            raise AsyncStoreUnavailableError("async store unavailable") from exc
        finally:
            try:
                engine.dispose()
            except Exception:
                pass
        _schema_ensured.add(url)
    try:
        return _canonical_factory()
    except Exception as exc:
        raise AsyncStoreUnavailableError("async store unavailable") from exc


_schema_ensured: set = set()


def record_worker_heartbeat(tenant_id: str, worker_id: str) -> bool:
    """Record that a worker is alive for this tenant (no job content stored).

    Best-effort observability: a heartbeat failure must never break job
    claim, lease renewal or result submission. Returns True when written.
    """
    tenant_id = (tenant_id or "").strip()
    worker_id = (worker_id or "").strip()
    if not tenant_id or not worker_id or len(worker_id) > 128:
        return False
    try:
        from sqlalchemy import text

        SessionLocal = _session_factory()
        with SessionLocal() as session:
            session.execute(
                text(
                    "INSERT INTO platrixa_worker_heartbeats "
                    "(tenant_id, worker_id, last_seen_at) VALUES (:t, :w, now()) "
                    "ON CONFLICT (tenant_id, worker_id) DO UPDATE "
                    "SET last_seen_at = now()"
                ),
                {"t": tenant_id, "w": worker_id},
            )
            session.commit()
        return True
    except Exception as exc:  # observability must not fail the worker request
        logger.warning("worker heartbeat not recorded: %s", type(exc).__name__)
        return False


def worker_presence(
    tenant_id: Optional[str] = None,
    *,
    fresh_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """Return worker liveness and lease state without exposing job content.

    Online means either a fresh heartbeat from an existing worker call OR a
    live (unexpired) lease on a PROCESSING inference job. An expired lease
    with no fresh heartbeat is listed as offline, never as available.
    """
    fresh = int(fresh_seconds or worker_heartbeat_seconds())
    if not fresh:
        fresh = worker_heartbeat_seconds()
    result: Dict[str, Any] = {
        "available": False,
        "online_workers": 0,
        "processing_workers": 0,
        "expired_workers": 0,
        "stale_workers": 0,
        "heartbeat_fresh_seconds": fresh,
        "source": "heartbeat_or_live_lease",
        "reason": "no active inference worker",
        "workers": [],
    }
    if not async_configured():
        result["reason"] = "async store not configured"
        return result
    try:
        from sqlalchemy import text

        SessionLocal = _session_factory()
        with SessionLocal() as session:
            params: Dict[str, Any] = {"fresh": fresh}
            tenant_filter = ""
            if tenant_id is not None:
                tenant_filter = " AND tenant_id = :tenant_id"
                params["tenant_id"] = tenant_id
            beats = session.execute(
                text(
                    "SELECT tenant_id, worker_id, last_seen_at, "
                    "       (last_seen_at >= now() - make_interval(secs => :fresh)) AS fresh "
                    "FROM platrixa_worker_heartbeats "
                    "WHERE true" + tenant_filter
                ),
                params,
            ).mappings().all()
            leases = session.execute(
                text(
                    "SELECT tenant_id, lease_owner AS worker_id, "
                    "       count(*) FILTER (WHERE lease_expires_at > now()) AS live_processing, "
                    "       count(*) FILTER (WHERE lease_expires_at <= now() OR lease_expires_at IS NULL) AS expired_processing, "
                    "       max(updated_at) AS last_seen, "
                    "       min(lease_expires_at) FILTER (WHERE lease_expires_at > now()) AS next_expiry "
                    "FROM platrixa_async_jobs "
                    "WHERE status = 'PROCESSING' AND lease_owner IS NOT NULL "
                    "  AND kind = 'inference'" + tenant_filter +
                    " GROUP BY tenant_id, lease_owner"
                ),
                params,
            ).mappings().all()
    except Exception as exc:
        logger.warning("worker presence unavailable: %s", type(exc).__name__)
        result["reason"] = "worker presence store unavailable"
        return result

    rows: Dict[tuple, Dict[str, Any]] = {}
    for beat in beats:
        key = (str(beat["tenant_id"]), str(beat["worker_id"]))
        rows[key] = {
            "worker_id": key[1],
            "online": bool(beat["fresh"]),
            "processing": 0,
            "expired_leases": 0,
            "last_seen": beat["last_seen_at"].isoformat() if beat["last_seen_at"] else None,
            "next_lease_expiry": None,
            "lease_state": "none",
        }
    for lease in leases:
        key = (str(lease["tenant_id"]), str(lease["worker_id"]))
        live = int(lease["live_processing"] or 0)
        expired = int(lease["expired_processing"] or 0)
        row = rows.setdefault(
            key,
            {
                "worker_id": key[1],
                "online": False,
                "processing": 0,
                "expired_leases": 0,
                "last_seen": None,
                "next_lease_expiry": None,
                "lease_state": "none",
            },
        )
        row["processing"] = live
        row["expired_leases"] = expired
        row["next_lease_expiry"] = (
            lease["next_expiry"].isoformat() if lease["next_expiry"] else None
        )
        lease_seen = lease["last_seen"].isoformat() if lease["last_seen"] else None
        if lease_seen and (not row["last_seen"] or lease_seen > row["last_seen"]):
            row["last_seen"] = lease_seen
        # A live lease proves an active worker even before the first heartbeat.
        row["online"] = bool(row["online"] or live > 0)
        row["lease_state"] = "live" if live > 0 else ("expired" if expired > 0 else "none")

    workers = sorted(rows.values(), key=lambda r: r["worker_id"])
    online = sum(1 for w in workers if w["online"])
    processing = sum(1 for w in workers if w["processing"] > 0)
    expired_workers = sum(1 for w in workers if w["expired_leases"] > 0)
    result.update(
        {
            "available": online > 0,
            "online_workers": online,
            "processing_workers": processing,
            "expired_workers": expired_workers,
            "stale_workers": len(workers) - online,
            "reason": None if online > 0 else "no active inference worker",
            "workers": workers,
        }
    )
    return result


# ---------------------------------------------------------------------------
# Shared-runner runtime status and operational metrics
# ---------------------------------------------------------------------------

WORKER_RUNTIME_STATES = {
    "STARTING",
    "READY",
    "WAITING_FOR_MODEL",
    "PROCESSING",
    "REPORTING",
    "BACKING_OFF",
    "FAILED",
    "STOPPED",
}


def _bounded_status_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def record_worker_status(
    *,
    worker_id: str,
    credential_id: Optional[str],
    auth_mode: str,
    tenant_scopes: Sequence[str],
    state: str,
    model_ready: Optional[bool],
    model_reason: str = "",
    model_ids: Sequence[str] = (),
    inference_state: str = "unknown",
    last_inference_ok: Optional[bool] = None,
    last_latency_ms: Optional[int] = None,
    last_error_code: Optional[str] = None,
    inference_performed: bool = False,
    reset_inference: bool = False,
) -> Dict[str, Any]:
    """Upsert one worker's operational status. No secrets or input text.

    A status post is a heartbeat, but it deliberately carries separate model
    and inference evidence so readiness never treats a heartbeat alone as
    proof that inference works.
    """
    worker_id = (worker_id or "").strip()
    if not worker_id or len(worker_id) > 128:
        raise ValueError("invalid worker_id")
    scopes = sorted({str(s).strip() for s in tenant_scopes if str(s).strip()})
    if len(scopes) > 100:
        raise ValueError("too many tenant scopes")
    state_value = str(state or "").strip().upper()
    if state_value not in WORKER_RUNTIME_STATES:
        state_value = "STARTING"
    inference_value = str(inference_state or "unknown").strip().lower()
    if inference_value not in ("unknown", "verified", "unavailable"):
        inference_value = "unknown"
    latency = None
    if isinstance(last_latency_ms, int) and not isinstance(last_latency_ms, bool) and last_latency_ms >= 0:
        latency = min(last_latency_ms, 86_400_000)
    model_list = sorted({str(m).strip() for m in (model_ids or ()) if str(m).strip()})[:20]

    from sqlalchemy import text

    SessionLocal = _session_factory()
    with SessionLocal() as session:
        with session.begin():
            row = session.execute(
                text(
                    "INSERT INTO platrixa_worker_runtime_status "
                    "(worker_id, credential_id, auth_mode, tenant_scopes, state, "
                    " model_ready, model_reason, model_ids, inference_state, "
                    " last_inference_ok, last_inference_at, last_latency_ms, "
                    " last_error_code, last_seen_at) "
                    "VALUES (:w, :c, :am, :sc, :st, :mr, :reason, :ids, :ist, :ok, "
                    "        CASE WHEN :perf THEN now() ELSE NULL END, :lat, :err, now()) "
                    "ON CONFLICT (worker_id) DO UPDATE SET "
                    " credential_id = EXCLUDED.credential_id, "
                    " auth_mode = EXCLUDED.auth_mode, "
                    " tenant_scopes = EXCLUDED.tenant_scopes, "
                    " state = EXCLUDED.state, "
                    " model_ready = EXCLUDED.model_ready, "
                    " model_reason = EXCLUDED.model_reason, "
                    " model_ids = EXCLUDED.model_ids, "
                    " inference_state = EXCLUDED.inference_state, "
                    " last_inference_ok = EXCLUDED.last_inference_ok, "
                    " last_inference_at = CASE "
                    "   WHEN :perf THEN now() "
                    "   WHEN :reset THEN NULL "
                    "   ELSE platrixa_worker_runtime_status.last_inference_at END, "
                    " last_latency_ms = EXCLUDED.last_latency_ms, "
                    " last_error_code = EXCLUDED.last_error_code, "
                    " last_seen_at = now() "
                    "RETURNING last_seen_at"
                ),
                {
                    "w": worker_id,
                    "c": (credential_id or None),
                    "am": _bounded_status_text(auth_mode, 32) or "unknown",
                    "sc": ",".join(scopes),
                    "st": state_value,
                    "mr": model_ready,
                    "reason": _bounded_status_text(model_reason, 200),
                    "ids": ",".join(model_list),
                    "ist": inference_value,
                    "ok": last_inference_ok,
                    "perf": bool(inference_performed),
                    "reset": bool(reset_inference),
                    "lat": latency,
                    "err": (_bounded_status_text(last_error_code, 64).upper() or None),
                },
            ).mappings().first()
    return {"worker_id": worker_id, "last_seen_at": row["last_seen_at"].isoformat() if row else None}


def worker_status_snapshot(*, fresh_seconds: Optional[int] = None) -> Dict[str, Any]:
    """Worker runtime status with explicit model and inference evidence.

    A fresh heartbeat marks the worker online. It does NOT mark inference
    functional. Inference is verified only when a fresh worker reports a
    successful inference after its last start.
    """
    fresh = int(fresh_seconds or worker_heartbeat_seconds())
    result: Dict[str, Any] = {
        "available": False,
        "fresh_seconds": fresh,
        "workers": [],
        "worker_available": False,
        "model_available": False,
        "inference_functional": False,
        "inference_evidence": "unknown",
    }
    if not async_configured():
        return result
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            rows = session.execute(
                text(
                    "SELECT worker_id, credential_id, auth_mode, tenant_scopes, state, "
                    " model_ready, model_reason, model_ids, inference_state, "
                    " last_inference_ok, last_inference_at, last_latency_ms, "
                    " last_error_code, last_seen_at, "
                    " (last_seen_at >= now() - make_interval(secs => :fresh)) AS fresh, "
                    " (last_inference_at IS NOT NULL AND "
                    "  last_inference_at >= now() - make_interval(secs => :fresh)) AS inference_fresh "
                    "FROM platrixa_worker_runtime_status "
                    "ORDER BY worker_id"
                ),
                {"fresh": fresh},
            ).mappings().all()
    except Exception as exc:
        logger.warning("worker status snapshot unavailable: %s", type(exc).__name__)
        return result

    workers: List[Dict[str, Any]] = []
    for r in rows:
        fresh_row = bool(r["fresh"])
        scopes = [s for s in str(r["tenant_scopes"] or "").split(",") if s]
        workers.append(
            {
                "worker_id": str(r["worker_id"]),
                "credential_id": r["credential_id"],
                "auth_mode": str(r["auth_mode"] or "unknown"),
                "tenant_scopes": scopes,
                "state": str(r["state"] or ""),
                "online": fresh_row,
                "model_ready": bool(r["model_ready"]) if fresh_row and r["model_ready"] is not None else None,
                "model_reason": r["model_reason"],
                "model_ids": [m for m in str(r["model_ids"] or "").split(",") if m],
                "inference_state": (
                    str(r["inference_state"]) if fresh_row else "unknown"
                ),
                "last_inference_ok": bool(r["last_inference_ok"]) if fresh_row and r["last_inference_ok"] is not None else None,
                "last_inference_at": r["last_inference_at"].isoformat() if r["last_inference_at"] else None,
                "last_latency_ms": int(r["last_latency_ms"]) if r["last_latency_ms"] is not None else None,
                "last_error_code": r["last_error_code"],
                "last_seen_at": r["last_seen_at"].isoformat() if r["last_seen_at"] else None,
            }
        )
    fresh_rows = [w for w in workers if w["online"]]
    model_ok = any(w["model_ready"] is True for w in fresh_rows)
    inference_ok = any(
        w["last_inference_ok"] is True and bool(r["inference_fresh"])
        for w, r in zip(workers, rows)
        if w["online"]
    )
    result.update(
        {
            "available": bool(fresh_rows),
            "workers": workers,
            "worker_available": bool(fresh_rows),
            "model_available": bool(model_ok),
            "inference_functional": bool(inference_ok),
            "inference_evidence": (
                "verified" if inference_ok else ("unknown" if fresh_rows else "unknown")
            ),
        }
    )
    return result


def operational_metrics() -> Dict[str, Any]:
    """Owner-only queue, lease, retry, failure and latency metrics.

    Returns aggregates only. No raw input, result payload, credential, or
    worker secret is included. Per-tenant rows are for the owner plane only.
    """
    from sqlalchemy import text

    if not async_configured():
        raise AsyncStoreUnavailableError("async store not configured")
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            rows = session.execute(
                text(
                    "SELECT tenant_id, "
                    " count(*) FILTER (WHERE status = 'QUEUED') AS queued, "
                    " count(*) FILTER (WHERE status = 'PROCESSING') AS processing, "
                    " count(*) FILTER (WHERE status = 'PROCESSING' AND lease_expires_at > now()) AS active_leases, "
                    " count(*) FILTER (WHERE status = 'PROCESSING' AND (lease_expires_at IS NULL OR lease_expires_at <= now())) AS expired_leases, "
                    " count(*) FILTER (WHERE status = 'RETRY_WAIT') AS retry_wait, "
                    " count(*) FILTER (WHERE status = 'COMPLETED') AS completed, "
                    " count(*) FILTER (WHERE status = 'FAILED') AS failed, "
                    " count(*) FILTER (WHERE attempt_count > 1) AS retried_jobs, "
                    " COALESCE(sum(GREATEST(attempt_count - 1, 0)), 0) AS extra_attempts, "
                    " count(*) FILTER (WHERE inference_latency_ms IS NOT NULL) AS latency_samples, "
                    " avg(inference_latency_ms) FILTER (WHERE inference_latency_ms IS NOT NULL) AS avg_inference_latency_ms, "
                    " EXTRACT(EPOCH FROM (now() - min(created_at) FILTER (WHERE status IN ('QUEUED', 'RETRY_WAIT')))) AS oldest_waiting_age_seconds "
                    "FROM platrixa_async_jobs GROUP BY tenant_id ORDER BY tenant_id"
                )
            ).mappings().all()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("operational metrics unavailable: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc

    tenants: List[Dict[str, Any]] = []
    totals = {
        "queued": 0,
        "processing": 0,
        "active_leases": 0,
        "expired_leases": 0,
        "retry_wait": 0,
        "completed": 0,
        "failed": 0,
        "retried_jobs": 0,
        "extra_attempts": 0,
        "latency_samples": 0,
        "pending": 0,
        "avg_inference_latency_ms": None,
        "oldest_waiting_age_seconds": None,
    }
    latency_weighted = 0.0
    for r in rows:
        queued = int(r["queued"] or 0)
        processing = int(r["processing"] or 0)
        retry_wait = int(r["retry_wait"] or 0)
        samples = int(r["latency_samples"] or 0)
        avg = float(r["avg_inference_latency_ms"]) if r["avg_inference_latency_ms"] is not None else None
        age = float(r["oldest_waiting_age_seconds"]) if r["oldest_waiting_age_seconds"] is not None else None
        pending = queued + processing + retry_wait
        tenants.append(
            {
                "tenant_id": str(r["tenant_id"]),
                "pending": pending,
                "queued": queued,
                "processing": processing,
                "active_leases": int(r["active_leases"] or 0),
                "expired_leases": int(r["expired_leases"] or 0),
                "retry_wait": retry_wait,
                "completed": int(r["completed"] or 0),
                "failed": int(r["failed"] or 0),
                "retried_jobs": int(r["retried_jobs"] or 0),
                "extra_attempts": int(r["extra_attempts"] or 0),
                "latency_samples": samples,
                "avg_inference_latency_ms": round(avg, 1) if avg is not None else None,
                "oldest_waiting_age_seconds": round(age, 1) if age is not None else None,
            }
        )
        for key in (
            "queued",
            "processing",
            "active_leases",
            "expired_leases",
            "retry_wait",
            "completed",
            "failed",
            "retried_jobs",
            "extra_attempts",
            "latency_samples",
        ):
            totals[key] += int(r[key] or 0)
        totals["pending"] += pending
        if avg is not None:
            latency_weighted += avg * samples
        if age is not None and (
            totals["oldest_waiting_age_seconds"] is None
            or age > totals["oldest_waiting_age_seconds"]
        ):
            totals["oldest_waiting_age_seconds"] = round(age, 1)
    if totals["latency_samples"]:
        totals["avg_inference_latency_ms"] = round(
            latency_weighted / totals["latency_samples"], 1
        )
    return {"queue": totals, "tenants": tenants}


# ---------------------------------------------------------------------------
# Job records
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Durable webhook delivery (Phase 5K §13, §14)
#
# Delivery rows reference the canonical persisted job/result — they never
# store a copy of the document or of the financial payload, only delivery
# metadata plus the event identity.
# ---------------------------------------------------------------------------

DELIVERY_PENDING = "PENDING"
DELIVERY_DELIVERED = "DELIVERED"
DELIVERY_RETRYING = "RETRYING"
DELIVERY_FAILED = "FAILED"

# Webhook retry budget — engineering defaults, not measured values.
WEBHOOK_MAX_ATTEMPTS = 5
WEBHOOK_BASE_DELAY_SECONDS = 10
WEBHOOK_BACKOFF_FACTOR = 2
WEBHOOK_MAX_DELAY_SECONDS = 3600
# A Retry-After larger than this is ignored in favour of the computed
# backoff, so a hostile or buggy endpoint cannot park a delivery forever.
WEBHOOK_MAX_RETRY_AFTER_SECONDS = 300


@dataclass(frozen=True)
class DeliveryRecord:
    delivery_id: str
    job_id: str
    tenant_id: str
    webhook_id: str
    event: str
    status: str
    attempt_count: int
    next_attempt_at: Optional[datetime]
    last_attempt_at: Optional[datetime]
    last_http_status: Optional[int]
    last_error: Optional[str]
    delivered_at: Optional[datetime]


def _delivery_row(row: Any) -> DeliveryRecord:
    return DeliveryRecord(
        delivery_id=row["delivery_id"],
        job_id=row["job_id"],
        tenant_id=row["tenant_id"],
        webhook_id=row["webhook_id"],
        event=row["event"],
        status=row["status"],
        attempt_count=int(row["attempt_count"] or 0),
        next_attempt_at=row["next_attempt_at"],
        last_attempt_at=row["last_attempt_at"],
        last_http_status=row["last_http_status"],
        last_error=row["last_error"],
        delivered_at=row["delivered_at"],
    )


def new_delivery_id() -> str:
    return "dlv_" + secrets.token_hex(12)


def webhook_backoff_seconds(attempt: int) -> int:
    try:
        n = max(1, int(attempt))
    except (TypeError, ValueError):
        n = 1
    d = WEBHOOK_BASE_DELAY_SECONDS * (WEBHOOK_BACKOFF_FACTOR ** (n - 1))
    return int(min(d, WEBHOOK_MAX_DELAY_SECONDS))


def record_delivery(
    job_id: str,
    tenant_id: str,
    webhook_id: str,
    event: str,
) -> Optional[DeliveryRecord]:
    """Create (idempotently) one PENDING delivery row.

    The delivery id is DERIVED from (job, webhook, event) rather than
    random, so a retried job — or a duplicated terminal transition —
    cannot create a second delivery for the same subscriber. This is what
    makes at-least-once delivery safe to deduplicate downstream.
    """
    from sqlalchemy import text

    delivery_id = hashlib.sha256(
        f"{job_id}:{webhook_id}:{event}".encode("utf-8")
    ).hexdigest()[:48]
    delivery_id = "dlv_" + delivery_id
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                session.execute(
                    text(
                        "INSERT INTO platrixa_webhook_deliveries "
                        "(delivery_id, job_id, tenant_id, webhook_id, event, status, "
                        " attempt_count, next_attempt_at, created_at, updated_at) "
                        "VALUES (:d, :j, :t, :w, :e, :st, 0, now(), now(), now()) "
                        "ON CONFLICT (delivery_id) DO NOTHING"
                    ),
                    {"d": delivery_id, "j": job_id, "t": tenant_id,
                     "w": webhook_id, "e": event, "st": DELIVERY_PENDING},
                )
                row = session.execute(
                    text(
                        "SELECT delivery_id, job_id, tenant_id, webhook_id, event, status, "
                        "attempt_count, next_attempt_at, last_attempt_at, last_http_status, "
                        "last_error, delivered_at FROM platrixa_webhook_deliveries "
                        "WHERE delivery_id = :d"
                    ),
                    {"d": delivery_id},
                ).mappings().first()
        return _delivery_row(row) if row else None
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("webhook delivery record failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def mark_delivery_attempt(
    delivery_id: str,
    *,
    http_status: Optional[int],
    error: Optional[str],
    retryable: bool,
    max_attempts: int = WEBHOOK_MAX_ATTEMPTS,
) -> str:
    """Record one delivery attempt and decide the next state.

    Returns the resulting status. ``retryable`` comes from
    :func:`classify_webhook_failure` — never from the HTTP status alone at
    the call site. A permanent 4xx becomes terminal FAILED immediately;
    a retryable failure becomes RETRYING with a bounded backoff until the
    budget is spent.
    """
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                row = session.execute(
                    text(
                        "SELECT attempt_count FROM platrixa_webhook_deliveries "
                        "WHERE delivery_id = :d FOR UPDATE"
                    ),
                    {"d": delivery_id},
                ).mappings().first()
                if row is None:
                    return DELIVERY_FAILED
                attempt = int(row["attempt_count"] or 0) + 1
                will_retry = bool(retryable) and attempt < max_attempts
                new_status = (
                    DELIVERY_RETRYING if will_retry
                    else (DELIVERY_DELIVERED if (not retryable and http_status and 200 <= http_status < 300)
                          else DELIVERY_FAILED)
                )
                delay = webhook_backoff_seconds(attempt) if will_retry else None
                session.execute(
                    text(
                        "UPDATE platrixa_webhook_deliveries SET "
                        "status = :st, attempt_count = :n, last_attempt_at = now(), "
                        "last_http_status = :hs, last_error = :err, "
                        "next_attempt_at = CASE WHEN :wr THEN now() + make_interval(secs => :d) "
                        "            ELSE NULL END, "
                        "delivered_at = CASE WHEN :st2 = 'DELIVERED' THEN now() ELSE NULL END, "
                        "updated_at = now() WHERE delivery_id = :did"
                    ),
                    {"st": new_status, "n": attempt, "hs": http_status, "err": error,
                     "wr": will_retry, "d": delay, "st2": new_status, "did": delivery_id},
                )
                return new_status
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("webhook delivery attempt update failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def due_deliveries(limit: int = 20) -> List[DeliveryRecord]:
    """Claimable webhook deliveries whose backoff has elapsed (worker)."""
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            rows = session.execute(
                text(
                    "SELECT delivery_id, job_id, tenant_id, webhook_id, event, status, "
                    "attempt_count, next_attempt_at, last_attempt_at, last_http_status, "
                    "last_error, delivered_at FROM platrixa_webhook_deliveries "
                    "WHERE status IN (:p, :r) "
                    "  AND (next_attempt_at IS NULL OR next_attempt_at <= now()) "
                    "ORDER BY created_at LIMIT :lim"
                ),
                {"p": DELIVERY_PENDING, "r": DELIVERY_RETRYING, "lim": int(limit)},
            ).mappings().fetchall()
        return [_delivery_row(r) for r in rows]
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("webhook due-delivery read failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def delivery_status_counts() -> Dict[str, int]:
    """Diagnostic counters for webhook delivery (operations + tests)."""
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            rows = session.execute(
                text(
                    "SELECT status, COUNT(*) AS n FROM platrixa_webhook_deliveries "
                    "GROUP BY status"
                )
            ).fetchall()
        return {r[0]: int(r[1]) for r in rows}
    except Exception:
        return {}


def classify_webhook_failure(http_status: Optional[int], error: Optional[str] = None) -> bool:
    """Should this webhook delivery be retried? (5K §14)

    Explicitly NOT a bare HTTP-status check:
      * 2xx            -> delivered, not a failure
      * 408 / 429      -> retry (transient / rate limited)
      * any other 4xx  -> PERMANENT: a bad URL, auth or payload will not
                          fix itself, so retrying is pointless
      * 5xx            -> retry (upstream is having a bad time)
      * network error  -> retry
    """
    if error:
        return True
    if http_status is None:
        return True
    if 200 <= http_status < 300:
        return False
    if http_status in (408, 429):
        return True
    if 400 <= http_status < 500:
        return False
    return True  # 5xx and anything unexpected


@dataclass(frozen=True)
class JobRecord:
    job_id: str
    tenant_id: str
    result_id: str
    status: str  # QUEUED / PROCESSING / RETRY_WAIT / COMPLETED / FAILED
    http_status: Optional[int]
    result_json: Optional[str]
    error_json: Optional[str]
    retryable: bool
    request_id: Optional[str]
    created_at: Optional[datetime]
    updated_at: Optional[datetime]
    # Phase 5K ownership + retry fields. Defaults keep every existing
    # construction site (and the 5E suite's fixtures) working unchanged.
    lease_owner: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    lease_generation: int = 0
    attempt_count: int = 0
    max_attempts: int = 3
    next_attempt_at: Optional[datetime] = None
    # Outbound inference bridge. ``kind`` defaults to the pre-existing
    # document behaviour so every historical construction site is unchanged;
    # ``request_json`` is populated ONLY by the claim query (which returns the
    # claimed job's payload directly, so no unscoped payload lookup is needed
    # after claiming).
    kind: str = JOB_KIND_DOCUMENT
    request_json: Optional[str] = None
    # Multi-transaction batch shape. Defaults keep every pre-batch
    # construction site and fixture a single-transaction job.
    batch_mode: str = "single"
    transaction_count: int = 1


# Phase 5K job state machine. QUEUED/PROCESSING/COMPLETED/FAILED are the
# pre-existing names and are reused unchanged; RETRY_WAIT is the only
# addition, and it exists because a retryable failure must be deferred
# (backoff), not lost.
#
#   QUEUED ──claim──> PROCESSING ──ok──> COMPLETED          (terminal)
#                       │
#                       ├──permanent failure──> FAILED       (terminal)
#                       ├──retryable, budget left──> RETRY_WAIT ──backoff──> QUEUED
#                       └──retryable, budget spent──> FAILED   (terminal)
#   PROCESSING ──lease expiry──> (claimable again: crash recovery)
#
# Invariants enforced in SQL, not in application code:
#   * a terminal job is never re-claimed (claim filters on status)
#   * only the current lease owner may transition the job
#   * the fencing generation changes on every claim
STATUS_QUEUED = "QUEUED"
STATUS_PROCESSING = "PROCESSING"
STATUS_RETRY_WAIT = "RETRY_WAIT"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED)


def _ensure_result_uniqueness(conn) -> None:
    """5K §11: one canonical result per result_id.

    Enforced at the DATABASE, not in the worker: the worker already
    serialises, but a store-level constraint is the only thing that
    actually makes a duplicate result impossible when two workers race.
    Built defensively — a pre-existing duplicate is reported and the
    constraint is skipped rather than aborting startup.
    """
    from sqlalchemy import text

    exists = conn.execute(text(
        "SELECT 1 FROM information_schema.table_constraints "
        "WHERE constraint_name = 'uq_async_jobs_result_id' "
        "AND table_name = 'platrixa_async_jobs'"
    )).first()
    if exists:
        return
    dupes = conn.execute(text(
        "SELECT result_id FROM platrixa_async_jobs "
        "GROUP BY result_id HAVING COUNT(*) > 1 LIMIT 1"
    )).first()
    if dupes:
        logger.warning(
            "5K: duplicate result_id present; unique constraint not created"
        )
        return
    conn.execute(text(
        "ALTER TABLE platrixa_async_jobs "
        "ADD CONSTRAINT uq_async_jobs_result_id UNIQUE (result_id)"
    ))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_job_id() -> str:
    return "job_" + secrets.token_hex(12)


def new_result_id() -> str:
    return "res_" + secrets.token_hex(12)


def _row_to_record(row: Any) -> JobRecord:
    def _get(key, default=None):
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return default

    return JobRecord(
        job_id=row["job_id"],
        tenant_id=row["tenant_id"],
        result_id=row["result_id"],
        status=row["status"],
        http_status=row["http_status"],
        result_json=row["result_json"],
        error_json=row["error_json"],
        retryable=bool(row["retryable"]),
        request_id=row["request_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        lease_owner=_get("lease_owner"),
        lease_expires_at=_get("lease_expires_at"),
        lease_generation=int(_get("lease_generation") or 0),
        attempt_count=int(_get("attempt_count") or 0),
        max_attempts=int(_get("max_attempts") or 0) or 3,
        next_attempt_at=_get("next_attempt_at"),
        kind=str(_get("kind") or JOB_KIND_DOCUMENT),
        request_json=_get("request_json"),
        batch_mode=str(_get("batch_mode") or "single"),
        transaction_count=int(_get("transaction_count") or 1),
    )


# Every SELECT that feeds _row_to_record must project the 5K columns, or
# the record silently loses its ownership fields and a commit would be
# rejected. Kept as one constant so the projection cannot drift.
# ``kind`` belongs here (it is a 16-byte discriminator every reader must see,
# or a record silently reports the wrong queue). ``request_json`` deliberately
# does NOT: a document payload can be ~16 MiB, so it is read only by the
# claim statement (which returns the payload it just claimed) and by the
# tenant-scoped get_job_request_json helper.
_JOB_COLUMNS = (
    "job_id, tenant_id, result_id, status, http_status, result_json, "
    "error_json, retryable, request_id, created_at, updated_at, "
    "lease_owner, lease_expires_at, lease_generation, attempt_count, "
    "max_attempts, next_attempt_at, kind, batch_mode, transaction_count"
)


def create_job(
    tenant_id: str,
    request_payload: Dict[str, Any],
    *,
    request_id: Optional[str] = None,
    kind: str = JOB_KIND_DOCUMENT,
    visitor_id: Optional[str] = None,
    batch: Optional[Dict[str, Any]] = None,
) -> JobRecord:
    """Insert one QUEUED job. Raises AsyncStoreUnavailableError if down.

    ``kind`` selects the queue this job belongs to. It defaults to the
    pre-existing document kind, so every existing caller is unchanged; the
    outbound inference bridge passes ``kind=JOB_KIND_INFERENCE``. An unknown
    kind is rejected here (fail closed) rather than creating a row no worker
    would ever claim.

    ``batch`` (optional) makes this ONE job carry a bounded list of accounting
    transactions::

        {"mode": "independent"|"ordered",
         "transactions": [{"transaction_id": str, "input": str}, ...]}

    The job row and EVERY transaction row are inserted in the SAME
    transaction as the capacity admission, so a job can never exist without
    its transactions and a rejected admission leaves neither behind. Without
    ``batch`` this function behaves exactly as before (one transaction,
    ``raw_input``).
    """
    from sqlalchemy import text

    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind: {kind!r}")

    batch_mode = "single"
    transactions: list = []
    if batch is not None:
        batch_mode = str(batch.get("mode") or "").strip().lower()
        if batch_mode not in ("independent", "ordered"):
            raise ValueError(f"unknown batch mode: {batch_mode!r}")
        raw_transactions = batch.get("transactions")
        if not isinstance(raw_transactions, list) or not raw_transactions:
            raise ValueError("batch requires a non-empty transaction list")
        seen: set = set()
        for index, item in enumerate(raw_transactions):
            if not isinstance(item, dict):
                raise ValueError("batch transaction must be an object")
            tx_id = item.get("transaction_id")
            tx_input = item.get("input")
            if not isinstance(tx_id, str) or not tx_id:
                raise ValueError("batch transaction requires a transaction_id")
            if tx_id in seen:
                raise ValueError("duplicate transaction_id in batch")
            if not isinstance(tx_input, str) or not tx_input:
                raise ValueError("batch transaction requires an input")
            seen.add(tx_id)
            transactions.append((index, tx_id, tx_input))

    job_id = new_job_id()
    result_id = new_result_id()
    # Ownership metadata: a website visitor request (scope bound by the edge
    # proxy) owns the row; every other caller is a developer/legacy client.
    owner_visitor = visitor_id if visitor_id is not None else current_visitor_scope()
    owner_type = "website_visitor" if owner_visitor else "developer_client"
    # ---- ATOMIC ADMISSION + PERSIST (Phase 1B durable capacity) -----------
    # One transaction: take the cluster-wide advisory admission lock, count
    # durable pending capacity, and insert the QUEUED job with its slot held.
    # Either both the reservation and the row commit, or neither does — so a
    # rejected admission leaves no orphaned job and no held capacity, and two
    # concurrent admissions cannot both consume the same remaining slot.
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                queue_capacity.acquire_admission_lock(session)
                queue_capacity.check_admission(session, tenant_id)
                session.execute(
                    text(
                        "INSERT INTO platrixa_async_jobs "
                        "(job_id, tenant_id, result_id, request_hash, status, kind, request_json, request_id, created_at, updated_at, visitor_id, owner_type, capacity_held, batch_mode, transaction_count) "
                        "VALUES (:j, :t, :r, :rh, 'QUEUED', :k, :req, :rid, now(), now(), :v, :o, TRUE, :bm, :tc)"
                    ),
                    {
                        "j": job_id,
                        "t": tenant_id,
                        "r": result_id,
                        "rh": hashlib.sha256(job_id.encode()).hexdigest(),
                        "k": kind,
                        "req": json.dumps(request_payload, ensure_ascii=False),
                        "rid": request_id,
                        "v": owner_visitor,
                        "o": owner_type,
                        "bm": batch_mode,
                        "tc": len(transactions) if transactions else 1,
                    },
                )
                for index, tx_id, tx_input in transactions:
                    session.execute(
                        text(
                            "INSERT INTO platrixa_batch_transactions "
                            "(job_id, tenant_id, batch_index, transaction_id, status, created_at, updated_at) "
                            "VALUES (:j, :t, :i, :tx, 'PENDING', now(), now())"
                        ),
                        {"j": job_id, "t": tenant_id, "i": index, "tx": tx_id},
                    )
    except queue_capacity.QueueCapacityExceeded:
        # A capacity rejection is a first-class admission outcome, not a store
        # failure: propagate it unchanged so the route can answer 503 with the
        # precise QUEUE_FULL code.
        raise
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job create failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    return get_job(tenant_id, job_id, visitor_id=owner_visitor)  # type: ignore[return-value]


def get_job(tenant_id: str, job_id: str, visitor_id: Optional[str] = None) -> Optional[JobRecord]:
    """Tenant-scoped job read with visitor ownership enforcement.

    Website visitors require ALL THREE conditions:
      tenant_id = authenticated_website_tenant
      owner_type = 'website_visitor'
      visitor_id = authenticated_visitor_id

    Developer and legacy jobs are excluded by these predicates.
    """
    if visitor_id is None:
        visitor_id = current_visitor_scope()
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    try:
        with SessionLocal() as session:
            conditions = ["tenant_id = :t AND job_id = :j"]
            params: dict[str, str] = {"t": tenant_id, "j": job_id}

            # Website visitor ownership enforcement
            if visitor_id is not None:
                conditions.append("owner_type = 'website_visitor'")
                conditions.append("visitor_id = :v")
                params["v"] = visitor_id
            else:
                # When visitor_id is None (e.g. developer API client),
                # only enforce tenant scoping (no visitor filter)
                pass

            query = "SELECT " + _JOB_COLUMNS + " FROM platrixa_async_jobs WHERE " + " AND ".join(conditions)
            row = session.execute(text(query), params).mappings().first()
        return _row_to_record(row) if row else None
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job read failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def get_job_for_tenants(
    tenant_ids: Sequence[str], job_id: str
) -> Optional[JobRecord]:
    """Tenant-scope-filtered worker job lookup.

    Used by the multi-tenant worker routes after the credential guard has
    produced an explicit authorized scope set. The SQL itself filters by the
    scope list, so an unscoped job lookup by id does not exist on this path.
    A job outside the scope list is indistinguishable from a nonexistent one.
    """
    from sqlalchemy import text

    scopes = sorted({str(t).strip() for t in tenant_ids if str(t).strip()})
    if not scopes or not job_id:
        return None
    try:
        SessionLocal = _session_factory()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    try:
        with SessionLocal() as session:
            row = session.execute(
                text(
                    "SELECT " + _JOB_COLUMNS + " FROM platrixa_async_jobs "
                    "WHERE job_id = :j AND tenant_id = ANY(:ts)"
                ),
                {"j": job_id, "ts": scopes},
            ).mappings().first()
        return _row_to_record(row) if row else None
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async scoped job read failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def get_result_record(tenant_id: str, result_id: str, visitor_id: Optional[str] = None) -> Optional[JobRecord]:
    """Tenant-scoped result lookup with visitor ownership enforcement.

    Website visitors require ALL THREE conditions:
      tenant_id = authenticated_website_tenant
      owner_type = 'website_visitor'
      visitor_id = authenticated_visitor_id

    Developer and legacy jobs are excluded by these predicates.
    """
    if visitor_id is None:
        visitor_id = current_visitor_scope()
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    try:
        with SessionLocal() as session:
            conditions = ["tenant_id = :t AND result_id = :r"]
            params: dict[str, str] = {"t": tenant_id, "r": result_id}

            # Website visitor ownership enforcement
            if visitor_id is not None:
                conditions.append("owner_type = 'website_visitor'")
                conditions.append("visitor_id = :v")
                params["v"] = visitor_id
            else:
                # When visitor_id is None (e.g. developer API client),
                # only enforce tenant scoping (no visitor filter)
                pass

            query = "SELECT " + _JOB_COLUMNS + " FROM platrixa_async_jobs WHERE " + " AND ".join(conditions)
            row = session.execute(text(query), params).mappings().first()
        return _row_to_record(row) if row else None
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async result read failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def get_job_request_json(
    tenant_id: str, job_id: str, visitor_id: Optional[str] = None
) -> Optional[str]:
    """The stored request payload for a job — TENANT-SCOPED.

    Deliberately a separate, tenant-scoped read rather than projecting
    ``request_json`` into ``_JOB_COLUMNS``: a document job's payload can be
    ~16 MiB of base64, and every status read must not have to carry it.

    Website visitors are restricted to their own ``website_visitor`` rows.
    """
    if visitor_id is None:
        visitor_id = current_visitor_scope()
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    try:
        with SessionLocal() as session:
            row = session.execute(
                text(
                    "SELECT request_json FROM platrixa_async_jobs "
                    "WHERE tenant_id = :t AND job_id = :j"
                    + (
                        " AND owner_type = 'website_visitor' AND visitor_id = :v"
                        if visitor_id is not None
                        else ""
                    )
                ),
                {"t": tenant_id, "j": job_id, "v": visitor_id},
            ).first()
        return row[0] if row else None
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job payload read failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def claim_next_job(
    lease_seconds: int = JOB_LEASE_SECONDS,
    owner: Optional[str] = None,
    *,
    kind: Optional[str] = None,
    tenant_id: Optional[str] = None,
    tenant_ids: Optional[Sequence[str]] = None,
) -> Optional[JobRecord]:
    """Atomically claim the next runnable job (worker side).

    One UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED):
    PostgreSQL arbitrates among concurrent workers, so each job is
    claimed by at most one worker at a time. A PROCESSING job whose
    lease expired (crashed worker) is claimable again — the restart/
    durability recovery path. Returns None when nothing is runnable.

    Phase 5K: the claim also STAMPS OWNERSHIP — ``lease_owner`` and a
    monotonically increasing ``lease_generation`` (fencing token) — and
    consumes one unit of the retry budget. A worker must present both
    values back on every later commit; that is what makes a stale
    worker's write impossible (§7).

    Claimable means: QUEUED, or RETRY_WAIT whose backoff has elapsed, or
    PROCESSING with an absent/expired lease (crash recovery) — and
    always with retry budget remaining. Terminal jobs are never claimed.

    ``kind`` / ``tenant_id`` narrow the claim to ONE queue and (for a device
    worker) ONE authenticated tenant. Both are SERVER-derived: ``kind`` is a
    module constant and ``tenant_id`` comes from the authenticated API key,
    never from the request. The conditions are appended as fixed literal
    clauses (values always bound), so a narrowed claim can never widen into
    another tenant's or another kind's work.

    The claim RETURNS the claimed job's payload (``request_json``) from this
    same scoped statement, so no separate unscoped payload lookup by job id
    is needed — or possible — after claiming.
    """
    from sqlalchemy import text

    if kind is not None and kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind: {kind!r}")

    try:
        SessionLocal = _session_factory()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    owner = owner or _default_worker_id()

    # Fixed literal clauses only; every value is bound. A kind/tenant filter
    # is a NARROWING of the same atomic claim, never a second code path.
    clauses = [
        "(status = 'QUEUED' "
        " OR status = 'RETRY_WAIT' "
        " OR (status = 'PROCESSING' "
        "     AND (lease_expires_at IS NULL OR lease_expires_at < now())))",
        "(next_attempt_at IS NULL OR next_attempt_at <= now())",
        "attempt_count < max_attempts",
    ]
    params: Dict[str, Any] = {"lease": lease_seconds, "owner": owner}
    if kind is not None:
        clauses.append("kind = :kind")
        params["kind"] = kind
    if tenant_id is not None:
        clauses.append("tenant_id = :tenant")
        params["tenant"] = tenant_id
    if tenant_ids is not None:
        scopes = sorted({str(t).strip() for t in tenant_ids if str(t).strip()})
        if not scopes:
            return None
        if tenant_id is not None and str(tenant_id) not in scopes:
            return None
        clauses.append("tenant_id = ANY(:tenant_ids)")
        params["tenant_ids"] = scopes
    where = " AND ".join(clauses)

    try:
        with SessionLocal() as session:
            with session.begin():
                rows = session.execute(
                    text(
                        "UPDATE platrixa_async_jobs j SET status = 'PROCESSING', "
                        "lease_owner = :owner, "
                        "lease_generation = j.lease_generation + 1, "
                        "attempt_count = j.attempt_count + 1, "
                        "lease_expires_at = now() + make_interval(secs => :lease), "
                        "updated_at = now() "
                        "WHERE j.job_id IN ("
                        "  SELECT job_id FROM platrixa_async_jobs "
                        f"  WHERE {where} "
                        "  ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"
                        ") RETURNING j.job_id, j.tenant_id, j.result_id, j.status, j.http_status, "
                        "j.result_json, j.error_json, j.retryable, j.request_id, j.created_at, "
                        "j.updated_at, j.lease_owner, j.lease_expires_at, j.lease_generation, "
                        "j.attempt_count, j.max_attempts, j.next_attempt_at, j.kind, j.request_json, "
                        "j.batch_mode, j.transaction_count"
                    ),
                    params,
                ).mappings().fetchall()
                if not rows:
                    return None
                # No capacity bookkeeping here: the pending slot is held on the
                # job row itself from INSERT until a TERMINAL state, so a claim
                # (QUEUED -> PROCESSING) neither adds nor releases capacity.
                return _row_to_record(rows[0])
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job claim failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def complete_job(
    job_id: str,
    *,
    envelope: Dict[str, Any],
    http_status: int,
    request_id: Optional[str] = None,
    lease_owner: Optional[str] = None,
    lease_generation: Optional[int] = None,
    tenant_id: Optional[str] = None,
    inference_latency_ms: Optional[int] = None,
) -> bool:
    """Store the terminal 5D envelope for a COMPLETED job — FENCED.

    Phase 5I: ``request_id`` aligns the stored request id with the ENGINE
    request id produced inside the worker, so the submission path, the
    job/result read paths, and the observability log all report ONE id.

    Phase 5K (§7, the critical fix): the commit is conditional on the
    caller STILL OWNING the lease — ``lease_owner`` and
    ``lease_generation`` must both still match the row. Returns False
    (and changes nothing) when the caller has been fenced out, which is
    how a stale worker that lost its lease is prevented from overwriting
    the authoritative result of the worker that reclaimed the job.

    Stage 2 O1 (§7.3): the commit is ALSO conditional on the lease being
    UNEXPIRED at the instant this statement evaluates the row. Before
    this predicate, expiry only made a job CLAIMABLE — a worker whose
    lease had silently lapsed kept its commit authority until some other
    worker actually reclaimed the job, so an unclaimed expiry could still
    publish an authoritative result. The five conditions below are now the
    whole rule, checked in ONE UPDATE, so there is no read-then-write
    window:

      1. ``status = 'PROCESSING'``  — the job can still accept a result;
      2. ``lease_owner = :owner``   — same worker;
      3. ``lease_generation = :gen``— same fencing token (no reclaim);
      4. ``lease_expires_at IS NOT NULL`` — a lease was actually granted;
      5. ``lease_expires_at > clock_timestamp()`` — the SERVER's clock
         says the lease is still alive when this statement runs.

    ``clock_timestamp()`` (not ``now()``) is deliberate: ``now()`` is
    transaction-start time, so a statement that waits on a row lock would
    judge freshness against a timestamp taken BEFORE the wait. The
    expiry decision must use the instant the predicate is evaluated.

    PostgreSQL re-evaluates this predicate against the newly committed
    row version when the UPDATE waits on a concurrent writer, so a
    renewal, a reclaim, or an expiry that commits while this statement is
    blocked is seen by this statement — the last committed state wins,
    never a stale in-memory copy.

    ``lease_owner``/``lease_generation`` are REQUIRED. A commit with no
    ownership proof is refused rather than silently allowed: the
    pre-5K ``status='PROCESSING'``-only predicate is exactly the
    unfenced write this phase removes.
    """
    from sqlalchemy import text

    if not lease_owner or lease_generation is None:
        logger.warning(
            "async job complete refused: no lease ownership proof (job=%s)",
            job_id[:14],
        )
        return False
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                params = {
                    "res": json.dumps(envelope, ensure_ascii=False),
                    "st": http_status,
                    "rid": (request_id or None),
                    "j": job_id,
                    "owner": lease_owner,
                    "gen": int(lease_generation),
                    "lat": (
                        max(0, int(inference_latency_ms))
                        if isinstance(inference_latency_ms, int)
                        and not isinstance(inference_latency_ms, bool)
                        else None
                    ),
                }
                tenant_clause = ""
                if tenant_id is not None:
                    tenant_clause = " AND tenant_id = :tenant"
                    params["tenant"] = tenant_id
                result = session.execute(
                    text(
                        "UPDATE platrixa_async_jobs SET status = 'COMPLETED', "
                        "result_json = :res, http_status = :st, request_id = :rid, "
                        "inference_latency_ms = COALESCE(:lat, inference_latency_ms), "
                        "lease_expires_at = NULL, lease_owner = NULL, "
                        "capacity_held = FALSE, "
                        "next_attempt_at = NULL, updated_at = now() "
                        "WHERE job_id = :j AND status = 'PROCESSING' "
                        "  AND lease_owner = :owner AND lease_generation = :gen "
                        "  AND lease_expires_at IS NOT NULL "
                        "  AND lease_expires_at > clock_timestamp()" + tenant_clause
                    ),
                    params,
                )
                accepted = (result.rowcount or 0) == 1
                if not accepted:
                    logger.warning(
                        "async job complete REJECTED (fenced out or lease expired) job=%s",
                        job_id[:14],
                    )
                # Capacity was released by the same UPDATE that made the job
                # terminal (capacity_held = FALSE). It is NOT released from a
                # worker identifier: lease_owner is a WORKER id, not a tenant
                # id, and the row itself carries the authoritative ownership.
                return accepted
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job complete failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def lease_commit_refusal_reason(
    job_id: str,
    *,
    lease_owner: str,
    lease_generation: int,
) -> Optional[str]:
    """DIAGNOSTIC ONLY: why a fenced commit was refused (``'STALE'`` /``'EXPIRED'``).

    :func:`complete_job` is the authority and answers only yes/no; this
    read-only helper names the reason so the API can return a distinct error
    code instead of collapsing every refusal into ``LEASE_LOST``. It is never
    used to decide whether a commit happened — by the time it runs, the fenced
    UPDATE has already refused — so a concurrent change between the two calls
    can only make the label less precise, never the outcome less safe.

    The expiry comparison uses the DATABASE clock, same as the commit predicate,
    so the label cannot disagree with the predicate because of API-host skew.
    Returns None when the row no longer exists.
    """
    from sqlalchemy import text

    if not lease_owner or lease_generation is None:
        return "STALE"
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            row = session.execute(
                text(
                    "SELECT CASE "
                    "  WHEN lease_owner = :owner AND lease_generation = :gen "
                    "       AND lease_expires_at IS NOT NULL "
                    "       AND lease_expires_at <= clock_timestamp() THEN 'EXPIRED' "
                    "  ELSE 'STALE' END AS reason "
                    "FROM platrixa_async_jobs WHERE job_id = :j"
                ),
                {"owner": lease_owner, "gen": int(lease_generation), "j": job_id},
            ).first()
            return str(row[0]) if row else None
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("lease refusal diagnostic failed: %s", type(exc).__name__)
        return None


def fail_job(
    job_id: str,
    *,
    envelope: Dict[str, Any],
    http_status: int,
    retryable: bool,
    lease_owner: Optional[str] = None,
    lease_generation: Optional[int] = None,
    tenant_id: Optional[str] = None,
) -> bool:
    """Record a job failure — FENCED, and retry-aware (5K §9/§10).

    A retryable failure with budget remaining moves the job to RETRY_WAIT
    with an exponential backoff gate, so it is re-claimed later instead
    of being lost. When the budget is exhausted — or the failure is
    permanent — the job becomes terminal FAILED.

    Terminal FAILED is written for a retryable failure only once the
    budget is spent, so a provider outage can no longer exhaust a job on
    its first occurrence (the pre-5K behaviour).

    Like :func:`complete_job`, the write requires valid lease ownership;
    a fenced-out worker cannot fail a job another worker now owns.

    Stage 2 O6 — why this is fenced on OWNERSHIP but deliberately NOT on
    expiry, unlike :func:`complete_job` and :func:`renew_lease`:

    * It cannot make a result authoritative. It writes an error envelope and
      clears the lease; ``result_json`` is never set here, and a COMPLETED job
      is not ``PROCESSING``, so this statement cannot touch one.
    * It cannot affect a newer generation: ``lease_generation = :gen`` is in the
      predicate, so an expired-or-superseded caller affects zero rows.
    * It cannot reduce the job's recovery options. The two branches are
      exhaustive: ``retryable AND attempt_count < max_attempts`` → RETRY_WAIT
      (still claimable, exactly what a reclaim would produce), otherwise
      FAILED — and in that second branch a reclaim is impossible anyway
      (``claim_next_job`` requires ``attempt_count < max_attempts``), or the
      failure was deterministic (``classify_failure``), in which case any other
      worker reaches the same terminal state from the same input.

    So an expiry predicate here would change no outcome and would only add a
    path where a genuinely failed job stays PROCESSING until someone reclaims
    it. Expiry is required where authority is asserted; this call asserts none.
    """
    from sqlalchemy import text

    if not lease_owner or lease_generation is None:
        logger.warning(
            "async job fail refused: no lease ownership proof (job=%s)", job_id[:14]
        )
        return False
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                params = {
                    "res": json.dumps(envelope, ensure_ascii=False),
                    "st": http_status,
                    "rt": bool(retryable),
                    "j": job_id,
                    "owner": lease_owner,
                    "gen": int(lease_generation),
                    "delay": retry_backoff_seconds(1),
                }
                tenant_clause = ""
                if tenant_id is not None:
                    tenant_clause = " AND tenant_id = :tenant"
                    params["tenant"] = tenant_id
                result = session.execute(
                    text(
                        "UPDATE platrixa_async_jobs SET "
                        "status = CASE WHEN :rt AND attempt_count < max_attempts "
                        "             THEN 'RETRY_WAIT' ELSE 'FAILED' END, "
                        "capacity_held = CASE WHEN :rt AND attempt_count < max_attempts "
                        "             THEN capacity_held ELSE FALSE END, "
                        "error_json = :res, http_status = :st, retryable = :rt, "
                        "next_attempt_at = CASE WHEN :rt AND attempt_count < max_attempts "
                        "             THEN now() + make_interval(secs => :delay) "
                        "             ELSE NULL END, "
                        "lease_expires_at = NULL, lease_owner = NULL, updated_at = now() "
                        "WHERE job_id = :j AND status = 'PROCESSING' "
                        "  AND lease_owner = :owner AND lease_generation = :gen" + tenant_clause
                    ),
                    params,
                )
                accepted = (result.rowcount or 0) == 1
                if not accepted:
                    logger.warning(
                        "async job fail REJECTED (stale worker) job=%s", job_id[:14]
                    )
                return accepted
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job fail failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


LEASE_EXHAUSTED_CODE = "LEASE_EXHAUSTED"


def fail_exhausted_leases(
    *,
    tenant_id: Optional[str] = None,
    tenant_ids: Optional[Sequence[str]] = None,
    kind: str,
) -> int:
    """Terminalise jobs that no worker can ever claim again — bounded sweep.

    THE DEFECT THIS CLOSES: ``claim_next_job`` requires
    ``attempt_count < max_attempts``, so a job that has been claimed
    ``max_attempts`` times and then loses its lease (crashed worker, killed
    device, an un-reported model failure) satisfies NEITHER "claimable" NOR
    "COMPLETED". Nothing else ever writes to it, so it stays in ``PROCESSING``
    forever — the job is silently lost and the queue looks stalled.

    This sweep makes the terminal state reachable: any PROCESSING job whose lease
    has expired AND whose retry budget is spent becomes terminal ``FAILED`` with
    an explanatory envelope. It is:

      * TENANT- and KIND-scoped, so a claim never writes another tenant's rows;
      * expiry-gated, so a live worker's job is never touched;
      * budget-gated, so a job that can still be reclaimed is left alone;
      * idempotent — a job already terminal is not matched again by ``status``.

    Deliberately NOT a global reaper process: it runs opportunistically on the
    claim path, which is the only place a stuck job matters, and needs no new
    scheduler or background thread.

    Returns the number of jobs terminalised.
    """
    import json as _json

    from api.status import STATUS_FAILED

    envelope = {
        "api_version": "v1",
        "error": {
            "code": LEASE_EXHAUSTED_CODE,
            "message": (
                "the job was claimed the maximum number of times and every attempt "
                "ended without a result or a failure report"
            ),
            "api_status": STATUS_FAILED,
            "retryable": False,
        },
    }
    try:
        from sqlalchemy import text

        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                params: Dict[str, Any] = {
                    "res": _json.dumps(envelope, ensure_ascii=False),
                    "k": kind,
                }
                if tenant_ids is not None:
                    scopes = sorted({str(t).strip() for t in tenant_ids if str(t).strip()})
                    if not scopes:
                        return 0
                    if tenant_id is not None and str(tenant_id) not in scopes:
                        return 0
                    tenant_clause = "tenant_id = ANY(:ts)"
                    params["ts"] = scopes
                else:
                    tenant_clause = "tenant_id = :t"
                    params["t"] = tenant_id
                result = session.execute(
                    text(
                        "UPDATE platrixa_async_jobs SET "
                        "status = 'FAILED', error_json = :res, http_status = 400, "
                        "retryable = false, next_attempt_at = NULL, "
                        "capacity_held = FALSE, "
                        "lease_expires_at = NULL, lease_owner = NULL, updated_at = now() "
                        "WHERE " + tenant_clause + " AND kind = :k AND status = 'PROCESSING' "
                        "  AND attempt_count >= max_attempts "
                        "  AND (lease_expires_at IS NULL OR lease_expires_at < now())"
                    ),
                    params,
                )
                count = int(result.rowcount or 0)
                if count:
                    logger.warning(
                        "async job sweep: %d exhausted job(s) terminalised", count
                    )
                return count
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job sweep failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def release_job(
    job_id: str,
    *,
    lease_owner: Optional[str] = None,
    lease_generation: Optional[int] = None,
) -> bool:
    """Hand a leased job back to the queue — FENCED (Stage 2 O6).

    This is the document worker's "I could not even read the payload, so do not
    count this against the job" path. Before O6 it was a plain
    ``UPDATE ... WHERE job_id = :j``: any caller holding a stale record could
    re-queue a job that a NEWER worker currently owns, destroying that worker's
    lease and forcing a third attempt (an integrity-safe but real waste, and the
    kind of unfenced write that makes lease reasoning unreliable).

    The predicate is ownership only — ``status='PROCESSING'`` plus
    ``lease_owner`` and ``lease_generation``. Expiry is deliberately NOT
    required: releasing asserts no authority over the result, and an
    owning-but-expired worker re-queueing its own job is exactly what a reclaim
    would do moments later. The generation fence is what stops a stale record
    from touching a newer lease.

    Returns False when nothing was released (fenced out, or the job is no
    longer PROCESSING). The row is left completely untouched in that case.
    """
    from sqlalchemy import text

    if not lease_owner or lease_generation is None:
        logger.warning(
            "async job release refused: no lease ownership proof (job=%s)", job_id[:14]
        )
        return False
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                result = session.execute(
                    text(
                        "UPDATE platrixa_async_jobs SET status = 'QUEUED', "
                        "lease_expires_at = NULL, updated_at = now() "
                        "WHERE job_id = :j AND status = 'PROCESSING' "
                        "  AND lease_owner = :owner AND lease_generation = :gen"
                    ),
                    {"j": job_id, "owner": lease_owner, "gen": int(lease_generation)},
                )
                released = (result.rowcount or 0) == 1
                if not released:
                    logger.warning(
                        "async job release REJECTED (fenced out or not PROCESSING) job=%s",
                        job_id[:14],
                    )
                return released
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job release failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def release_claim(
    job_id: str,
    *,
    lease_owner: str,
    lease_generation: int,
    tenant_id: Optional[str] = None,
) -> bool:
    """Hand a claimed job back to the queue WITHOUT spending its attempt budget.

    Why this exists: the device-wide inference slot is a scarce, shared
    resource. A worker that claimed a job and then could not get the slot must
    not (a) sit on the lease while it waits, nor (b) burn one of the job's few
    attempts on a collision another tenant caused. This transition returns the
    row to ``QUEUED`` and REFUNDS the attempt that the claim consumed, so a
    busy phone can never fail a valid job.

    It is fully fenced (owner + generation + an unexpired lease, judged by the
    server's clock) and only applies to a job that is still PROCESSING, so a
    stale worker cannot requeue work it no longer owns, and a job that already
    reached a terminal state is untouched.
    """
    from sqlalchemy import text

    if not lease_owner or lease_generation is None:
        logger.warning("release_claim refused: no lease ownership proof (job=%s)", job_id[:14])
        return False
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                params = {
                    "j": job_id,
                    "owner": lease_owner,
                    "gen": int(lease_generation),
                }
                tenant_clause = ""
                if tenant_id is not None:
                    tenant_clause = " AND tenant_id = :tenant"
                    params["tenant"] = tenant_id
                result = session.execute(
                    text(
                        "UPDATE platrixa_async_jobs SET status = 'QUEUED', "
                        "lease_owner = NULL, lease_expires_at = NULL, "
                        "attempt_count = GREATEST(0, attempt_count - 1), "
                        "next_attempt_at = NULL, updated_at = now() "
                        "WHERE job_id = :j AND status = 'PROCESSING' "
                        "  AND lease_owner = :owner AND lease_generation = :gen "
                        "  AND lease_expires_at IS NOT NULL "
                        "  AND lease_expires_at > clock_timestamp()" + tenant_clause
                    ),
                    params,
                )
                accepted = (result.rowcount or 0) == 1
                if not accepted:
                    logger.info(
                        "release_claim refused (fenced out or already final) job=%s",
                        job_id[:14],
                    )
                return accepted
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async job release failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def renew_lease(
    job_id: str,
    *,
    lease_owner: str,
    lease_generation: int,
    lease_seconds: Optional[int] = None,
    tenant_id: Optional[str] = None,
) -> bool:
    """Extend the lease ONLY while this worker still owns it (5K §6).

    Conditional on ``lease_owner`` AND ``lease_generation`` still
    matching, so a worker that has already been fenced out cannot extend
    a lease it no longer holds (renewal failure must never silently
    restore stale ownership). Returns False when renewal is refused —
    the caller must then treat its work as no longer authoritative.

    Stage 2 O1: renewal is ALSO conditional on the lease still being alive
    (``lease_expires_at > clock_timestamp()``). Without that, an expired
    lease could be RESURRECTED by its own lapsed worker — one extra
    statement would restore commit authority that expiry had already
    revoked, which would make :func:`complete_job`'s expiry predicate
    trivially circumventable (renew, then commit). Expiry is therefore a
    real revocation: after it, the only way forward is a fresh claim at a
    new generation.
    """
    from sqlalchemy import text

    if not lease_owner or lease_generation is None:
        return False
    if lease_seconds is None:
        lease_seconds = JOB_LEASE_SECONDS
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                params = {
                    "lease": int(lease_seconds),
                    "j": job_id,
                    "owner": lease_owner,
                    "gen": int(lease_generation),
                }
                tenant_clause = ""
                if tenant_id is not None:
                    tenant_clause = " AND tenant_id = :tenant"
                    params["tenant"] = tenant_id
                result = session.execute(
                    text(
                        "UPDATE platrixa_async_jobs SET "
                        "lease_expires_at = now() + make_interval(secs => :lease), "
                        "updated_at = now() "
                        "WHERE job_id = :j AND status = 'PROCESSING' "
                        "  AND lease_owner = :owner AND lease_generation = :gen "
                        "  AND lease_expires_at IS NOT NULL "
                        "  AND lease_expires_at > clock_timestamp()" + tenant_clause
                    ),
                    params,
                )
                return (result.rowcount or 0) == 1
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("async lease renewal failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


def count_jobs_by_status() -> Dict[str, int]:
    """Diagnostic counters (used by tests / operations)."""
    from sqlalchemy import text

    SessionLocal = _session_factory()
    with SessionLocal() as session:
        rows = session.execute(
            text("SELECT status, COUNT(*) AS n FROM platrixa_async_jobs GROUP BY status")
        ).fetchall()
    return {row[0]: int(row[1]) for row in rows}


# ---------------------------------------------------------------------------
# Webhook endpoint registry (secret hashed; plaintext shown exactly once)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WebhookRecord:
    webhook_id: str
    tenant_id: str
    url: str
    events: List[str]
    secret_sealed: str
    created_at: Optional[datetime]


def register_webhook(
    tenant_id: str,
    url: str,
    events: List[str],
    *,
    secret: Optional[str] = None,
) -> tuple[WebhookRecord, str]:
    """Register a webhook endpoint. Returns (record, plaintext_secret).

    The caller may supply the signing secret; otherwise one is generated
    (CSPRNG). The plaintext secret is returned EXACTLY ONCE here; only
    its SHA-256 hash is stored.
    """
    from sqlalchemy import text

    plain_secret = secret or ("whsec_" + secrets.token_urlsafe(32))
    webhook_id = "wh_" + secrets.token_hex(12)
    sealed = seal_webhook_secret(plain_secret)
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                session.execute(
                    text(
                        "INSERT INTO platrixa_webhook_endpoints "
                        "(webhook_id, tenant_id, url, events, secret_sealed, created_at) "
                        "VALUES (:w, :t, :u, :e, :s, now())"
                    ),
                    {
                        "w": webhook_id,
                        "t": tenant_id,
                        "u": url,
                        "e": json.dumps(list(events)),
                        "s": sealed,
                    },
                )
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("webhook register failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    record = WebhookRecord(
        webhook_id=webhook_id,
        tenant_id=tenant_id,
        url=url,
        events=list(events),
        secret_sealed=sealed,
        created_at=_now(),
    )
    return record, plain_secret


def webhooks_for_event(tenant_id: str, event: str) -> List[WebhookRecord]:
    """Endpoints of one tenant subscribed to ``event`` (worker-side)."""
    from sqlalchemy import text

    try:
        SessionLocal = _session_factory()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        raise AsyncStoreUnavailableError("async store unavailable") from exc
    try:
        with SessionLocal() as session:
            rows = session.execute(
                text(
                    "SELECT webhook_id, tenant_id, url, events, secret_sealed, created_at "
                    "FROM platrixa_webhook_endpoints WHERE tenant_id = :t"
                ),
                {"t": tenant_id},
            ).mappings().all()
        out: List[WebhookRecord] = []
        for row in rows:
            try:
                subscribed = json.loads(row["events"])
            except Exception:
                subscribed = []
            if event in subscribed:
                out.append(
                    WebhookRecord(
                        webhook_id=row["webhook_id"],
                        tenant_id=row["tenant_id"],
                        url=row["url"],
                        events=subscribed,
                        secret_sealed=row["secret_sealed"],
                        created_at=row["created_at"],
                    )
                )
        return out
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("webhook lookup failed: %s", type(exc).__name__)
        raise AsyncStoreUnavailableError("async store unavailable") from exc


# ---------------------------------------------------------------------------
# Signing / verification helpers (pure functions; documented scheme)
# ---------------------------------------------------------------------------


def event_id(job_id: str, event: str) -> str:
    """Deterministic event identity: same job + same event → same id.

    Redeliveries of the same event carry the same id, so consumers can
    deduplicate. (Delivery itself is at-most-once in this deployment.)
    """
    digest = hashlib.sha256(f"{job_id}:{event}".encode("utf-8")).hexdigest()
    return f"evt_{digest[:24]}"


def sign_event(secret: str, timestamp: int, payload_json: str) -> str:
    """HMAC-SHA256 signature over ``f"{timestamp}.{payload_json}"``."""
    mac = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{payload_json}".encode("utf-8"),
        hashlib.sha256,
    )
    return mac.hexdigest()


def verify_event_signature(
    secret: str,
    signature_header: str,
    payload_json: str,
    *,
    now_ts: Optional[int] = None,
) -> bool:
    """Consumer-side verification helper (mirrors the documented scheme).

    Expects ``Platrixa-Signature: t=<unix>,v1=<hex>``. Replay protection:
    the timestamp must be within SIGNATURE_TOLERANCE_SECONDS of now and
    the HMAC must match. Constant-time comparison.
    """
    try:
        parts = dict(
            piece.split("=", 1) for piece in signature_header.split(",") if "=" in piece
        )
        ts = int(parts.get("t", ""))
        sig = parts.get("v1", "")
    except Exception:
        return False
    current = now_ts if now_ts is not None else int(_now().timestamp())
    if abs(current - ts) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = sign_event(secret, ts, payload_json)
    return hmac.compare_digest(expected, sig)


def build_event_payload(
    *,
    event: str,
    event_id_value: str,
    job_id: str,
    result_id: str,
    request_id: Optional[str],
    api_status: str,
    created_at: Optional[datetime],
    updated_at: Optional[datetime],
) -> Dict[str, Any]:
    """The signed webhook payload (metadata only — never raw documents)."""
    return {
        "id": event_id_value,
        "type": event,
        "created_at": (updated_at or created_at or _now()).isoformat() if (updated_at or created_at) else None,
        "data": {
            "job_id": job_id,
            "result_id": result_id,
            "request_id": request_id,
            "api_status": api_status,
        },
    }
