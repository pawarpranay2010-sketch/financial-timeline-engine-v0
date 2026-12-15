"""Platrixa — dedicated WORKER credential registry (M3 security boundary).

WHY THIS EXISTS
===============
The device worker used to authenticate with a *customer tenant API key*. That
made two different authorities share one credential class:

  * a customer key could operate worker routes (claim, lease, result, release,
    failure), and
  * a worker had to hold a customer secret to do its job at all.

This module gives the worker its own credential, stored in the SAME metering
PostgreSQL store as the rest of the admission plane, with three properties:

  * **hash-only persistence** — only ``sha256(secret)`` is stored. The raw
    secret exists at issue time (returned exactly once) and inside the worker's
    own environment; it is never written here, never logged, never listed.
  * **explicit revocation** — a revoked credential stops authenticating at
    commit, because the lookup filters ``revoked_at IS NULL``.
  * **server-derived tenant scope** — the tenant comes from the stored row
    selected by the *secret*, never from a header, body field or path segment.

CREDENTIAL FORMAT (canonical, deliberately unambiguous)
=======================================================
::

    <tenant_id>:<secret>

  * exactly ONE ``:`` in the whole value;
  * ``tenant_id`` matches ``[A-Za-z0-9][A-Za-z0-9._-]{0,63}``;
  * ``secret`` is 16-256 printable ASCII characters, no whitespace, no colon;
  * no leading/trailing whitespace is accepted or stripped — a value that
    differs from what the operator issued is REJECTED, never silently
    normalised into a different credential.

The value is transported in the existing ``X-Platrixa-API-Key`` header: the
transport is unchanged, the credential CLASS is what separates worker traffic
from customer traffic. A customer ``plx_<env>_...`` key cannot parse as a
worker credential, and a worker credential is not present in the customer key
registry, so neither can authenticate on the other's routes.

DENY BY DEFAULT
===============
An unconfigured store, an absent credential, a malformed credential, an
unknown secret and a revoked credential are ALL denials. There is no fallback
to customer keys, no anonymous mode and no development default.

A store outage raises :class:`WorkerCredentialStoreUnavailableError` so the
HTTP layer answers 503 (fail closed) instead of pretending the credential did
not match: an outage is an operational fact, not an authentication verdict.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("platrixa.api")

# Tablename deliberately distinct from the customer registry: one table, one
# credential class, no mixed rows to filter by mistake.
TABLE = "platrixa_worker_credentials"

TENANT_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_TENANT_ID_RE = re.compile(r"^" + TENANT_ID_PATTERN + r"$")

# Printable ASCII excluding SPACE: no whitespace, no control characters.
SECRET_MIN_LENGTH = 16
SECRET_MAX_LENGTH = 256
_SECRET_RE = re.compile(r"^[\x21-\x7E]{" + str(SECRET_MIN_LENGTH) + "," + str(SECRET_MAX_LENGTH) + r"}$")

MAX_LABEL_LEN = 120

_DDL = """
CREATE TABLE IF NOT EXISTS platrixa_worker_credentials (
    credential_id VARCHAR(36)  PRIMARY KEY,
    tenant_id     VARCHAR(64)  NOT NULL,
    label         VARCHAR(120) NOT NULL DEFAULT '',
    secret_hash   VARCHAR(64)  NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    revoked_at    TIMESTAMPTZ  NULL,
    last_used_at  TIMESTAMPTZ  NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_platrixa_worker_credentials_hash
    ON platrixa_worker_credentials (secret_hash);

CREATE INDEX IF NOT EXISTS idx_platrixa_worker_credentials_tenant
    ON platrixa_worker_credentials (tenant_id, created_at DESC);
"""


class WorkerCredentialStoreUnavailableError(Exception):
    """The credential store could not be read/written (fail closed → 503)."""


class WorkerCredentialError(Exception):
    """A request to issue/revoke a credential was invalid (→ 400)."""


@dataclass(frozen=True)
class WorkerCredential:
    """The authenticated worker identity. Contains NO secret material."""

    credential_id: str
    tenant_id: str
    label: str


_schema_ensured: set = set()
_schema_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Parsing + hashing (no store access, unit-testable in isolation)
# ---------------------------------------------------------------------------


def parse_credential(raw: Any) -> Optional[Tuple[str, str]]:
    """``(tenant_id, secret)`` for a well-formed credential, else ``None``.

    Strict by design: exactly one separator, bounded tenant id, bounded
    printable secret, and no normalisation of any kind.
    """
    if not isinstance(raw, str) or not raw:
        return None
    if raw != raw.strip():
        return None
    tenant, sep, secret = raw.partition(":")
    if not sep or ":" in secret:
        return None
    if not _TENANT_ID_RE.match(tenant):
        return None
    if not _SECRET_RE.match(secret):
        return None
    return tenant, secret


def hash_secret(secret: str) -> str:
    """The only persisted form of a worker secret."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def validate_tenant_id(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    return value if _TENANT_ID_RE.match(value) else None


def validate_label(raw: Any) -> Optional[str]:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if len(value) > MAX_LABEL_LEN:
        return None
    return value


# ---------------------------------------------------------------------------
# Store wiring (same metering store as admission; no second database)
# ---------------------------------------------------------------------------


def _session_factory():
    from backend.auth.async_jobs import AsyncStoreUnavailableError
    from backend.auth.async_jobs import _session_factory as _canonical_factory

    try:
        return _canonical_factory()
    except AsyncStoreUnavailableError:
        raise
    except Exception as exc:  # defensive: never degrade to open
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc


def _ensure_schema() -> None:
    """Apply the idempotent DDL once per store URL."""
    from backend.auth.gate import _metering_database_url
    from sqlalchemy import text

    url = _metering_database_url() or ""
    if url in _schema_ensured:
        return
    with _schema_lock:
        if url in _schema_ensured:
            return
        try:
            from backend.auth.schema_gate import lock_schema_bootstrap

            SessionLocal = _session_factory()
            with SessionLocal() as session:
                with session.begin():
                    lock_schema_bootstrap(session)
                    session.execute(text(_DDL))
        except WorkerCredentialStoreUnavailableError:
            raise
        except Exception as exc:
            logger.warning("worker credential schema ensure failed: %s", type(exc).__name__)
            raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc
        _schema_ensured.add(url)


def reset_schema_cache() -> None:
    """Test hook: forget which store URLs have had their DDL applied."""
    with _schema_lock:
        _schema_ensured.clear()


# ---------------------------------------------------------------------------
# Lifecycle operations (owner plane)
# ---------------------------------------------------------------------------


def issue_credential(tenant_id: str, label: Optional[str] = None) -> Dict[str, Any]:
    """Issue ONE credential for ``tenant_id``; the raw value is returned ONCE.

    Raises :class:`WorkerCredentialError` for an invalid tenant/label and
    :class:`WorkerCredentialStoreUnavailableError` when the store cannot be
    written. There is deliberately no "reissue": a lost worker credential is
    replaced by issuing a new one and revoking the old one.
    """
    from sqlalchemy import text

    tenant = validate_tenant_id(tenant_id)
    if tenant is None:
        raise WorkerCredentialError("tenant_id must match " + TENANT_ID_PATTERN)
    clean_label = validate_label(label)
    if clean_label is None:
        raise WorkerCredentialError("label must be at most 120 characters")

    _ensure_schema()

    credential_id = str(uuid.uuid4())
    # 32 bytes from the OS CSPRNG, url-safe base64 → 43 printable ASCII chars.
    secret = secrets.token_urlsafe(32)
    raw = f"{tenant}:{secret}"
    # Defensive: a generated value that our own parser rejects is a bug, not a
    # credential. Refuse rather than persist something unusable.
    if parse_credential(raw) is None:
        raise WorkerCredentialError("generated credential failed its own parser")

    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                row = session.execute(
                    text(
                        "INSERT INTO platrixa_worker_credentials "
                        "(credential_id, tenant_id, label, secret_hash, created_at) "
                        "VALUES (:c, :t, :l, :h, now()) RETURNING created_at"
                    ),
                    {
                        "c": credential_id,
                        "t": tenant,
                        "l": clean_label,
                        "h": hash_secret(secret),
                    },
                ).mappings().first()
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential issue failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return {
        "credential_id": credential_id,
        "tenant_id": tenant,
        "label": clean_label,
        "credential": raw,
        "created_at": row["created_at"].isoformat() if row and row["created_at"] else None,
    }


def list_credentials(tenant_id: str) -> List[Dict[str, Any]]:
    """Masked metadata for one tenant. NEVER returns the secret or its hash."""
    from sqlalchemy import text

    tenant = validate_tenant_id(tenant_id)
    if tenant is None:
        raise WorkerCredentialError("tenant_id must match " + TENANT_ID_PATTERN)

    _ensure_schema()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            rows = session.execute(
                text(
                    "SELECT credential_id, tenant_id, label, created_at, revoked_at, last_used_at "
                    "FROM platrixa_worker_credentials WHERE tenant_id = :t "
                    "ORDER BY created_at DESC, credential_id DESC"
                ),
                {"t": tenant},
            ).mappings().all()
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential list failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return [
        {
            "credential_id": row["credential_id"],
            "tenant_id": row["tenant_id"],
            "label": row["label"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "revoked_at": row["revoked_at"].isoformat() if row["revoked_at"] else None,
            "last_used_at": row["last_used_at"].isoformat() if row["last_used_at"] else None,
            "revoked": row["revoked_at"] is not None,
        }
        for row in rows
    ]


def revoke_credential(tenant_id: str, credential_id: str) -> Optional[Dict[str, Any]]:
    """Revoke ONE credential scoped to ``tenant_id``.

    Idempotent: revoking an already-revoked credential returns its (unchanged)
    view. Returns ``None`` when no such credential exists **for that tenant** —
    a foreign credential id is indistinguishable from a nonexistent one.
    """
    from sqlalchemy import text

    tenant = validate_tenant_id(tenant_id)
    if tenant is None:
        raise WorkerCredentialError("tenant_id must match " + TENANT_ID_PATTERN)
    if not isinstance(credential_id, str) or not credential_id.strip():
        return None

    _ensure_schema()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                row = session.execute(
                    text(
                        "SELECT credential_id, tenant_id, label, created_at, revoked_at "
                        "FROM platrixa_worker_credentials "
                        "WHERE credential_id = :c AND tenant_id = :t FOR UPDATE"
                    ),
                    {"c": credential_id.strip(), "t": tenant},
                ).mappings().first()
                if row is None:
                    return None
                if row["revoked_at"] is None:
                    session.execute(
                        text(
                            "UPDATE platrixa_worker_credentials "
                            "SET revoked_at = now() WHERE credential_id = :c AND tenant_id = :t"
                        ),
                        {"c": row["credential_id"], "t": tenant},
                    )
                    revoked_at = datetime.now(timezone.utc)
                else:
                    revoked_at = row["revoked_at"]
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential revoke failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return {
        "credential_id": row["credential_id"],
        "tenant_id": row["tenant_id"],
        "label": row["label"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "revoked_at": revoked_at.isoformat() if revoked_at else None,
        "revoked": True,
    }


# ---------------------------------------------------------------------------
# Runtime authentication (data plane)
# ---------------------------------------------------------------------------


def authenticate(raw: Any) -> Optional[WorkerCredential]:
    """The authenticated worker, or ``None`` for every kind of denial.

    Constant-time comparison over SHA-256 digests; the tenant comes from the
    matched row. Only NON-REVOKED credentials are considered, so revocation
    takes effect at commit.
    """
    from sqlalchemy import text

    parsed = parse_credential(raw)
    if parsed is None:
        return None
    tenant_id, secret = parsed
    digest = hash_secret(secret)

    _ensure_schema()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            rows = session.execute(
                text(
                    "SELECT credential_id, tenant_id, label, secret_hash, revoked_at "
                    "FROM platrixa_worker_credentials WHERE tenant_id = :t"
                ),
                {"t": tenant_id},
            ).mappings().all()
            matched = None
            # Compare against EVERY row for the tenant (no early exit) so the
            # work done does not reveal which credential matched.
            for row in rows:
                candidate = str(row["secret_hash"] or "")
                if hmac.compare_digest(candidate, digest) and row["revoked_at"] is None:
                    matched = row
            if matched is None:
                return None
            # Best-effort activity stamp; never part of the decision.
            session.execute(
                text(
                    "UPDATE platrixa_worker_credentials SET last_used_at = now() "
                    "WHERE credential_id = :c"
                ),
                {"c": matched["credential_id"]},
            )
            session.commit()
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential authentication failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return WorkerCredential(
        credential_id=matched["credential_id"],
        tenant_id=matched["tenant_id"],
        label=matched["label"],
    )
