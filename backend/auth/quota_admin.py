"""Platrixa — owner-plane quota adjustment (atomic, audited, usage-preserving).

WHY THIS EXISTS
===============
Both meters are enforced in the request path — the per-tenant JOB quota in
``platrixa_tenant_quotas`` (backend/auth/gate.py) and the ACCOUNTING-TRANSACTION
quota in ``platrixa_tenant_transaction_quotas``
(backend/auth/transaction_quota.py) — but there was no authorized way to change
either one after provisioning. That left two bad options: a direct SQL edit with
no record, or re-provisioning a tenant (which destroys its credential lineage and
its history).

This module is the missing owner operation. It is deliberately small and
deliberately atomic:

  * ONE database transaction updates BOTH quota tables and appends the audit
    rows. There is no window where the job limit changed but the transaction
    limit did not, and no adjustment can exist without its audit record.
  * USAGE IS PRESERVED. Only the ceiling moves. An adjustment can tighten a
    tenant immediately (used > new limit ⇒ further admissions are refused) but
    it never rewrites history and never resets a month bucket.
  * The target tenant must EXIST in the key registry. A typo cannot create a
    quota row for a tenant that does not exist (which would otherwise be a
    silent, unreadable control).
  * Range validation is closed: 0..1,000,000 for both limits. ``0`` is a valid,
    meaningful setting (pause admissions) and is not treated as "unset".

WHAT THIS DOES NOT DO
=====================
It does not refund, replay or recalculate usage; it does not touch the queue; it
does not change a credential. Historical jobs and results are untouched.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger("platrixa.api")

TABLE = "platrixa_quota_adjustments"

MAX_MONTHLY_LIMIT = 1_000_000
MAX_ACTOR_LEN = 120

_TENANT_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")

_DDL = """
CREATE TABLE IF NOT EXISTS platrixa_quota_adjustments (
    adjustment_id VARCHAR(36)  PRIMARY KEY,
    tenant_id     VARCHAR(64)  NOT NULL,
    actor         VARCHAR(120) NOT NULL,
    field         VARCHAR(64)  NOT NULL,
    old_value     INTEGER      NULL,
    new_value     INTEGER      NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_platrixa_quota_adjustments_tenant
    ON platrixa_quota_adjustments (tenant_id, created_at DESC);
"""


class QuotaAdjustmentError(Exception):
    """Invalid adjustment input (→ 400)."""


class QuotaTargetNotFoundError(QuotaAdjustmentError):
    """The named tenant does not exist (→ 404)."""


class QuotaStoreUnavailableError(Exception):
    """The quota store could not be read/written (→ 503, fail closed)."""


def _validate_limit(field: str, raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise QuotaAdjustmentError(f"{field} must be an integer")
    if raw < 0 or raw > MAX_MONTHLY_LIMIT:
        raise QuotaAdjustmentError(
            f"{field} must be between 0 and {MAX_MONTHLY_LIMIT}"
        )
    return raw


def _validate_tenant(tenant_id: Any) -> str:
    if not isinstance(tenant_id, str):
        raise QuotaAdjustmentError("tenant_id is required")
    tenant = tenant_id.strip()
    if not tenant or tenant != tenant_id or len(tenant) > 64 or not _TENANT_RE.match(tenant):
        raise QuotaAdjustmentError("tenant_id must be a lowercase slug (1-64 chars)")
    return tenant


def _validate_actor(actor: Any) -> str:
    value = (actor or "owner").strip() if isinstance(actor, str) else "owner"
    if not value:
        value = "owner"
    return value[:MAX_ACTOR_LEN]


def _ensure_schema(session) -> None:
    from sqlalchemy import text

    session.execute(text(_DDL))


def set_tenant_quotas(
    tenant_id: str,
    *,
    monthly_limit: Optional[int] = None,
    monthly_transaction_limit: Optional[int] = None,
    actor: str = "owner",
) -> Dict[str, Any]:
    """Atomically adjust one tenant's job and/or transaction quota.

    Returns the effective limits plus the audit ids written. Raises
    :class:`QuotaTargetNotFoundError`, :class:`QuotaAdjustmentError` or
    :class:`QuotaStoreUnavailableError`; nothing is written on any of them.
    """
    from sqlalchemy import text

    from backend.auth import transaction_quota
    from backend.auth.gate import _metering_database_url

    tenant = _validate_tenant(tenant_id)
    job_limit = _validate_limit("monthly_limit", monthly_limit)
    tx_limit = _validate_limit("monthly_transaction_limit", monthly_transaction_limit)
    if job_limit is None and tx_limit is None:
        raise QuotaAdjustmentError(
            "at least one of monthly_limit / monthly_transaction_limit is required"
        )
    who = _validate_actor(actor)

    if not (_metering_database_url() or "").strip():
        raise QuotaStoreUnavailableError("quota store not configured")

    try:
        # Both schemas must exist before the single adjustment transaction.
        from backend.auth import api_keys as key_store

        key_store._session_factory()
        transaction_quota.ensure_schema_for_current_store()
        SessionLocal = key_store._session_factory()
    except Exception as exc:
        logger.warning("quota adjustment store unavailable: %s", type(exc).__name__)
        raise QuotaStoreUnavailableError("quota store unavailable") from exc

    adjustments: List[Dict[str, Any]] = []
    try:
        with SessionLocal() as session:
            with session.begin():
                _ensure_schema(session)

                exists = session.execute(
                    text("SELECT 1 FROM platrixa_api_keys WHERE tenant_id = :t LIMIT 1"),
                    {"t": tenant},
                ).first()
                if exists is None:
                    raise QuotaTargetNotFoundError("no such tenant")

                if job_limit is not None:
                    current_job = session.execute(
                        text(
                            "SELECT max(monthly_limit) AS limit "
                            "FROM platrixa_tenant_quotas WHERE tenant_id = :t"
                        ),
                        {"t": tenant},
                    ).mappings().first()
                    old_job = (
                        int(current_job["limit"])
                        if current_job is not None and current_job["limit"] is not None
                        else None
                    )
                    result = session.execute(
                        text(
                            "UPDATE platrixa_tenant_quotas SET monthly_limit = :l "
                            "WHERE tenant_id = :t"
                        ),
                        {"l": int(job_limit), "t": tenant},
                    )
                    adjustments.append(
                        {
                            "field": "monthly_limit",
                            "old_value": old_job,
                            "new_value": int(job_limit),
                            "quota_rows_updated": int(result.rowcount or 0),
                        }
                    )

                if tx_limit is not None:
                    current_tx = session.execute(
                        text(
                            "SELECT monthly_limit, used, usage_month "
                            "FROM platrixa_tenant_transaction_quotas "
                            "WHERE tenant_id = :t FOR UPDATE"
                        ),
                        {"t": tenant},
                    ).mappings().first()
                    old_tx = (
                        int(current_tx["monthly_limit"]) if current_tx is not None else None
                    )
                    if current_tx is None:
                        session.execute(
                            text(
                                "INSERT INTO platrixa_tenant_transaction_quotas "
                                "(tenant_id, monthly_limit, used, usage_month, updated_at) "
                                "VALUES (:t, :l, 0, "
                                "        to_char(now() AT TIME ZONE 'utc', 'YYYY-MM'), now())"
                            ),
                            {"t": tenant, "l": int(tx_limit)},
                        )
                    else:
                        # Only the ceiling moves; `used`/`usage_month` are kept.
                        session.execute(
                            text(
                                "UPDATE platrixa_tenant_transaction_quotas "
                                "SET monthly_limit = :l, updated_at = now() "
                                "WHERE tenant_id = :t"
                            ),
                            {"l": int(tx_limit), "t": tenant},
                        )
                    adjustments.append(
                        {
                            "field": "monthly_transaction_limit",
                            "old_value": old_tx,
                            "new_value": int(tx_limit),
                        }
                    )

                for change in adjustments:
                    adjustment_id = str(uuid.uuid4())
                    change["adjustment_id"] = adjustment_id
                    change["actor"] = who
                    session.execute(
                        text(
                            "INSERT INTO platrixa_quota_adjustments "
                            "(adjustment_id, tenant_id, actor, field, old_value, new_value, created_at) "
                            "VALUES (:a, :t, :who, :f, :old, :new, now())"
                        ),
                        {
                            "a": adjustment_id,
                            "t": tenant,
                            "who": who,
                            "f": change["field"],
                            "old": change["old_value"],
                            "new": change["new_value"],
                        },
                    )

                # Read back the EFFECTIVE state inside the same transaction so the
                # response can never report a limit the commit did not apply.
                job_rows = session.execute(
                    text(
                        "SELECT monthly_limit, current_month_usage, usage_month "
                        "FROM platrixa_tenant_quotas WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                ).mappings().all()
                tx_row = session.execute(
                    text(
                        "SELECT monthly_limit, used, usage_month "
                        "FROM platrixa_tenant_transaction_quotas WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                ).mappings().first()
    except QuotaAdjustmentError:
        raise
    except Exception as exc:
        logger.warning("quota adjustment failed: %s", type(exc).__name__)
        raise QuotaStoreUnavailableError("quota store unavailable") from exc

    return {
        "tenant_id": tenant,
        "adjusted_by": who,
        "adjustments": adjustments,
        "job_quota": {
            "monthly_limit": (
                int(job_rows[0]["monthly_limit"]) if job_rows else None
            ),
            "credential_buckets": len(job_rows),
            "usage_note": "job usage is counted per credential; the limit is tenant-wide",
        },
        "transaction_quota": {
            "monthly_limit": int(tx_row["monthly_limit"]) if tx_row else None,
            "used": int(tx_row["used"]) if tx_row else 0,
            "usage_month": str(tx_row["usage_month"]) if tx_row else None,
            "remaining": (
                max(0, int(tx_row["monthly_limit"]) - int(tx_row["used"]))
                if tx_row
                else None
            ),
        },
    }


def list_adjustments(tenant_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    """The audit trail for one tenant, newest first. Read-only."""
    from sqlalchemy import text

    from backend.auth import api_keys as key_store

    tenant = _validate_tenant(tenant_id)
    bounded = max(1, min(int(limit or 50), 200))
    try:
        SessionLocal = key_store._session_factory()
        with SessionLocal() as session:
            _ensure_schema(session)
            session.commit()
            rows = session.execute(
                text(
                    "SELECT adjustment_id, tenant_id, actor, field, old_value, new_value, created_at "
                    "FROM platrixa_quota_adjustments WHERE tenant_id = :t "
                    "ORDER BY created_at DESC, adjustment_id DESC LIMIT :n"
                ),
                {"t": tenant, "n": bounded},
            ).mappings().all()
    except QuotaAdjustmentError:
        raise
    except Exception as exc:
        logger.warning("quota adjustment listing failed: %s", type(exc).__name__)
        raise QuotaStoreUnavailableError("quota store unavailable") from exc

    return [
        {
            "adjustment_id": row["adjustment_id"],
            "tenant_id": row["tenant_id"],
            "actor": row["actor"],
            "field": row["field"],
            "old_value": row["old_value"],
            "new_value": row["new_value"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        }
        for row in rows
    ]
