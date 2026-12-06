"""Platrixa — owner-only operational visibility.

WHY THIS EXISTS
---------------
The queue's own reporting primitives (``queue_capacity.pending_summary``,
``queue_capacity.reconcile``) existed as library functions with **no route**
in front of them, and there was no server-side worker presence of any kind:
the only "heartbeat" in the system is a job lease renewal. An operator could
therefore not answer, from outside the process, "how deep is the queue?",
"is the phone claiming?", or "did capacity accounting diverge?".

This router exposes exactly that information, and nothing else:

  * pending/processing/retry counts and both configured bounds;
  * ``reconcile()`` divergence classes (read-only — never repairs);
  * per-worker last activity, DERIVED from lease ownership on PROCESSING
    rows. Deliberately no new heartbeat table: a lease-derived signal cannot
    disagree with the lease the server already enforces, and a worker that
    stops claiming disappears on its own when its lease lapses;
  * admission rejections observed by THIS process;
  * the effective per-tenant rate-limit configuration.

SECURITY
--------
Mounted under ``/v1/owner`` and authorized by the SAME management credential
as key management (``_authorize``): a developer API key can never reach it.
No response contains another tenant's id, transaction text, prompt, candidate
payload or key material. Rejection counters are per process and are labelled
as such — a second instance's counters are not silently merged.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from api.routes.developer_keys import (
    _authorize,
    _error_response,
    _store_error_response,
)

logger = logging.getLogger("platrixa.api")

router = APIRouter(prefix="/v1/owner", tags=["owner"])

API_VERSION = "v1"


def _worker_activity() -> List[Dict[str, Any]]:
    """Lease-derived worker presence: who holds work, and since when.

    A worker appears here only while it owns at least one PROCESSING job.
    ``last_seen`` is the row's ``updated_at``, which every claim, renewal and
    terminal write touches — so this is the server's own record of the
    worker's activity, not a client-supplied claim.
    """
    from sqlalchemy import text

    from backend.auth import async_jobs

    SessionLocal = async_jobs._session_factory()
    with SessionLocal() as session:
        rows = session.execute(
            text(
                "SELECT lease_owner AS worker_id, count(*) AS processing, "
                "       max(updated_at) AS last_seen, "
                "       min(lease_expires_at) AS next_expiry "
                "FROM platrixa_async_jobs "
                "WHERE status = 'PROCESSING' AND lease_owner IS NOT NULL "
                "GROUP BY lease_owner ORDER BY lease_owner"
            )
        ).mappings().all()
    return [
        {
            "worker_id": str(r["worker_id"]),
            "processing": int(r["processing"]),
            "last_seen": r["last_seen"].isoformat() if r["last_seen"] else None,
            "next_lease_expiry": r["next_expiry"].isoformat() if r["next_expiry"] else None,
        }
        for r in rows
    ]


@router.get(
    "/queue/status",
    responses={
        403: {"description": "Management authorization failed"},
        503: {"description": "Store unavailable (fail closed)"},
    },
)
def queue_status(
    request: Request,
    x_platrixa_management_token: Optional[str] = Header(default=None),
):
    """Owner-only snapshot of queue depth, capacity, reconciliation and workers."""
    from backend.auth import queue_capacity, tenant_rate_limit

    _authorize(request)

    try:
        summary = queue_capacity.pending_summary()
        reconciliation = queue_capacity.reconcile()
        workers = _worker_activity()
        rejections = queue_capacity.rejection_snapshot()
    except Exception as exc:
        logger.warning("owner queue status unavailable: %s", type(exc).__name__)
        return _store_error_response(request)

    rate_limit, rate_window = tenant_rate_limit.limits()

    return JSONResponse(
        status_code=200,
        content={
            "api_version": API_VERSION,
            "queue": summary,
            "reconciliation": reconciliation,
            "workers": workers,
            "admission": {
                "rejections": rejections,
                "scope": "this API process only",
            },
            "rate_limit": {
                "tenant_limit": rate_limit,
                "window_seconds": rate_window,
                "enabled": rate_limit > 0,
            },
        },
    )


@router.get(
    "/usage",
    responses={
        403: {"description": "Management authorization failed"},
        503: {"description": "Store unavailable (fail closed)"},
    },
)
def usage_report(
    request: Request,
    x_platrixa_management_token: Optional[str] = Header(default=None),
):
    """Owner-only per-tenant usage report for the private beta.

    Answers, for every provisioned tenant: which keys are active/revoked, how
    many jobs and accounting transactions were submitted, how deep their backlog
    is, the oldest pending instant, processing/retry counts, failed and
    review-required outcomes, blocked/deferred batch transactions, both quotas
    (jobs and transactions) and durable throttling events.

    Developer-facing routes never expose this; it requires the SAME management
    credential as key management and contains no transaction text, candidate
    payload, prompt or key material — only counts and timestamps.
    """
    from sqlalchemy import text

    from backend.auth import (
        async_jobs,
        batch_jobs,
        queue_capacity,
        tenant_rate_limit,
        transaction_quota,
    )
    from backend.auth import api_keys as key_store

    _authorize(request)

    try:
        SessionLocal = async_jobs._session_factory()
        keys_table = key_store.api_key_model().__tablename__
        with SessionLocal() as session:
            job_rows = session.execute(
                text(
                    """SELECT tenant_id,
                       count(*) FILTER (WHERE kind = 'inference') AS jobs,
                       coalesce(sum(transaction_count) FILTER (WHERE kind = 'inference'), 0) AS transactions,
                       count(*) FILTER (WHERE kind = 'inference' AND status = 'COMPLETED') AS completed,
                       count(*) FILTER (WHERE kind = 'inference' AND status = 'FAILED') AS failed,
                       count(*) FILTER (WHERE kind = 'inference' AND status = 'PROCESSING') AS processing,
                       count(*) FILTER (WHERE kind = 'inference' AND status = 'RETRY_WAIT') AS retry_wait,
                       count(*) FILTER (WHERE kind = 'inference' AND status IN ('QUEUED','PROCESSING','RETRY_WAIT')) AS pending,
                       min(created_at) FILTER (WHERE kind = 'inference' AND status IN ('QUEUED','PROCESSING','RETRY_WAIT')) AS oldest_pending_at
                    FROM platrixa_async_jobs GROUP BY tenant_id ORDER BY tenant_id"""
                )
            ).mappings().all()
            batch_rows = session.execute(
                text(
                    """SELECT tenant_id,
                       count(*) FILTER (WHERE status = 'VERIFIED') AS verified,
                       count(*) FILTER (WHERE status = 'REVIEW_REQUIRED') AS review_required,
                       count(*) FILTER (WHERE status = 'UNSUPPORTED') AS unsupported,
                       count(*) FILTER (WHERE status = 'FAILED') AS failed,
                       count(*) FILTER (WHERE status = 'BLOCKED') AS blocked,
                       count(*) FILTER (WHERE status = 'DEFERRED') AS deferred,
                       count(*) FILTER (WHERE status = 'PENDING') AS pending
                    FROM platrixa_batch_transactions GROUP BY tenant_id ORDER BY tenant_id"""
                )
            ).mappings().all()
            key_rows = session.execute(
                text(
                    "SELECT tenant_id, "
                    " count(*) FILTER (WHERE status = 'ACTIVE') AS active, "
                    " count(*) FILTER (WHERE status = 'REVOKED') AS revoked "
                    f"FROM {keys_table} GROUP BY tenant_id ORDER BY tenant_id"
                )
            ).mappings().all()
            job_quota_rows = session.execute(
                text(
                    "SELECT tenant_id, monthly_limit, current_month_usage, usage_month, is_active "
                    "FROM platrixa_tenant_quotas ORDER BY tenant_id"
                )
            ).mappings().all()
        rate_events = tenant_rate_limit.event_counts()
        tx_quotas = {row["tenant_id"]: row for row in transaction_quota.usage_all()}
        summary = queue_capacity.pending_summary()
    except Exception as exc:
        logger.warning("owner usage report unavailable: %s", type(exc).__name__)
        return _store_error_response(request)

    rate_limit, rate_window = tenant_rate_limit.limits()
    bounds = batch_jobs.limits()

    tenants: Dict[str, Dict[str, Any]] = {}

    def _slot(tenant_id: str) -> Dict[str, Any]:
        return tenants.setdefault(
            tenant_id,
            {
                "tenant_id": tenant_id,
                "keys": {"active": 0, "revoked": 0},
                "jobs": {
                    "total": 0,
                    "completed": 0,
                    "failed": 0,
                    "processing": 0,
                    "retry_wait": 0,
                    "pending": 0,
                    "oldest_pending_at": None,
                },
                "transactions": {
                    "admitted_by_jobs": 0,
                    "verified": 0,
                    "review_required": 0,
                    "unsupported": 0,
                    "failed": 0,
                    "blocked": 0,
                    "deferred": 0,
                    "pending": 0,
                },
                "quota": {
                    "jobs": None,
                    "transactions": None,
                    "window": "current UTC month (usage_month on each quota row)",
                },
                "rate_limit": {
                    "rejected": 0,
                    "last_rejected_at": None,
                    "limit": rate_limit,
                    "window_seconds": rate_window,
                },
            },
        )

    for row in job_rows:
        slot = _slot(str(row["tenant_id"]))
        # Every counter here is inference-only and ALL-TIME (rows still present
        # in the store). The quota block below is a MONTH bucket. The two are
        # labelled separately so a lifetime job count is never compared with a
        # monthly allowance as if they were the same window.
        slot["jobs"] = {
            "window": "all_time",
            "unit": "jobs (one per admitted job, regardless of transaction_count)",
            "total": int(row["jobs"]),
            "completed": int(row["completed"]),
            "failed": int(row["failed"]),
            "processing": int(row["processing"]),
            "retry_wait": int(row["retry_wait"]),
            "pending": int(row["pending"]),
            "oldest_pending_at": row["oldest_pending_at"].isoformat()
            if row["oldest_pending_at"]
            else None,
        }
        slot["transactions"]["admitted_by_jobs"] = int(row["transactions"])

    for row in batch_rows:
        slot = _slot(str(row["tenant_id"]))
        for key in (
            "verified",
            "review_required",
            "unsupported",
            "failed",
            "blocked",
            "deferred",
            "pending",
        ):
            slot["transactions"][key] = int(row[key])

    for row in key_rows:
        slot = _slot(str(row["tenant_id"]))
        slot["keys"] = {"active": int(row["active"]), "revoked": int(row["revoked"])}

    for row in job_quota_rows:
        slot = _slot(str(row["tenant_id"]))
        slot["quota"]["jobs"] = {
            "unit": "admitted job units",
            "monthly_limit": int(row["monthly_limit"]),
            "used": int(row["current_month_usage"]),
            "usage_month": row["usage_month"],
            "active": bool(row["is_active"]),
        }

    for tenant_id, quota in tx_quotas.items():
        _slot(tenant_id)["quota"]["transactions"] = {
            "unit": "admitted accounting transactions",
            "monthly_limit": int(quota["monthly_limit"]),
            "used": int(quota["used"]),
            "remaining": int(quota["remaining"]),
            "usage_month": quota.get("usage_month"),
        }

    for tenant_id, events in rate_events.items():
        slot = _slot(tenant_id)
        slot["rate_limit"]["rejected"] = int(events["rejected"])
        slot["rate_limit"]["last_rejected_at"] = events["last_rejected_at"]

    return JSONResponse(
        status_code=200,
        content={
            "api_version": API_VERSION,
            "tenants": [tenants[key] for key in sorted(tenants)],
            "tenant_count": len(tenants),
            "batch": {
                "max_transactions": bounds["max_transactions"],
                "max_bytes": bounds["max_bytes"],
                "max_input_chars": bounds["max_input_chars"],
                "budget_seconds": bounds["budget_seconds"],
            },
            "quota_units": {
                "jobs": "admitted API jobs",
                "transactions": "admitted accounting transactions",
            },
            "reporting_windows": {
                "jobs": (
                    "all_time counts of rows still present in "
                    "platrixa_async_jobs (kind='inference')"
                ),
                "transactions": (
                    "all_time per-transaction states still present in "
                    "platrixa_batch_transactions"
                ),
                "quota": (
                    "current UTC calendar month, from each tenant's quota rows "
                    "(jobs and transactions are separate meters)"
                ),
            },
            "queue": summary,
        },
    )


# ---------------------------------------------------------------------------
# Worker credentials (owner plane) — issue / list / revoke
#
# The device worker authenticates with its OWN credential, never a customer key
# (see backend/auth/worker_credentials.py and the worker guard in
# api/routes/inference_api.py). This is the only place one can be created or
# revoked, and it requires the management credential.
#
# The raw credential is returned EXACTLY ONCE, at issue time. It is never
# logged, never listed and never stored in recoverable form (only its SHA-256
# digest is persisted), so a lost worker credential is replaced, not recovered.
# ---------------------------------------------------------------------------


class WorkerCredentialIssueRequest(BaseModel):
    tenant_id: str = Field(
        ...,
        description="Tenant the worker may operate. Server-derived scope: the worker cannot choose another.",
    )
    label: str = Field(default="", max_length=120, description="Operator label (never a secret)")


@router.post(
    "/worker-credentials",
    status_code=201,
    responses={
        400: {"description": "Invalid tenant id or label"},
        403: {"description": "Management authorization failed"},
        404: {"description": "TENANT_NOT_FOUND — no such tenant in the key registry"},
        503: {"description": "Store unavailable (fail closed)"},
    },
)
def issue_worker_credential(request: Request, payload: WorkerCredentialIssueRequest):
    """Issue ONE worker credential bound to ``tenant_id``. Secret revealed once."""
    from backend.auth import api_keys as key_store
    from backend.auth import worker_credentials

    _authorize(request)

    tenant = worker_credentials.validate_tenant_id(payload.tenant_id)
    if tenant is None:
        return _error_response(
            400,
            "TENANT_ID_INVALID",
            "tenant_id must match " + worker_credentials.TENANT_ID_PATTERN,
            request.headers.get("x-request-id"),
        )
    try:
        known = key_store.tenant_exists(tenant)
    except key_store.ApiKeyStoreError:
        return _store_error_response(request)
    if not known:
        return _error_response(
            404,
            "TENANT_NOT_FOUND",
            "no such tenant; provision the tenant before issuing a worker credential",
            request.headers.get("x-request-id"),
        )

    try:
        issued = worker_credentials.issue_credential(tenant, payload.label)
    except worker_credentials.WorkerCredentialError as exc:
        return _error_response(
            400, "WORKER_CREDENTIAL_INVALID", str(exc), request.headers.get("x-request-id")
        )
    except worker_credentials.WorkerCredentialStoreUnavailableError:
        return _store_error_response(request)

    return JSONResponse(
        status_code=201,
        content={
            "api_version": API_VERSION,
            "credential": issued,
            "reveal": (
                "returned exactly once; place it in the worker's PLATRIXA_WORKER_SERVICE_KEY "
                "(format <tenant_id>:<secret>). It cannot be retrieved again."
            ),
        },
    )


@router.get(
    "/worker-credentials",
    responses={
        403: {"description": "Management authorization failed"},
        503: {"description": "Store unavailable (fail closed)"},
    },
)
def list_worker_credentials(
    request: Request,
    tenant_id: str,
    x_platrixa_management_token: Optional[str] = Header(default=None),
):
    """Masked worker-credential metadata for one tenant. No secret material."""
    from backend.auth import worker_credentials

    _authorize(request)
    try:
        credentials = worker_credentials.list_credentials(tenant_id)
    except worker_credentials.WorkerCredentialError:
        return _error_response(
            400, "TENANT_ID_INVALID", "tenant_id is invalid", request.headers.get("x-request-id")
        )
    except worker_credentials.WorkerCredentialStoreUnavailableError:
        return _store_error_response(request)
    return {"api_version": API_VERSION, "credentials": credentials}


@router.post(
    "/worker-credentials/{credential_id}/revoke",
    responses={
        403: {"description": "Management authorization failed"},
        404: {"description": "No such credential for that tenant"},
        503: {"description": "Store unavailable (fail closed)"},
    },
)
def revoke_worker_credential(
    request: Request,
    credential_id: str,
    tenant_id: str,
    x_platrixa_management_token: Optional[str] = Header(default=None),
):
    """Revoke ONE worker credential. Takes effect at commit; idempotent."""
    from backend.auth import worker_credentials

    _authorize(request)
    try:
        view = worker_credentials.revoke_credential(tenant_id, credential_id)
    except worker_credentials.WorkerCredentialError:
        return _error_response(
            400, "TENANT_ID_INVALID", "tenant_id is invalid", request.headers.get("x-request-id")
        )
    except worker_credentials.WorkerCredentialStoreUnavailableError:
        return _store_error_response(request)
    if view is None:
        return _error_response(
            404,
            "WORKER_CREDENTIAL_NOT_FOUND",
            "no such worker credential for this tenant",
            request.headers.get("x-request-id"),
        )
    return {"api_version": API_VERSION, "credential": view}


# ---------------------------------------------------------------------------
# Quota adjustment (owner plane) — atomic, audited, usage-preserving
# ---------------------------------------------------------------------------


class QuotaAdjustmentRequest(BaseModel):
    monthly_limit: Optional[int] = Field(
        default=None, ge=0, le=1_000_000, description="Admitted jobs per month (tenant-wide)"
    )
    monthly_transaction_limit: Optional[int] = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description="Admitted accounting transactions per month",
    )


@router.patch(
    "/tenants/{tenant_id}/quotas",
    responses={
        400: {"description": "Invalid limit or no limit supplied"},
        403: {"description": "Management authorization failed"},
        404: {"description": "No such tenant"},
        409: {"description": "QUOTA_ROW_MISSING — the tenant has no job quota row to adjust"},
        503: {"description": "Store unavailable (fail closed)"},
    },
)
async def adjust_tenant_quotas(request: Request, tenant_id: str):
    """Adjust one tenant's job and/or transaction ceiling — one transaction.

    Usage is preserved (only the ceiling moves), both meters change together,
    and every adjustment writes an audit row in the same commit.
    """
    from backend.auth import quota_admin

    owner_tenant = _authorize(request)
    try:
        body = await request.json()
    except Exception:
        return _error_response(
            400, "REQUEST_MALFORMED", "request body could not be parsed as JSON",
            request.headers.get("x-request-id"),
        )
    if not isinstance(body, dict):
        return _error_response(
            400, "REQUEST_MALFORMED", "request body must be a JSON object",
            request.headers.get("x-request-id"),
        )
    try:
        payload = QuotaAdjustmentRequest(**body)
    except Exception:
        return _error_response(
            400,
            "QUOTA_ADJUSTMENT_INVALID",
            "monthly_limit / monthly_transaction_limit must be integers between 0 and 1000000",
            request.headers.get("x-request-id"),
        )

    try:
        result = quota_admin.set_tenant_quotas(
            tenant_id,
            monthly_limit=payload.monthly_limit,
            monthly_transaction_limit=payload.monthly_transaction_limit,
            actor=owner_tenant,
        )
    except quota_admin.QuotaTargetNotFoundError:
        return _error_response(
            404, "TENANT_NOT_FOUND", "no such tenant", request.headers.get("x-request-id")
        )
    except quota_admin.QuotaRowMissingError as exc:
        # Nothing was changed and nothing was audited: report the real reason
        # instead of a 200 for a no-op.
        return _error_response(
            409, "QUOTA_ROW_MISSING", str(exc), request.headers.get("x-request-id")
        )
    except quota_admin.QuotaAdjustmentError as exc:
        return _error_response(
            400, "QUOTA_ADJUSTMENT_INVALID", str(exc), request.headers.get("x-request-id")
        )
    except quota_admin.QuotaStoreUnavailableError:
        return _store_error_response(request)

    return {"api_version": API_VERSION, **result}


@router.get(
    "/tenants/{tenant_id}/quotas/adjustments",
    responses={
        400: {"description": "Invalid tenant id"},
        403: {"description": "Management authorization failed"},
        503: {"description": "Store unavailable (fail closed)"},
    },
)
def list_quota_adjustments(
    request: Request,
    tenant_id: str,
    limit: int = 50,
    x_platrixa_management_token: Optional[str] = Header(default=None),
):
    """The owner-visible audit trail of quota changes for one tenant."""
    from backend.auth import quota_admin

    _authorize(request)
    try:
        adjustments = quota_admin.list_adjustments(tenant_id, limit)
    except quota_admin.QuotaAdjustmentError:
        return _error_response(
            400, "TENANT_ID_INVALID", "tenant_id is invalid", request.headers.get("x-request-id")
        )
    except quota_admin.QuotaStoreUnavailableError:
        return _store_error_response(request)
    return {"api_version": API_VERSION, "tenant_id": tenant_id, "adjustments": adjustments}
