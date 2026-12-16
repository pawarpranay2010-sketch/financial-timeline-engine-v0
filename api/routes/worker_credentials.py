"""Platrixa — owner-only worker credential lifecycle routes.

Mounted under ``/v1/owner/worker-credentials`` and authorized by the same
management credential as key management and owner operations. A developer
API key can never reach these routes.

Raw worker credentials are returned ONCE at issue/rotate time. List and
revoke responses contain masked metadata only. No secret or hash is logged,
and none is stored in plaintext.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.routes.developer_keys import _authorize, _error_response
from backend.auth import worker_credentials

router = APIRouter(tags=["owner"])

API_VERSION = "v1"


def _store_unavailable(request: Request) -> JSONResponse:
    return _error_response(
        503,
        "WORKER_CREDENTIAL_STORE_UNAVAILABLE",
        "worker credential store unavailable; operation not performed",
        request_id=request.headers.get("x-request-id"),
    )


@router.post("/v1/owner/worker-credentials", status_code=201)
async def issue_worker_credential(request: Request) -> JSONResponse:
    """Issue a dedicated worker credential for explicit tenant scopes."""
    _authorize(request)
    try:
        body = await request.json()
    except Exception:
        return _error_response(400, "REQUEST_MALFORMED", "request body could not be parsed as JSON")
    if not isinstance(body, dict):
        return _error_response(400, "REQUEST_MALFORMED", "request body must be a JSON object")
    try:
        issued = worker_credentials.issue_credential(
            body.get("tenant_scopes"),
            label=body.get("label"),
        )
    except worker_credentials.WorkerCredentialError as exc:
        return _error_response(400, "REQUEST_MALFORMED", str(exc))
    except worker_credentials.WorkerCredentialStoreUnavailableError:
        return _store_unavailable(request)
    return JSONResponse(
        status_code=201,
        content={
            "api_version": API_VERSION,
            "worker_credential": issued,
        },
    )


@router.get("/v1/owner/worker-credentials")
def list_worker_credentials(
    request: Request,
    tenant_id: Optional[str] = None,
    include_revoked: bool = True,
) -> JSONResponse:
    """List worker credentials (masked). Owner plane only."""
    _authorize(request)
    try:
        rows = worker_credentials.list_credentials(
            tenant_id=tenant_id,
            include_revoked=include_revoked,
        )
    except worker_credentials.WorkerCredentialError as exc:
        return _error_response(400, "REQUEST_MALFORMED", str(exc))
    except worker_credentials.WorkerCredentialStoreUnavailableError:
        return _store_unavailable(request)
    return JSONResponse(
        status_code=200,
        content={
            "api_version": API_VERSION,
            "count": len(rows),
            "worker_credentials": rows,
        },
    )


@router.post("/v1/owner/worker-credentials/{credential_id}/revoke")
def revoke_worker_credential(credential_id: str, request: Request) -> JSONResponse:
    """Revoke one credential immediately. Idempotent."""
    _authorize(request)
    try:
        row = worker_credentials.revoke_credential(credential_id)
    except worker_credentials.WorkerCredentialError as exc:
        return _error_response(400, "REQUEST_MALFORMED", str(exc))
    except worker_credentials.WorkerCredentialStoreUnavailableError:
        return _store_unavailable(request)
    if row is None:
        return _error_response(404, "WORKER_CREDENTIAL_NOT_FOUND", "no such worker credential")
    return JSONResponse(
        status_code=200,
        content={"api_version": API_VERSION, "worker_credential": row},
    )


@router.post("/v1/owner/worker-credentials/{credential_id}/rotate")
async def rotate_worker_credential(credential_id: str, request: Request) -> JSONResponse:
    """Issue a replacement with the same scopes and revoke the old credential."""
    _authorize(request)
    label = None
    try:
        raw = await request.body()
        if raw:
            body = await request.json()
            if isinstance(body, dict):
                label = body.get("label")
    except Exception:
        return _error_response(400, "REQUEST_MALFORMED", "request body could not be parsed as JSON")
    try:
        issued = worker_credentials.rotate_credential(credential_id, label=label)
    except worker_credentials.WorkerCredentialError as exc:
        return _error_response(400, "REQUEST_MALFORMED", str(exc))
    except worker_credentials.WorkerCredentialStoreUnavailableError:
        return _store_unavailable(request)
    if issued is None:
        return _error_response(404, "WORKER_CREDENTIAL_NOT_FOUND", "no such worker credential")
    return JSONResponse(
        status_code=200,
        content={"api_version": API_VERSION, "worker_credential": issued},
    )
