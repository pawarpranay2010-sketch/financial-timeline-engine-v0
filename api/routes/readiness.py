"""Platrixa — owner-only readiness and operational status.

This endpoint answers five different questions separately:

  1. Is the API process answering?
  2. Is the metering/job database reachable?
  3. Is a worker online with a fresh heartbeat?
  4. Is the model/provider reported ready?
  5. Has a real inference completed recently (functional evidence)?

A fresh worker heartbeat is NEVER treated as proof that the model is ready or
that inference works. The response is owner-only and contains no secret,
credential value, transaction text, or model input.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.routes.developer_keys import _authorize
from backend.auth import async_jobs, worker_credentials

router = APIRouter(tags=["owner"])

API_VERSION = "v1"
LEGACY_WORKER_KEYS_ENV = "PLATRIXA_WORKER_LEGACY_TENANT_KEYS_ENABLED"


def _flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name, "") or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return False


@router.get("/v1/owner/readiness")
def owner_readiness(request: Request) -> JSONResponse:
    """Detailed component readiness for the owner/operator plane."""
    _authorize(request)

    checked_at = datetime.now(timezone.utc).isoformat()
    db_available = False
    db_detail = "not checked"
    metrics: Dict[str, Any] = {"queue": {}, "tenants": []}
    status_snapshot: Dict[str, Any] = {
        "available": False,
        "worker_available": False,
        "model_available": False,
        "inference_functional": False,
        "inference_evidence": "unknown",
        "workers": [],
    }
    presence: Dict[str, Any] = {"available": False}
    credential_status: Dict[str, Any] = {
        "available": False,
        "active_credentials": 0,
        "revoked_credentials": 0,
        "active_scope_bindings": 0,
        "last_used_at": None,
    }

    if async_jobs.async_configured():
        try:
            metrics = async_jobs.operational_metrics()
            status_snapshot = async_jobs.worker_status_snapshot()
            presence = async_jobs.worker_presence()
            db_available = True
            db_detail = "job store reachable"
        except Exception as exc:
            db_detail = f"job store unavailable ({type(exc).__name__})"
    else:
        db_detail = "metering/job store is not configured"

    if db_available:
        try:
            credential_status = worker_credentials.credential_status_summary()
        except Exception as exc:
            credential_status = {
                "available": False,
                "active_credentials": 0,
                "revoked_credentials": 0,
                "active_scope_bindings": 0,
                "last_used_at": None,
                "reason": f"worker credential store unavailable ({type(exc).__name__})",
            }

    runtime_worker_available = bool(status_snapshot.get("worker_available"))
    heartbeat_worker_available = bool(presence.get("available"))
    worker_available = runtime_worker_available or heartbeat_worker_available
    model_available = bool(status_snapshot.get("model_available"))
    inference_verified = bool(status_snapshot.get("inference_functional"))

    def component(ok: bool, detail: str) -> Dict[str, Any]:
        return {"available": bool(ok), "status": "available" if ok else "unavailable", "detail": detail}

    inference_component = {
        "available": inference_verified,
        "status": "available" if inference_verified else "unknown",
        "detail": (
            "a fresh worker reported a successful inference"
            if inference_verified
            else "no fresh successful inference evidence; a heartbeat is not enough"
        ),
    }
    model_component = {
        "available": model_available,
        "status": "available" if model_available else (
            "unknown" if not runtime_worker_available else "unavailable"
        ),
        "detail": (
            "a fresh worker reports the model endpoint ready"
            if model_available
            else (
                "no fresh worker status reports model readiness"
                if not runtime_worker_available
                else "fresh worker reports the model endpoint not ready"
            )
        ),
    }

    components = {
        "api": component(True, "API route answered this request"),
        "database": component(db_available, db_detail),
        "worker": component(
            worker_available,
            "fresh worker heartbeat/runtime status exists"
            if worker_available
            else "no fresh worker heartbeat",
        ),
        "model_provider": model_component,
        "inference_execution": inference_component,
    }
    ready = all(c["available"] for c in components.values())

    return JSONResponse(
        status_code=200,
        content={
            "api_version": API_VERSION,
            "status": "ready" if ready else "not_ready",
            "ready": ready,
            "checked_at": checked_at,
            "components": components,
            "workers": status_snapshot.get("workers", []),
            "worker_presence": {
                "available": presence.get("available"),
                "online_workers": presence.get("online_workers"),
                "processing_workers": presence.get("processing_workers"),
                "expired_workers": presence.get("expired_workers"),
                "heartbeat_fresh_seconds": presence.get("heartbeat_fresh_seconds"),
            },
            "queue": metrics.get("queue", {}),
            "tenants": metrics.get("tenants", []),
            "credentials": credential_status,
            "legacy_worker_tenant_keys_enabled": _flag(LEGACY_WORKER_KEYS_ENV, True),
        },
    )
