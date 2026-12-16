"""Platrixa — owner-issued scoped WORKER credentials.

WHY THIS EXISTS
===============
Developers authenticate with their own customer API keys. Workers must not
use those keys. This module gives inference workers a separate credential
class owned by the Platrixa operator:

  * a credential is issued for one or more explicitly authorized tenant scopes;
  * only ``sha256(secret)`` is stored; the raw value is returned exactly once;
  * revocation is immediate (revoked rows never authenticate);
  * rotation issues a new credential and revokes the old one atomically;
  * tenant scopes are read from the database after the secret matches. They are
    never accepted from a request header, body, or path;
  * an unknown, revoked, malformed, or scopeless credential fails closed.

CREDENTIAL FORMAT
=================
::

    <lookup_id>:<secret>

    lookup_id = "wk_" + 32 lowercase hex characters
    secret    = 43 printable ASCII characters from secrets.token_urlsafe(32)

There is exactly one ``:``. No whitespace is accepted or stripped. The
lookup id is a non-secret identifier used to find the row; the secret is
compared against its stored SHA-256 digest in constant time.

The legacy Android worker uses a customer tenant API key on worker routes.
That compatibility path lives in the API guard and is controlled separately
(``PLATRIXA_WORKER_LEGACY_TENANT_KEYS_ENABLED``). This module never accepts
customer keys and never issues them.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger("platrixa.api")

TABLE = "platrixa_worker_credentials"
SCOPES_TABLE = "platrixa_worker_credential_scopes"
METERING_ENV_VAR = "PLATRIXA_METERING_DATABASE_URL"

TENANT_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_TENANT_ID_RE = re.compile(r"^" + TENANT_ID_PATTERN + r"$")

LOOKUP_ID_PATTERN = r"wk_[0-9a-f]{32}"
_LOOKUP_ID_RE = re.compile(r"^" + LOOKUP_ID_PATTERN + r"$")

# Printable ASCII excluding SPACE: no whitespace, no colon.
SECRET_MIN_LENGTH = 16
SECRET_MAX_LENGTH = 256
_SECRET_RE = re.compile(
    r"^[\x21-\x39\x3B-\x7E]{" + str(SECRET_MIN_LENGTH) + r"," + str(SECRET_MAX_LENGTH) + r"}$"
)

MAX_LABEL_LEN = 120
MAX_SCOPES_PER_CREDENTIAL = 100

_DDL = """
CREATE TABLE IF NOT EXISTS platrixa_worker_credentials (
    credential_id VARCHAR(36)  PRIMARY KEY,
    lookup_id     VARCHAR(64)  NOT NULL,
    label         VARCHAR(120) NOT NULL DEFAULT '',
    secret_hash   VARCHAR(64)  NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    revoked_at    TIMESTAMPTZ  NULL,
    last_used_at  TIMESTAMPTZ  NULL,
    rotated_from  VARCHAR(36)  NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_platrixa_worker_credentials_lookup
    ON platrixa_worker_credentials (lookup_id);

CREATE UNIQUE INDEX IF NOT EXISTS ux_platrixa_worker_credentials_hash
    ON platrixa_worker_credentials (secret_hash);

CREATE TABLE IF NOT EXISTS platrixa_worker_credential_scopes (
    credential_id VARCHAR(36) NOT NULL
        REFERENCES platrixa_worker_credentials (credential_id) ON DELETE CASCADE,
    tenant_id     VARCHAR(64) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (credential_id, tenant_id)
);

CREATE INDEX IF NOT EXISTS idx_platrixa_worker_credential_scopes_tenant
    ON platrixa_worker_credential_scopes (tenant_id, credential_id);
"""


class WorkerCredentialStoreUnavailableError(Exception):
    """The credential store cannot be read or written (fail closed -> 503)."""


class WorkerCredentialError(Exception):
    """Invalid issue/rotate input (-> 400)."""


@dataclass(frozen=True)
class WorkerCredential:
    """Authenticated worker identity. Contains no secret material."""

    credential_id: str
    lookup_id: str
    label: str
    tenant_scopes: Tuple[str, ...]

    @property
    def tenant_id(self) -> Optional[str]:
        """Single tenant scope when unambiguous; otherwise None."""
        return self.tenant_scopes[0] if len(self.tenant_scopes) == 1 else None


_schema_ensured: set = set()
_schema_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Parsing, hashing, validation
# ---------------------------------------------------------------------------


def parse_credential(raw: Any) -> Optional[Tuple[str, str]]:
    """Return ``(lookup_id, secret)`` for a well-formed value, else ``None``.

    Strict: exactly one colon, no surrounding whitespace, bounded printable
    secret, and no normalization. A customer key (normally without a colon)
    does not parse here, so it can never be mistaken for a worker credential.
    """
    if not isinstance(raw, str) or not raw:
        return None
    if raw != raw.strip():
        return None
    lookup_id, sep, secret = raw.partition(":")
    if not sep or ":" in secret:
        return None
    if _LOOKUP_ID_RE.match(lookup_id) is None:
        return None
    if _SECRET_RE.match(secret) is None:
        return None
    return lookup_id, secret


def looks_like_worker_credential(raw: Any) -> bool:
    """True when the value has the dedicated worker credential shape.

    The API uses this to reject a malformed or unknown worker-shaped
    credential instead of passing it to the legacy customer-key fallback.
    """
    if not isinstance(raw, str):
        return False
    lookup_id, sep, _secret = raw.partition(":")
    return bool(sep) and _LOOKUP_ID_RE.match(lookup_id) is not None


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


def validate_tenant_scopes(raw: Any) -> Tuple[str, ...]:
    """Validate and normalize an explicit scope list.

    Rejects a bare string (ambiguous), empty lists, duplicates silently
    collapsing are rejected explicitly, and more than 100 scopes. Order is
    sorted for deterministic responses and SQL.
    """
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        raise WorkerCredentialError("tenant_scopes must be a list of tenant ids")
    values: List[str] = []
    seen: set = set()
    for item in raw:
        tenant = validate_tenant_id(item)
        if tenant is None:
            raise WorkerCredentialError("each tenant scope must match " + TENANT_ID_PATTERN)
        if tenant in seen:
            raise WorkerCredentialError("tenant_scopes must not contain duplicates")
        seen.add(tenant)
        values.append(tenant)
    if not values:
        raise WorkerCredentialError("at least one tenant scope is required")
    if len(values) > MAX_SCOPES_PER_CREDENTIAL:
        raise WorkerCredentialError(
            f"at most {MAX_SCOPES_PER_CREDENTIAL} tenant scopes are allowed per credential"
        )
    return tuple(sorted(values))


# ---------------------------------------------------------------------------
# Store wiring (same metering store as admission; no second database)
# ---------------------------------------------------------------------------


def _metering_url() -> str:
    url = (os.getenv(METERING_ENV_VAR, "") or "").strip()
    if not url:
        raise WorkerCredentialStoreUnavailableError("metering store is not configured")
    return url


def _session_factory():
    try:
        from backend.auth.gate import _session_factory as canonical_factory

        return canonical_factory()
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc


def _ensure_schema() -> None:
    """Apply the idempotent DDL once per store URL."""
    url = _metering_url()
    if url in _schema_ensured:
        return
    with _schema_lock:
        if url in _schema_ensured:
            return
        from sqlalchemy import create_engine, text

        ddl_url = (
            url.replace("postgresql://", "postgresql+psycopg2://", 1)
            if url.startswith("postgresql://")
            else url
        )
        engine = None
        try:
            engine = create_engine(ddl_url, future=True)
            with engine.begin() as conn:
                # Stable advisory lock key: "PLXW" (0x504C5857). Only one
                # process runs this short bootstrap at a time.
                conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 0x504C5857})
                conn.execute(text(_DDL))
        except Exception as exc:
            logger.warning("worker credential schema ensure failed: %s", type(exc).__name__)
            raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc
        finally:
            if engine is not None:
                try:
                    engine.dispose()
                except Exception:
                    pass
        _schema_ensured.add(url)


def reset_schema_cache() -> None:
    """Test hook: forget which store URLs have had their DDL applied."""
    with _schema_lock:
        _schema_ensured.clear()


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _scopes_for(session: Any, credential_ids: Sequence[str]) -> Dict[str, List[str]]:
    from sqlalchemy import text

    if not credential_ids:
        return {}
    rows = session.execute(
        text(
            "SELECT credential_id, tenant_id FROM platrixa_worker_credential_scopes "
            "WHERE credential_id = ANY(:ids) ORDER BY tenant_id"
        ),
        {"ids": list(credential_ids)},
    ).mappings().all()
    out: Dict[str, List[str]] = {}
    for row in rows:
        out.setdefault(str(row["credential_id"]), []).append(str(row["tenant_id"]))
    return out


def _mask(row: Dict[str, Any], scopes: Sequence[str]) -> Dict[str, Any]:
    return {
        "credential_id": str(row["credential_id"]),
        "lookup_id": str(row.get("lookup_id") or ""),
        "label": str(row.get("label") or ""),
        "tenant_scopes": list(scopes),
        "status": "revoked" if row.get("revoked_at") is not None else "active",
        "created_at": _iso(row.get("created_at")),
        "revoked_at": _iso(row.get("revoked_at")),
        "last_used_at": _iso(row.get("last_used_at")),
        "rotated_from": row.get("rotated_from"),
        "revoked": row.get("revoked_at") is not None,
    }


def _generate(lookup_id: Optional[str] = None) -> Tuple[str, str, str, str]:
    credential_id = str(uuid.uuid4())
    lookup = lookup_id or f"wk_{uuid.uuid4().hex}"
    secret = secrets.token_urlsafe(32)
    raw = f"{lookup}:{secret}"
    if parse_credential(raw) is None:
        raise WorkerCredentialError("generated credential failed its own parser")
    return credential_id, lookup, secret, raw


def _insert_credential(
    session: Any,
    *,
    credential_id: str,
    lookup_id: str,
    label: str,
    secret: str,
    scopes: Sequence[str],
    rotated_from: Optional[str] = None,
) -> Any:
    from sqlalchemy import text

    row = session.execute(
        text(
            "INSERT INTO platrixa_worker_credentials "
            "(credential_id, lookup_id, label, secret_hash, rotated_from, created_at) "
            "VALUES (:c, :l, :lab, :h, :rf, now()) RETURNING created_at"
        ),
        {
            "c": credential_id,
            "l": lookup_id,
            "lab": label,
            "h": hash_secret(secret),
            "rf": rotated_from,
        },
    ).mappings().first()
    for tenant in scopes:
        session.execute(
            text(
                "INSERT INTO platrixa_worker_credential_scopes "
                "(credential_id, tenant_id, created_at) VALUES (:c, :t, now())"
            ),
            {"c": credential_id, "t": tenant},
        )
    return row


# ---------------------------------------------------------------------------
# Lifecycle operations (owner plane)
# ---------------------------------------------------------------------------


def issue_credential(
    tenant_scopes: Sequence[str],
    label: Optional[str] = None,
    *,
    credential_id: Optional[str] = None,
    rotated_from: Optional[str] = None,
) -> Dict[str, Any]:
    """Issue one credential for explicit tenant scopes.

    The raw credential is returned ONCE and never stored or logged. Callers
    must deliver it to the worker over a protected channel.
    """
    scopes = validate_tenant_scopes(tenant_scopes)
    clean_label = validate_label(label)
    if clean_label is None:
        raise WorkerCredentialError("label must be at most 120 characters")
    _ensure_schema()

    cred_id, lookup, secret, raw = _generate()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                row = _insert_credential(
                    session,
                    credential_id=cred_id,
                    lookup_id=lookup,
                    label=clean_label,
                    secret=secret,
                    scopes=scopes,
                    rotated_from=rotated_from,
                )
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential issue failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return {
        "credential_id": cred_id,
        "lookup_id": lookup,
        "label": clean_label,
        "tenant_scopes": list(scopes),
        "credential": raw,
        "created_at": _iso(row["created_at"] if row else None),
        "rotated_from": rotated_from,
        "note": "Store the credential now. The secret is shown only once.",
    }


def list_credentials(
    tenant_id: Optional[str] = None,
    *,
    include_revoked: bool = True,
) -> List[Dict[str, Any]]:
    """Masked metadata only. Never returns a secret or its hash."""
    from sqlalchemy import text

    scope_filter = None
    if tenant_id is not None:
        scope_filter = validate_tenant_id(tenant_id)
        if scope_filter is None:
            raise WorkerCredentialError("tenant_id must match " + TENANT_ID_PATTERN)

    _ensure_schema()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            clauses = ["1=1"]
            params: Dict[str, Any] = {}
            if not include_revoked:
                clauses.append("c.revoked_at IS NULL")
            if scope_filter is not None:
                clauses.append(
                    "EXISTS (SELECT 1 FROM platrixa_worker_credential_scopes s "
                    "WHERE s.credential_id = c.credential_id AND s.tenant_id = :t)"
                )
                params["t"] = scope_filter
            rows = session.execute(
                text(
                    "SELECT c.credential_id, c.lookup_id, c.label, c.created_at, "
                    "c.revoked_at, c.last_used_at, c.rotated_from "
                    "FROM platrixa_worker_credentials c "
                    "WHERE " + " AND ".join(clauses) + " "
                    "ORDER BY c.created_at DESC, c.credential_id DESC"
                ),
                params,
            ).mappings().all()
            scopes = _scopes_for(session, [str(r["credential_id"]) for r in rows])
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential list failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return [_mask(dict(r), scopes.get(str(r["credential_id"]), [])) for r in rows]


def revoke_credential(credential_id: str) -> Optional[Dict[str, Any]]:
    """Revoke one credential. Idempotent; unknown id returns None."""
    from sqlalchemy import text

    if not isinstance(credential_id, str) or not credential_id.strip():
        return None
    clean_id = credential_id.strip()
    _ensure_schema()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                row = session.execute(
                    text(
                        "SELECT credential_id, lookup_id, label, created_at, revoked_at, "
                        "last_used_at, rotated_from FROM platrixa_worker_credentials "
                        "WHERE credential_id = :c FOR UPDATE"
                    ),
                    {"c": clean_id},
                ).mappings().first()
                if row is None:
                    return None
                session.execute(
                    text(
                        "UPDATE platrixa_worker_credentials "
                        "SET revoked_at = COALESCE(revoked_at, now()) WHERE credential_id = :c"
                    ),
                    {"c": clean_id},
                )
                scopes = _scopes_for(session, [clean_id])
                revoked_at = row["revoked_at"]
                if revoked_at is None:
                    revoked_at = session.execute(
                        text("SELECT revoked_at FROM platrixa_worker_credentials WHERE credential_id = :c"),
                        {"c": clean_id},
                    ).scalar_one()
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential revoke failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    view = dict(row)
    view["revoked_at"] = revoked_at
    return _mask(view, scopes.get(clean_id, []))


def rotate_credential(credential_id: str, label: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Issue a replacement with the same scopes and revoke the old credential.

    The old credential stops authenticating as soon as the transaction commits.
    Returns the new masked record plus the raw ``credential`` (shown once).
    """
    from sqlalchemy import text

    if not isinstance(credential_id, str) or not credential_id.strip():
        return None
    clean_id = credential_id.strip()
    clean_label = validate_label(label)
    if clean_label is None:
        raise WorkerCredentialError("label must be at most 120 characters")
    _ensure_schema()
    cred_id, lookup, secret, raw = _generate()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            with session.begin():
                old = session.execute(
                    text(
                        "SELECT credential_id, label, created_at, revoked_at "
                        "FROM platrixa_worker_credentials WHERE credential_id = :c FOR UPDATE"
                    ),
                    {"c": clean_id},
                ).mappings().first()
                if old is None:
                    return None
                scope_rows = session.execute(
                    text(
                        "SELECT tenant_id FROM platrixa_worker_credential_scopes "
                        "WHERE credential_id = :c ORDER BY tenant_id"
                    ),
                    {"c": clean_id},
                ).scalars().all()
                scopes = tuple(str(s) for s in scope_rows)
                if not scopes:
                    raise WorkerCredentialError("cannot rotate a credential with no scopes")
                new_label = clean_label or str(old["label"] or "")
                row = _insert_credential(
                    session,
                    credential_id=cred_id,
                    lookup_id=lookup,
                    label=new_label,
                    secret=secret,
                    scopes=scopes,
                    rotated_from=clean_id,
                )
                session.execute(
                    text(
                        "UPDATE platrixa_worker_credentials "
                        "SET revoked_at = COALESCE(revoked_at, now()) WHERE credential_id = :c"
                    ),
                    {"c": clean_id},
                )
    except WorkerCredentialStoreUnavailableError:
        raise
    except WorkerCredentialError:
        raise
    except Exception as exc:
        logger.warning("worker credential rotate failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return {
        "credential_id": cred_id,
        "lookup_id": lookup,
        "label": new_label,
        "tenant_scopes": list(scopes),
        "credential": raw,
        "created_at": _iso(row["created_at"] if row else None),
        "rotated_from": clean_id,
        "revoked_credential_id": clean_id,
        "note": "Store the credential now. The secret is shown only once.",
    }


# ---------------------------------------------------------------------------
# Runtime authentication (data plane)
# ---------------------------------------------------------------------------


def authenticate(raw: Any) -> Optional[WorkerCredential]:
    """Resolve a worker credential to its explicit tenant scopes.

    Returns None for every denial: malformed, unknown lookup id, wrong secret,
    revoked, or no scopes. Only store failures raise, so the API can answer
    503 and let the worker retry instead of treating an outage as a bad key.
    """
    from sqlalchemy import text

    parsed = parse_credential(raw)
    if parsed is None:
        return None
    lookup_id, secret = parsed
    digest = hash_secret(secret)

    _ensure_schema()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            row = session.execute(
                text(
                    "SELECT credential_id, lookup_id, label, secret_hash, revoked_at "
                    "FROM platrixa_worker_credentials WHERE lookup_id = :l"
                ),
                {"l": lookup_id},
            ).mappings().first()
            if row is None:
                return None
            stored_hash = str(row["secret_hash"] or "")
            if not hmac.compare_digest(stored_hash, digest):
                return None
            if row["revoked_at"] is not None:
                return None
            scope_rows = session.execute(
                text(
                    "SELECT tenant_id FROM platrixa_worker_credential_scopes "
                    "WHERE credential_id = :c ORDER BY tenant_id"
                ),
                {"c": row["credential_id"]},
            ).scalars().all()
            scopes = tuple(str(s) for s in scope_rows)
            if not scopes:
                return None
            # Best-effort activity stamp; never part of the authorization verdict.
            try:
                session.execute(
                    text(
                        "UPDATE platrixa_worker_credentials SET last_used_at = now() "
                        "WHERE credential_id = :c"
                    ),
                    {"c": row["credential_id"]},
                )
                session.commit()
            except Exception:
                session.rollback()
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential authentication failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return WorkerCredential(
        credential_id=str(row["credential_id"]),
        lookup_id=str(row["lookup_id"] or lookup_id),
        label=str(row["label"] or ""),
        tenant_scopes=scopes,
    )


def credential_status_summary(tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """Counts for operational status. Never includes secrets or hashes."""
    from sqlalchemy import text

    scope_filter = None
    if tenant_id is not None:
        scope_filter = validate_tenant_id(tenant_id)
        if scope_filter is None:
            raise WorkerCredentialError("tenant_id must match " + TENANT_ID_PATTERN)
    _ensure_schema()
    try:
        SessionLocal = _session_factory()
        with SessionLocal() as session:
            clauses = ["1=1"]
            params: Dict[str, Any] = {}
            if scope_filter is not None:
                clauses.append(
                    "EXISTS (SELECT 1 FROM platrixa_worker_credential_scopes s "
                    "WHERE s.credential_id = c.credential_id AND s.tenant_id = :t)"
                )
                params["t"] = scope_filter
            where = " AND ".join(clauses)
            rows = session.execute(
                text(
                    "SELECT "
                    "count(*) FILTER (WHERE c.revoked_at IS NULL) AS active, "
                    "count(*) FILTER (WHERE c.revoked_at IS NOT NULL) AS revoked, "
                    "max(c.last_used_at) AS last_used_at "
                    "FROM platrixa_worker_credentials c WHERE " + where
                ),
                params,
            ).mappings().first() or {}
            scope_count = session.execute(
                text(
                    "SELECT count(*) FROM platrixa_worker_credential_scopes s "
                    "JOIN platrixa_worker_credentials c ON c.credential_id = s.credential_id "
                    "WHERE c.revoked_at IS NULL AND " + where.replace("c.", "c.") 
                ),
                params,
            ).scalar_one()
    except WorkerCredentialStoreUnavailableError:
        raise
    except Exception as exc:
        logger.warning("worker credential status failed: %s", type(exc).__name__)
        raise WorkerCredentialStoreUnavailableError("worker credential store unavailable") from exc

    return {
        "available": True,
        "active_credentials": int(rows.get("active") or 0),
        "revoked_credentials": int(rows.get("revoked") or 0),
        "active_scope_bindings": int(scope_count or 0),
        "last_used_at": _iso(rows.get("last_used_at")),
    }
