"""Platrixa — cluster-wide serialization of additive schema bootstrap.

WHY THIS EXISTS
===============
Every metering module applies its own idempotent DDL lazily, once per process,
on first use (``CREATE TABLE IF NOT EXISTS``, ``ALTER TABLE … ADD COLUMN IF NOT
EXISTS``, ``CREATE UNIQUE INDEX IF NOT EXISTS``). "Idempotent" is not the same as
"concurrency-safe": PostgreSQL takes real table locks for those statements even
when they are no-ops, and several processes doing it at the same time while
others are already writing can deadlock. Observed in review: eight independent
OS processes starting against one database produced

    psycopg2.errors.DeadlockDetected: deadlock detected

on the admission path, surfacing as ``503 ASYNC_UNAVAILABLE``. A transient
deadlock is fail-closed and never corrupts data, but a cold start must not
produce it at all.

The fix is deliberately small: bootstrap runs inside ONE transaction-scoped
advisory lock. PostgreSQL serializes it cluster-wide, so only one process
creates/alters the schema at a time; the lock is released when that transaction
ends, whatever the outcome. Request-path DML never takes this lock, so it can
never wait behind a bootstrap and form a cycle.

This does not replace real migrations — it makes the lazy bootstrap safe when a
deployment starts several workers at once.
"""

from __future__ import annotations

#: Arbitrary but fixed key ("PLAT" in ASCII). One key for ALL modules' bootstrap,
#: so two different modules cannot deadlock against each other either.
SCHEMA_BOOTSTRAP_LOCK_KEY = 0x504C4154


def lock_schema_bootstrap(conn) -> None:
    """Serialize schema bootstrap on the current transaction.

    Must be the FIRST statement of the DDL transaction. ``conn`` may be a
    SQLAlchemy ``Connection`` or ``Session``; both expose ``execute``.
    """
    from sqlalchemy import text

    conn.execute(
        text("SELECT pg_advisory_xact_lock(:k)"), {"k": SCHEMA_BOOTSTRAP_LOCK_KEY}
    )
