#!/usr/bin/env python3
"""Platrixa — outbound inference worker (Stage 2, device side).

WHAT THIS IS
============
The device half of the durable outbound inference plane introduced in Stage 1
(commit 021a77d, ``api/routes/inference_api.py``). It is deliberately a
STANDALONE script: stdlib plus ``requests``, no repo imports, so it can run on a
device (Termux/Android) without pulling the hosted API's dependency graph.

    client → POST /v1/inference-jobs         (Railway: durable job + ONE
                                              reservation, no inference)
      ↓
    THIS WORKER → POST /v1/worker/jobs/claim        (outbound HTTPS only)
      ↓  {job_id, raw_input, lease{owner, generation, renew_every_seconds,
                                   renew_url, result_url}}
    THIS WORKER → POST {renew_url}                  (heartbeat while running)
    THIS WORKER → POST 127.0.0.1:8081/interpret     (its OWN loopback bridge)
      ↓  the COMPLETE bridge response body, unmodified
    THIS WORKER → POST {result_url}                 (lease-fenced)
      ↓
    Railway deterministic kernel → authoritative stored result

THE AUTHORITY RULE (never violated here)
========================================
This process moves bytes. It does not decide financial correctness, does not
parse the model's JSON, does not repair or extract fields, and never declares a
status. It forwards the bridge's response body VERBATIM to the server, where the
SAME shared parser and the SAME deterministic kernel that serve the synchronous
path decide the authoritative outcome. A model-suggested ``VERIFIED`` is clamped
server-side; a truncated or malformed candidate fails closed server-side.

NO INBOUND SURFACE
==================
There is no listener, no bind, no port, no tunnel, no reverse proxy anywhere in
this file. The worker only ever *makes* outbound requests: HTTPS to the API and
plain HTTP to its own loopback bridge.

LEASE DISCIPLINE (and its limits, stated honestly)
==================================================
A client cannot prove it still holds a lease — only the server can. So:

  * the heartbeat keeps the lease warm and STOPS the worker as soon as a renewal
    is refused (409 LEASE_LOST) or the confirmed lease deadline passes;
  * a worker that believes it lost the lease discards the candidate and does not
    submit it;
  * but none of that is authority. The server's lease GENERATION FENCE is the
    final arbiter: ``POST .../result`` re-checks owner+generation at commit time
    and answers 409 when the lease has moved on. A check performed locally
    before a network request cannot make the request atomic — that is exactly
    why the fence exists, and why a 409 here means "discard", never "retry as
    the same generation".

CONFIGURATION (all values overridable by flag or environment)
=============================================================
    PLATRIXA_API_BASE_URL       hosted API origin. MUST be https, or plain http
                                ONLY for a loopback host. Default: none.
    PLATRIXA_API_KEY            tenant API key (never logged, never printed)
    PLATRIXA_WORKER_ID          bounded lease-owner label (^[A-Za-z0-9._-]{1,128}$)
    PLATRIXA_LOCAL_BRIDGE_URL   default http://127.0.0.1:8081 (loopback only)
    PLATRIXA_LOCAL_BRIDGE_KEY   optional device bridge key (separate credential)
    PLATRIXA_WORKER_MODEL_URL   optional DIRECT model endpoint on this device's
                                loopback (e.g. http://127.0.0.1:11434, the phone's
                                llama-server app). When set, the worker calls the
                                model itself instead of the device-bridge process;
                                the submitted result contract is IDENTICAL. When
                                unset (the default), the bridge path is unchanged.
    PLATRIXA_WORKER_MODEL_ID    model id sent to that endpoint (default "default")
    PLATRIXA_WORKER_MODEL_KEY   optional bearer key for the model endpoint only
    PLATRIXA_WORKER_MODEL_TIMEOUT_S  seconds to wait for the model (default 120)
    PLATRIXA_WORKER_MODEL_DIALECT    "chat" (default: POST /v1/chat/completions) or
                                "completion" (POST /v1/completions, the exact SFT
                                framing the Phase-H adapter was trained on)

Run:
    python scripts/platrixa_outbound_inference_worker.py --once
    python scripts/platrixa_outbound_inference_worker.py            # poll loop

EXIT CODES (stable; automation may branch on them)
==================================================
    0    Run finished: no work, retryable failures exhausted, or results
         accepted. Prints ``worker stopped; N job(s) submitted and accepted``
         followed by the ``run report:`` line.
    1    Unexpected crash: an uncaught error that is NOT a claim ``ApiError``.
         Python prints the traceback and no run report is emitted. There is
         deliberately no catch-all handler, so a real bug is never disguised
         as an ordinary exit.
    2    Configuration error (bad flag, URL, worker id, or missing key).
         Prints ``worker configuration error: …`` on stderr and exits before
         any network I/O.
    3    FATAL claim rejection (``EXIT_FATAL_CLAIM``): a non-retryable
         ``ApiError`` from the claim endpoint, e.g. HTTP 401/403. Prints ONE
         bounded line — ``fatal claim error: HTTP <status> <code> (not
         retryable; run stopped)`` — plus the ``run report:``, and never the
         response body, request headers, API key, DSN or traceback.
    130  Interrupted (Ctrl-C / SIGINT). Prints ``interrupted; stopped
         cleanly`` after stopping the heartbeat and any in-flight work.

Everything printed goes to stdout except the error/interrupt lines above,
which go to stderr. The ``run report:`` line is the only reliable way to tell
NO_WORK from a run whose every claim was refused.
"""

from __future__ import annotations

import argparse
import datetime
import email.utils
import ipaddress
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

logger = logging.getLogger("platrixa.worker")

# ---------------------------------------------------------------------------
# Wire contract constants — mirrored from the server, never invented.
# Source of truth: api/routes/inference_api.py and
# backend/model_provider/local_bridge.py at commit 021a77d.
# ---------------------------------------------------------------------------

API_KEY_HEADER = "X-Platrixa-API-Key"
WORKER_ID_HEADER = "X-Platrixa-Worker-Id"
BRIDGE_KEY_HEADER = "X-Platrixa-Android-Bridge-Key"

CLAIM_PATH = "/v1/worker/jobs/claim"
RENEW_SUFFIX = "/lease"
RESULT_SUFFIX = "/result"
# Failure reporting: the worker tells the server that THIS generation could not
# produce a submittable candidate. The route is fenced exactly like the result
# route and reuses the server's existing failure vocabulary; see
# PLATRIXA_WORKER_RELIABILITY_REPAIR_REPORT.md §9.
FAILURE_SUFFIX = "/failure"

# Multi-transaction batch modes (server vocabulary, mirrored here).
MODE_SINGLE = "single"
MODE_INDEPENDENT = "independent"
MODE_ORDERED = "ordered"

#: A batch transaction id, exactly as the server validates it.
TRANSACTION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")

#: Bound on the approved-prior-state context a prompt may carry. The state is
#: server-generated kernel output, but the prompt is still bounded so one
#: accounting sequence cannot grow the model input without limit.
MAX_PRIOR_STATE_CHARS = 1200

STATUS_NO_WORK = "NO_WORK"
STATUS_CLAIMED = "CLAIMED"
CODE_LEASE_LOST = "LEASE_LOST"
CODE_JOB_NOT_FOUND = "JOB_NOT_FOUND"

# The server's failure-report outcome vocabulary (async_jobs statuses).
STATUS_RETRY_WAIT = "RETRY_WAIT"
STATUS_FAILED = "FAILED"
FAILURE_OUTCOMES = (STATUS_RETRY_WAIT, STATUS_FAILED)

# ---------------------------------------------------------------------------
# Worker-local lifecycle states (S3 observability).
#
# These describe THIS process, not the server's job states. Liveness (is the
# process running?) is kept separate from readiness (can it serve right now?):
# a worker waiting on the model is alive and healthy but NOT ready.
# ---------------------------------------------------------------------------
STATE_STARTING = "STARTING"
STATE_WAITING_FOR_MODEL = "WAITING_FOR_MODEL"
STATE_READY = "READY"
STATE_PROCESSING = "PROCESSING"
STATE_REPORTING = "REPORTING"
STATE_BACKING_OFF = "BACKING_OFF"
STATE_STOPPED = "STOPPED"
STATE_FAILED = "FAILED"

WORKER_STATES = (
    STATE_STARTING,
    STATE_WAITING_FOR_MODEL,
    STATE_READY,
    STATE_PROCESSING,
    STATE_REPORTING,
    STATE_BACKING_OFF,
    STATE_STOPPED,
    STATE_FAILED,
)

STATUS_FILE_ENV = "PLATRIXA_WORKER_STATUS_FILE"

# Reportable failure codes. Every one of these already exists in the server's
# ``PERMANENT_ERROR_CODES`` / ``RETRYABLE_ERROR_CODES`` vocabulary, so the
# server's own ``classify_failure`` decides retryability — the worker never
# dictates whether a failure is worth retrying.
FAILURE_CODE_MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"   # retryable: outcome unknown
FAILURE_CODE_VALIDATION_FAILED = "VALIDATION_FAILED"   # permanent: candidate unusable
FAILURE_CODE_INTERNAL_ERROR = "INTERNAL_ERROR"         # retryable: unexpected worker fault
FAILURE_CODE_UNAUTHORIZED = "UNAUTHORIZED"             # permanent: model credential refused
FAILURE_CODE_REQUEST_MALFORMED = "REQUEST_MALFORMED"   # permanent: endpoint refused the shape

# HTTP statuses the model path distinguishes (RFC 9110).
HTTP_429_RATE_LIMITED = 429
HTTP_AUTH_REJECTED = (401, 403)
HTTP_REQUEST_REFUSED = (400, 404, 422)

# Bounded default when the provider sends no usable Retry-After.
DEFAULT_RATE_LIMIT_FALLBACK_S = 5.0
RETRY_AFTER_MAX_HEADER_S = 86_400.0  # a header beyond a day is not credible

# The server's idempotent-replay marker on the RESULT route. It is the only
# signal that distinguishes "your candidate became authoritative just now"
# from "a result was already authoritative and is being shown to you again".
# Source of truth: api/routes/inference_api.py sets it to "true" on the two
# duplicate/late paths and to nothing at all on a fresh fenced commit.
REPLAY_HEADER = "Idempotent-Replayed"

# Mirrors api/routes/inference_api.py::MAX_INFERENCE_RESULT_BYTES (64 KiB): the
# server's fail-closed ceiling for a result submission.
MAX_RESULT_BYTES = 64 * 1024
# A bridge response is bounded by the same ceiling: raw model text for <=512
# generated tokens is far smaller, so this is a ceiling, not a target.
MAX_BRIDGE_RESPONSE_BYTES = MAX_RESULT_BYTES

# Loopback-only defaults, matching the existing bridge contract.
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8081"
DEFAULT_BRIDGE_PATHS: Tuple[str, ...] = ("/interpret", "/")

API_BASE_URL_ENV = "PLATRIXA_API_BASE_URL"
API_KEY_ENV = "PLATRIXA_API_KEY"
WORKER_ID_ENV = "PLATRIXA_WORKER_ID"
BRIDGE_URL_ENV = "PLATRIXA_LOCAL_BRIDGE_URL"
BRIDGE_KEY_ENV = "PLATRIXA_LOCAL_BRIDGE_KEY"

# Direct model endpoint (the phone's llama-server app on this device's own
# loopback). Optional: when unset the worker keeps using the device bridge.
MODEL_URL_ENV = "PLATRIXA_WORKER_MODEL_URL"
MODEL_ID_ENV = "PLATRIXA_WORKER_MODEL_ID"
MODEL_KEY_ENV = "PLATRIXA_WORKER_MODEL_KEY"
MODEL_TIMEOUT_ENV = "PLATRIXA_WORKER_MODEL_TIMEOUT_S"
MODEL_DIALECT_ENV = "PLATRIXA_WORKER_MODEL_DIALECT"
MODEL_PROVIDER_ENV = "PLATRIXA_WORKER_MODEL_PROVIDER"
RATE_LIMIT_MAX_RETRIES_ENV = "PLATRIXA_WORKER_RATE_LIMIT_MAX_RETRIES"
RATE_LIMIT_MAX_WAIT_ENV = "PLATRIXA_WORKER_RATE_LIMIT_MAX_WAIT_S"
STATUS_REPORTING_ENV = "PLATRIXA_WORKER_REPORT_STATUS"
STATUS_PATH = "/v1/worker/status"
IDENTITY_PATH = "/v1/worker/identity"
TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Provenance labels. ``android-llama-server`` is the REAL backend for the
# supported loopback configuration (the phone's llama.cpp server), so defaulting
# to it keeps existing device behaviour and its recorded identity unchanged.
# Anything the worker cannot establish stays explicitly unknown: no hash, no
# adapter revision, and no model-reported claim is ever invented here.
DEFAULT_MODEL_PROVIDER = "android-llama-server"
PROVENANCE_UNKNOWN = "PROVENANCE_UNKNOWN"
UNKNOWN_PROVIDER_ALIASES = ("unknown", "provenance_unknown", "unset")

DEFAULT_MODEL_ID = "default"
DEFAULT_MODEL_TIMEOUT_S = 120.0
# Readiness probes are cheap local GETs; they must not inherit a long inference
# timeout, or an unresponsive server would stall the poll loop.
DEFAULT_READINESS_TIMEOUT_S = 10.0
MODEL_DIALECT_CHAT = "chat"
MODEL_DIALECT_COMPLETION = "completion"
MODEL_DIALECTS = (MODEL_DIALECT_CHAT, MODEL_DIALECT_COMPLETION)

CHAT_COMPLETIONS_PATH = "/v1/chat/completions"
COMPLETIONS_PATH = "/v1/completions"
# Model discovery (OpenAI-compatible). The Android llama.cpp server answers
# GET /v1/models with the id(s) of the model it actually has loaded.
MODEL_LIST_PATH = "/v1/models"
# Sentinel: resolve the model id from the endpoint at startup instead of
# assuming one. "default" stays the default so existing deployments and
# servers that ignore the model field are unchanged.
MODEL_ID_AUTO = "auto"

# The server sanitizes worker ids with this exact shape and ignores anything
# else (falling back to a server-generated owner). Rejecting a bad id locally is
# fail-closed: a silently substituted owner would make every renewal proof
# mismatch.
BOUNDED_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
BOUNDED_PROVIDER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LEASE_PROOF_PATH_RE = re.compile(
    r"^/v1/worker/jobs/([A-Za-z0-9._-]{1,128})(?:/(lease|result|failure))$"
)

_LOOPBACK_HOSTNAMES = {"localhost", "127.0.0.1", "::1", "[::1]"}


# ---------------------------------------------------------------------------
# Retry-After (RFC 9110 §10.2.3)
# ---------------------------------------------------------------------------


def parse_retry_after(value: Any, *, now: Optional[float] = None) -> Optional[float]:
    """Seconds to wait from a ``Retry-After`` header value, or ``None``.

    Both legal forms are accepted:

      * ``delay-seconds`` — a non-negative integer (a float is tolerated, since
        proxies in the wild emit ``1.5``);
      * ``HTTP-date``     — IMF-fixdate and the two obsolete forms
        ``parsedate_to_datetime`` understands, interpreted against ``now``
        (wall clock, default ``time.time()``).

    Returns ``None`` for anything that cannot be a valid wait: absent, empty,
    negative, NaN/inf, a date in the past, or a header beyond the credibility
    ceiling. ``None`` means "no usable hint", never "wait zero" — the caller
    then applies its own bounded fallback.

    A date in the past is a real, usable answer (0 seconds), but it is
    indistinguishable in meaning from "retry now", so 0.0 is returned for it
    rather than a negative number.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    # delta-seconds form
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        if seconds != seconds or seconds in (float("inf"), float("-inf")):
            return None
        if seconds < 0:
            return None
        return min(seconds, RETRY_AFTER_MAX_HEADER_S)

    # HTTP-date form
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        # A date without a zone is GMT by definition for an HTTP-date.
        when = when.replace(tzinfo=datetime.timezone.utc)
    reference = time.time() if now is None else float(now)
    try:
        delta = when.timestamp() - reference
    except (OverflowError, OSError, ValueError):
        return None
    if delta < 0:
        return 0.0
    return min(delta, RETRY_AFTER_MAX_HEADER_S)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class WorkerError(Exception):
    """Base class for every failure this worker distinguishes."""


class WorkerConfigError(WorkerError):
    """The worker's own configuration is unusable (fail closed, before any I/O)."""


class UnsafeEndpointError(WorkerError):
    """A URL the worker refuses to call (remote plaintext HTTP, traversal, …)."""


class MalformedResponseError(WorkerError):
    """A server or bridge response that does not satisfy the documented shape."""


class TransportError(WorkerError):
    """A network-level failure (timeout, connection refused, DNS, TLS)."""


class SlotUnavailableError(WorkerError):
    """The device-wide inference slot stayed busy for the whole wait budget.

    Distinct from a bridge failure on purpose: nothing was generated, so the
    job must be RELEASED back to the queue (attempt budget refunded) rather
    than reported as a failed generation. A busy phone is not a bad job.
    """


class BridgeUnavailableError(WorkerError):
    """The local model bridge is unreachable or reports itself unavailable.

    Retryable by definition: the job's outcome is unknown because an
    infrastructure dependency was unavailable, never because the input is bad.
    """


class ModelRateLimitError(BridgeUnavailableError):
    """The model endpoint answered HTTP 429 and the retry budget is spent.

    A subclass of :class:`BridgeUnavailableError` on purpose: every existing
    caller (and every existing test) that treats "model unavailable" as a
    retryable transport failure keeps working, while the reporting path can
    name the rate limit specifically.
    """

    def __init__(self, message: str, *, retry_after_s: float, attempts: int):
        super().__init__(message)
        self.retry_after_s = float(retry_after_s)
        self.attempts = int(attempts)


class ModelRequestRejected(BridgeUnavailableError):
    """The model endpoint refused the request itself (auth or shape).

    Also a :class:`BridgeUnavailableError` subclass for caller compatibility,
    but NOT retryable: the same request would be refused again, so the
    reporting path maps it to a permanent failure code.
    """

    def __init__(self, message: str, *, code: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.status_code = int(status_code)


class BridgeResponseError(WorkerError):
    """The bridge answered with something this worker refuses to submit.

    Covers a non-JSON body, a JSON non-object, an oversized body, and a request
    the bridge itself rejected (422). A candidate in this class is NEVER sent to
    the API: no partial or invented interpretation is ever submitted.
    """


class LeaseLost(WorkerError):
    """The lease is no longer held: the candidate must be discarded.

    Raised on a refused renewal, a passed deadline, or a 409 from the result
    endpoint. It is never retried as the same generation.
    """


class ApiError(WorkerError):
    """A non-2xx API response this worker does not treat as lease loss."""

    def __init__(self, status_code: int, code: str, message: str, *, retryable: bool):
        super().__init__(f"HTTP {status_code} {code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable


# ---------------------------------------------------------------------------
# URL / identifier validation
# ---------------------------------------------------------------------------


def _host_is_loopback(host: Optional[str]) -> bool:
    if not host:
        return False
    host = host.strip().strip("[]").lower()
    if host in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _reject_unsafe_path(path: str, *, what: str) -> str:
    """Refuse traversal/encoding tricks in a URL path. Returns the path."""
    if "\\" in path or ".." in path or "%" in path:
        raise UnsafeEndpointError(f"{what} contains a traversal sequence: {path!r}")
    if "//" in path:
        raise UnsafeEndpointError(f"{what} contains an empty path segment: {path!r}")
    for segment in (path or "/").split("/"):
        if segment and not re.fullmatch(r"[A-Za-z0-9._~-]+", segment):
            raise UnsafeEndpointError(f"{what} segment is not a bounded identifier: {segment!r}")
    return path


def _looks_like_sse(text: str) -> bool:
    """Is this body a Server-Sent Events stream?

    The worker always asks for ``stream: false``, but a server may stream
    anyway, and real streams commonly open with comment/keep-alive lines
    (``: ping``) or ``event:`` frames before the first ``data:``. Checking only
    the FIRST character of the body would misclassify those as broken JSON and
    fail a perfectly good answer closed. Any ``data:`` line therefore makes the
    body a stream; an ordinary JSON object never contains one at line start.
    """
    for line in text.splitlines():
        if line.strip().startswith("data:"):
            return True
    return False


def normalize_api_base_url(url: str) -> str:
    """Validate and normalize the hosted API base URL.

    Rules (all fail closed):
      * an absolute http/https URL with a host, no userinfo;
      * plaintext ``http`` ONLY for a loopback host — a remote plaintext API
        would put the tenant key on the wire unprotected;
      * no query, no fragment (a base URL is an origin + path prefix);
      * no traversal in the path prefix.
    """
    raw = (url or "").strip()
    if not raw:
        raise UnsafeEndpointError(f"{API_BASE_URL_ENV} is not configured")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise UnsafeEndpointError(f"API base URL must be http(s), got scheme {parts.scheme!r}")
    if not parts.hostname:
        raise UnsafeEndpointError(f"API base URL has no host: {raw!r}")
    if parts.username or parts.password:
        raise UnsafeEndpointError("API base URL must not embed credentials (use the API key header)")
    if parts.query or parts.fragment:
        raise UnsafeEndpointError("API base URL must not carry a query or fragment")
    if parts.scheme == "http" and not _host_is_loopback(parts.hostname):
        raise UnsafeEndpointError(
            "refusing remote plaintext HTTP: the tenant API key must not cross the network "
            f"unencrypted (got {raw!r}); use https, or a loopback host for local development"
        )
    path = _reject_unsafe_path(parts.path or "", what="API base URL path")
    return f"{parts.scheme}://{parts.netloc}{path.rstrip('/')}"


def normalize_bridge_url(url: str) -> str:
    """Validate the local model bridge URL: HTTP on a loopback host ONLY.

    The bridge is a device-local process. Pointing it anywhere else would either
    publish the model endpoint or send raw financial input to a third party, so
    a non-loopback host is refused outright rather than warned about.
    """
    raw = (url or "").strip()
    if not raw:
        raise UnsafeEndpointError(f"{BRIDGE_URL_ENV} is empty (bridge disabled)")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise UnsafeEndpointError(f"bridge URL must be http(s), got scheme {parts.scheme!r}")
    if not parts.hostname:
        raise UnsafeEndpointError(f"bridge URL has no host: {raw!r}")
    if parts.username or parts.password:
        raise UnsafeEndpointError("bridge URL must not embed credentials")
    if parts.query or parts.fragment:
        raise UnsafeEndpointError("bridge URL must not carry a query or fragment")
    if not _host_is_loopback(parts.hostname):
        raise UnsafeEndpointError(
            f"refusing a non-loopback bridge host: {parts.hostname!r} (the model bridge is local-only; "
            "no inbound port, public bridge, or tunnel is ever used)"
        )
    path = _reject_unsafe_path(parts.path or "", what="bridge URL path")
    return f"{parts.scheme}://{parts.netloc}{path.rstrip('/')}"


def normalize_model_url(url: Optional[str]) -> Optional[str]:
    """Validate the DIRECT model endpoint URL: HTTP on a loopback host ONLY.

    Same rules as the bridge URL, for the same reasons: the model server runs
    on the operator's own device, so a non-loopback host would publish the
    model endpoint or send raw financial input to a third party. Empty means
    "no direct model configured" (the bridge path stays in effect).
    """
    raw = (url or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise UnsafeEndpointError(f"model URL must be http(s), got scheme {parts.scheme!r}")
    if not parts.hostname:
        raise UnsafeEndpointError(f"model URL has no host: {raw!r}")
    if parts.username or parts.password:
        raise UnsafeEndpointError("model URL must not embed credentials")
    if parts.query or parts.fragment:
        raise UnsafeEndpointError("model URL must not carry a query or fragment")
    if not _host_is_loopback(parts.hostname):
        raise UnsafeEndpointError(
            f"refusing a non-loopback model host: {parts.hostname!r} (the model server is local-only; "
            "no public model endpoint, tunnel, or relay is ever used)"
        )
    path = _reject_unsafe_path(parts.path or "", what="model URL path")
    return f"{parts.scheme}://{parts.netloc}{path.rstrip('/')}"


# ---------------------------------------------------------------------------
# Phase-H prompt mirror (byte-exact)
# ---------------------------------------------------------------------------
# The worker is deliberately standalone (stdlib + requests, no repo imports),
# so the canonical prompt from backend/model_provider/platrixa_prompt.py is
# mirrored here. scripts/platrixa_outbound_inference_worker_test.py asserts
# byte-equality against that module (loaded by path, dependency-free), so the
# two copies cannot silently drift. Do NOT reformat: the Phase-H adapter was
# fine-tuned on this exact SFT framing.

MODEL_MAX_NEW_TOKENS = 512
MODEL_TEMPERATURE = 0.0
MODEL_TOP_P = 1.0
MODEL_STOP_SEQUENCES: Tuple[str, ...] = (
    "\n### " + "Instruction:",
    "\n### " + "Input:",
    "\n### " + "Response:",
    "\nBelow is an " + "instruction",
    "\n" + "---",
)

ALPACA_PREFIX = (
    "Below is an instruction that describes a task, paired with an input "
    "that provides further context. Write a response that appropriately "
    "completes the request."
)

ALPACA_INSTRUCTION = (
    "You are the FYJC accounting language-understanding specialist. Parse "
    "the student's accounting language into a grounded structured "
    "interpretation with exactly these 18 fields: transaction_type, parties, "
    "amounts, payment_method, references, ambiguities, grounding, "
    "transaction_type_enum, payment_method_enum, ambiguity_flags, "
    "referenced_transaction_index, referenced_party, referenced_amount, "
    "field_confidences, overall_confidence, suggested_status, "
    "safety_flags, scope_flags. Do not invent missing information. Never "
    "produce journal entries, debit/credit decisions, or accounting "
    "conclusions. Output only machine-readable JSON with exactly these "
    "fields."
)


def build_model_prompt(text: str) -> str:
    """The byte-exact Phase-H SFT prompt (mirrored build_prompt)."""
    return (
        f"{ALPACA_PREFIX}\n\n"
        f"### Instruction:\n{ALPACA_INSTRUCTION}\n\n"
        f"### Input:\n{text}\n\n"
        f"### Response:\n"
    )


def build_contextual_input(
    text: str, prior_state: Optional[Dict[str, Any]] = None
) -> str:
    """The Input section for one transaction, optionally after approved state.

    In ordered mode the next transaction is shown the PREVIOUS transaction's
    kernel-approved accounting and its state hash. The framing never changes
    (``build_model_prompt`` is untouched, so its byte-exact contract and the
    test that enforces it stay valid); only the Input TEXT grows, and it is
    bounded. This is context for the model's proposal — never authority: the
    server re-validates every candidate from scratch.
    """
    if not prior_state:
        return text
    try:
        summary = json.dumps(
            prior_state, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        )
    except Exception:
        return text
    if len(summary) > MAX_PRIOR_STATE_CHARS:
        summary = summary[:MAX_PRIOR_STATE_CHARS]
    return (
        "Approved prior accounting state (deterministic kernel output; context "
        "only, do not restate or re-derive it):\n"
        f"{summary}\n\nCurrent transaction:\n{text}"
    )


def is_alpaca_prompt(prompt: str) -> bool:
    """Guard used before generation to prevent prompt substitution."""
    return (
        prompt.startswith(ALPACA_PREFIX)
        and "### Instruction:" in prompt
        and "### Input:" in prompt
    )


def resolve_lease_endpoint(base_url: str, candidate: str, job_id: str, suffix: str) -> str:
    """Resolve a server-provided ``renew_url``/``result_url`` safely.

    The server documents these as relative paths for the job it just handed
    out. A response is therefore refused when it is absolute, carries a query or
    fragment, contains traversal, or does not name EXACTLY this job id with
    EXACTLY the expected suffix. A hijacked or buggy response cannot redirect
    the worker's credential, its raw input, or its model output somewhere else.
    """
    value = (candidate or "").strip()
    if not value:
        raise MalformedResponseError("lease URL is missing from the claim response")
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        raise UnsafeEndpointError(f"refusing an absolute lease URL: {value!r}")
    if parts.query or parts.fragment:
        raise UnsafeEndpointError(f"refusing a lease URL with a query or fragment: {value!r}")
    _reject_unsafe_path(parts.path, what="lease URL path")
    if not parts.path.startswith("/"):
        raise UnsafeEndpointError(f"lease URL must be an absolute path: {value!r}")
    expected = f"/v1/worker/jobs/{job_id}{suffix}"
    if parts.path != expected:
        raise UnsafeEndpointError(
            f"lease URL does not address this job: expected {expected!r}, got {parts.path!r}"
        )
    return f"{base_url}{parts.path}"


def _bounded_identifier(value: Any, *, what: str, max_length: int = 128) -> str:
    if not isinstance(value, str):
        raise MalformedResponseError(f"{what} must be a string")
    trimmed = value.strip()
    if not trimmed or len(trimmed) > max_length or not BOUNDED_IDENTIFIER_RE.match(trimmed):
        raise MalformedResponseError(f"{what} is not a bounded identifier: {trimmed[:128]!r}")
    return trimmed


def _positive_number(value: Any, *, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MalformedResponseError(f"{what} must be a number")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        raise MalformedResponseError(f"{what} must be a positive finite number, got {value!r}")
    return number


def _generation(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise MalformedResponseError(f"lease generation must be a non-negative integer, got {value!r}")
    return int(value)


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------


def _iso(timestamp: Optional[float]) -> Optional[str]:
    """ISO-8601 UTC for a wall-clock timestamp, or None when unknown."""
    if not timestamp:
        return None
    return (
        datetime.datetime.fromtimestamp(float(timestamp), tz=datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def error_code_of(response: Any) -> str:
    """Extract ``error.code`` from a documented error envelope, else ""."""
    try:
        body = response.json()
    except Exception:
        return ""
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    if not isinstance(error, dict):
        return ""
    code = error.get("code")
    return code if isinstance(code, str) else ""


def _response_text(response: Any) -> str:
    text = getattr(response, "text", "")
    return text if isinstance(text, str) else ""


def rejection_code_of(response: Any) -> str:
    """A diagnostic code for a REJECTED submission.

    A deterministic rejection (HTTP 422) is answered with the engine's 5D
    envelope rather than an ``error`` envelope, so ``error.code`` is absent.
    Prefer the real code when there is one, else the engine's own terminal
    status, and only then a generic label.
    """
    code = error_code_of(response)
    if code:
        return code
    try:
        body = response.json()
    except Exception:
        return "CANDIDATE_REJECTED"
    if isinstance(body, dict):
        for key in ("status", "api_status"):
            value = body.get(key)
            if isinstance(value, str) and value:
                return value
    return "CANDIDATE_REJECTED"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkerConfig:
    """Everything the worker needs. No default here points at production."""

    api_base_url: str
    api_key: str
    worker_id: str
    bridge_url: str = DEFAULT_BRIDGE_URL
    bridge_key: Optional[str] = None
    bridge_paths: Tuple[str, ...] = DEFAULT_BRIDGE_PATHS
    bridge_timeout_s: float = 120.0
    bridge_max_response_bytes: int = MAX_BRIDGE_RESPONSE_BYTES
    model_url: Optional[str] = None
    model_id: str = DEFAULT_MODEL_ID
    model_key: Optional[str] = None
    model_timeout_s: float = DEFAULT_MODEL_TIMEOUT_S
    model_dialect: str = MODEL_DIALECT_CHAT
    max_result_bytes: int = MAX_RESULT_BYTES
    request_timeout_s: float = 30.0
    poll_interval_s: float = 5.0
    max_poll_interval_s: float = 60.0
    max_backoff_s: float = 60.0
    heartbeat_tick_s: float = 0.25
    shutdown_timeout_s: float = 10.0
    # Provenance override for the direct model path. ``None`` means "resolve
    # from the configured backend" (see ``OutboundInferenceWorker``), never
    # "invent a provider".
    model_provider: Optional[str] = None
    # Rate-limit policy (HTTP 429). ``rate_limit_max_retries`` is the number of
    # EXTRA attempts after the first 429, so 2 means at most 3 requests for one
    # job — enough to ride out a short window, never an aggressive loop.
    rate_limit_max_retries: int = 2
    rate_limit_max_wait_s: float = 60.0
    rate_limit_fallback_s: float = DEFAULT_RATE_LIMIT_FALLBACK_S
    # Optional local status file (S3). When set, a secret-free JSON snapshot is
    # atomically rewritten on every state change. No network listener is ever
    # opened: this is the "equivalent local status mechanism" the worker's
    # no-inbound-surface rule allows.
    status_file: Optional[str] = None
    # Shared multi-tenant runner reports operational state/model readiness to
    # the API so owner readiness can distinguish heartbeat from real inference.
    # Off by default so existing Android worker traffic is unchanged.
    status_reporting: bool = False


@dataclass(frozen=True)
class LeaseProof:
    """The wire proof ``{"owner": ..., "generation": N}``."""

    owner: str
    generation: int

    def to_wire(self) -> Dict[str, Any]:
        return {"owner": self.owner, "generation": self.generation}


class LeaseState:
    """The worker's client-side view of ONE lease.

    Holds the confirmed deadline (extended only by a *confirmed* renewal) and
    whether the worker has decided the lease is gone. It is advisory: the
    server's generation fence remains the authority at commit time.
    """

    def __init__(
        self,
        proof: LeaseProof,
        *,
        lease_seconds: float,
        renew_every_seconds: float,
        renew_url: str,
        result_url: str,
        now: Callable[[], float],
    ) -> None:
        self.proof = proof
        self.lease_seconds = float(lease_seconds)
        self.renew_every_seconds = float(renew_every_seconds)
        self.renew_url = renew_url
        self.result_url = result_url
        self._now = now
        self._lock = threading.Lock()
        self._deadline = now() + self.lease_seconds
        self._next_renew_at = now() + self.renew_every_seconds
        self._lost_reason: Optional[str] = None
        self.renewals = 0
        self.renewal_failures = 0
        # Set exactly once, when the lease is declared lost. Tests and the
        # shutdown path wait on this instead of sleeping.
        self.lost_event = threading.Event()

    # -- reads ------------------------------------------------------------

    @property
    def owner(self) -> str:
        return self.proof.owner

    @property
    def generation(self) -> int:
        return self.proof.generation

    @property
    def is_lost(self) -> bool:
        with self._lock:
            return self._lost_reason is not None

    @property
    def lost_reason(self) -> Optional[str]:
        with self._lock:
            return self._lost_reason

    @property
    def deadline(self) -> float:
        with self._lock:
            return self._deadline

    def renew_due(self, now: Optional[float] = None) -> bool:
        moment = self._now() if now is None else now
        with self._lock:
            return self._lost_reason is None and moment >= self._next_renew_at

    # -- transitions ------------------------------------------------------

    def mark_lost(self, reason: str) -> None:
        with self._lock:
            if self._lost_reason is None:
                self._lost_reason = reason
                logger.warning("lease %s/%s lost: %s", self.proof.owner, self.proof.generation, reason)
                self.lost_event.set()

    def fail_if_expired(self, now: Optional[float] = None) -> None:
        """Fail closed when the confirmed deadline has passed un-renewed."""
        moment = self._now() if now is None else now
        with self._lock:
            expired = self._lost_reason is None and moment >= self._deadline
        if expired:
            self.mark_lost(
                f"lease deadline passed without a confirmed renewal (deadline={self.deadline:.3f})"
            )

    def ensure_held(self, now: Optional[float] = None) -> None:
        """Raise :class:`LeaseLost` unless this worker may still submit.

        Called immediately before a submission. It cannot make the submission
        atomic — the server fence does that — it only avoids sending work the
        worker already knows is worthless.
        """
        if self.is_lost:
            raise LeaseLost(self.lost_reason or "lease lost")
        self.fail_if_expired(now)
        if self.is_lost:
            raise LeaseLost(self.lost_reason or "lease lost")

    def note_renewed(self, now: Optional[float] = None) -> None:
        """Record a CONFIRMED renewal: extend the deadline, not a guess."""
        moment = self._now() if now is None else now
        with self._lock:
            if self._lost_reason is not None:
                return
            self._deadline = moment + self.lease_seconds
            self._next_renew_at = moment + self.renew_every_seconds
            self.renewals += 1

    def note_renewal_failure(self, detail: str, now: Optional[float] = None) -> None:
        """Record a failed renewal attempt (transport-level, retryable).

        Repeated failures are tolerated ONLY until the confirmed deadline: at
        that point the lease is gone as far as this worker can tell, and its
        candidate must be discarded.
        """
        moment = self._now() if now is None else now
        with self._lock:
            if self._lost_reason is not None:
                return
            self.renewal_failures += 1
            self._next_renew_at = moment + self.renew_every_seconds
            expired = moment >= self._deadline
        logger.warning("lease renewal failed (%s); scheduling the next attempt", detail)
        if expired:
            self.mark_lost(f"renewal deadline passed after {self.renewal_failures} failure(s): {detail}")


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------


class LeaseHeartbeat(threading.Thread):
    """Renews ONE lease on its own thread until it is lost or stopped.

    TWO signals, deliberately kept apart:

      ``stop_event``    per-JOB. Set when this heartbeat's own job is finished
                        (``stop_heartbeat``). It must never be the worker-wide
                        shutdown event: a job ending is not the worker ending.
      ``shutdown_event`` worker-wide. Set by ``OutboundInferenceWorker.stop()``,
                        so an operator shutdown still tears down a heartbeat
                        that is in flight.

    The thread never touches the candidate, and stopping it is always safe: it
    waits on an event rather than on a network call, so shutdown does not depend
    on a renewal returning.
    """

    def __init__(
        self,
        *,
        state: LeaseState,
        renew: Callable[[], None],
        stop_event: threading.Event,
        tick_s: float = 0.25,
        now: Callable[[], float] = time.monotonic,
        shutdown_event: Optional[threading.Event] = None,
    ) -> None:
        super().__init__(name="platrixa-lease-heartbeat", daemon=True)
        self.state = state
        self._renew = renew
        # NOTE: never name this ``_stop`` — ``threading.Thread`` owns a private
        # ``_stop()`` method that ``join()`` calls, and shadowing it breaks the
        # join with "TypeError: 'Event' object is not callable".
        self._stop_signal = stop_event
        self._shutdown = shutdown_event if shutdown_event is not None else threading.Event()
        self._tick = max(0.001, float(tick_s))
        self._now = now

    def request_stop(self) -> None:
        """Ask this heartbeat to exit (per-job teardown)."""
        self._stop_signal.set()

    def run(self) -> None:  # pragma: no cover - exercised via events in tests
        while not self._stop_signal.is_set() and not self._shutdown.is_set():
            if self._stop_signal.wait(self._tick):
                return
            if self._shutdown.is_set() or self.state.is_lost:
                return
            self._tick_once()

    def _tick_once(self) -> None:
        now = self._now()
        if not self.state.renew_due(now):
            # Nothing due yet, but a deadline that has already passed (a very
            # short lease, or a stalled clock) must still fail closed.
            self.state.fail_if_expired(now)
            return
        try:
            self._renew()
        except LeaseLost as exc:
            # The server refused the renewal: this worker is fenced out.
            self.state.mark_lost(f"renewal refused (LEASE_LOST): {exc}")
        except (MalformedResponseError, UnsafeEndpointError) as exc:
            # A renewal we cannot interpret is not proof of ownership. Fail
            # closed rather than assume the lease is still ours.
            self.state.mark_lost(f"renewal proof unusable: {exc}")
        except WorkerError as exc:
            self.state.note_renewal_failure(str(exc))
        else:
            self.state.note_renewed(self._now())


# ---------------------------------------------------------------------------
# Claim shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchTransactionSpec:
    """One transaction of a claimed batch, as the SERVER described it."""

    transaction_id: str
    index: int
    input: str


@dataclass
class ClaimedJob:
    """One claimed inference job, with its live lease state."""

    job_id: str
    request_id: Optional[str]
    raw_input: str
    state: LeaseState
    # Tenant that owns this job, as reported by the server. Optional so an
    # older server (which did not include it) remains compatible.
    tenant_id: Optional[str] = None
    # Batch shape. Defaults keep every pre-batch construction site (and the
    # existing test fixtures) a single-transaction job.
    mode: str = MODE_SINGLE
    transactions: Tuple[BatchTransactionSpec, ...] = ()
    batch_budget_seconds: float = 0.0
    transaction_result_url: Optional[str] = None
    prior_state: Optional[Dict[str, Any]] = None

    @property
    def lease(self) -> LeaseState:
        return self.state

    @property
    def is_batch(self) -> bool:
        return self.mode in (MODE_INDEPENDENT, MODE_ORDERED)


@dataclass
class ClaimResult:
    """A claim outcome: either explicit NO_WORK or exactly one job."""

    no_work: bool
    retry_after_seconds: float = 5.0
    job: Optional[ClaimedJob] = None


@dataclass(frozen=True)
class ModelReadiness:
    """The result of ONE local model-readiness probe (S1).

    ``configured`` is False in device-bridge mode, where the worker does not
    own the model call and therefore cannot (and must not pretend to) probe it.
    ``ready`` is the only thing the claim gate acts on; ``reason`` is a bounded,
    secret-free diagnostic for the operator and for the health snapshot (S3).
    """

    configured: bool
    ready: bool
    reason: str
    model_ids: Tuple[str, ...] = ()
    checked_at: float = 0.0

    @property
    def probe_configured(self) -> bool:
        """Alias for ``configured`` for test / API compatibility."""
        return self.configured


class SubmitOutcome(dict):
    """What the result endpoint actually did with a candidate (Stage 2 O2).

    ``replayed`` is decided ONLY by the server's ``Idempotent-Replayed``
    header; the worker never infers it. ``True`` means the envelope is a
    previously committed authoritative result being replayed — this candidate
    did not become authoritative. ``False`` means no replay was claimed, i.e.
    the server performed a fresh fenced commit at this owner/generation.

    A ``dict`` subclass on purpose: every existing caller still receives the
    server's envelope unchanged (equality, indexing, ``json.dumps`` all behave
    exactly as before), while the replay decision travels ALONGSIDE the payload
    instead of being guessed from it. The distinction is reporting-only —
    nothing on the device can change what was committed — but a device operator
    must not be told that a discarded candidate was accepted.
    """

    def __init__(self, envelope: Dict[str, Any], replayed: bool) -> None:
        super().__init__(envelope)
        self.replayed = bool(replayed)

    @property
    def accepted(self) -> bool:
        """True only for a FRESH acceptance (never for a replay)."""
        return not self.replayed


# ---------------------------------------------------------------------------
# Run report
# ---------------------------------------------------------------------------
# Why a run ended with the count it did. The legacy summary line
# ("worker stopped; N job(s) submitted and accepted") is printed by an idle
# server, by a run whose every claim was refused, and by a run that claimed a
# job it could not commit — so the counters below record which of those
# actually happened. They are observations only: nothing here is inferred from
# silence, and no counter changes what the server decides.

RUN_REPORT_KEYS: Tuple[str, ...] = (
    "claims",           # claim requests actually sent
    "claim_failures",   # claim attempts that produced no claim outcome
    "no_work",          # explicit NO_WORK answers
    "claimed",          # jobs handed to this worker
    "accepted",         # fresh fenced commits (== run_forever's return value)
    "replayed",         # candidates the server reported as already committed
    "rejected",         # submission refused by the server (candidate discarded)
    "lease_lost",       # fenced out / lapsed before committing
    "bridge_failures",  # bridge unreachable or response refused (never submitted)
    "unknown",          # submission response unusable or transport-ambiguous
    "readiness_waits",  # polls skipped because the local model was not ready
    "failures_reported",       # failures the server acknowledged (RETRY_WAIT/FAILED)
    "failure_report_failures", # failure reports the server/store did not accept
    "slot_waits",             # claims released because the device slot was busy
)


def format_run_report(report: Dict[str, int]) -> str:
    """One operator-facing line: counts plus the outcome they add up to.

    Pure formatting over what :meth:`OutboundInferenceWorker.run_forever`
    observed. The ``outcome:`` clause is a description of the counters, not a
    guess about the server: "NO_WORK only" is emitted only when the server
    actually answered NO_WORK and no job was claimed.
    """
    claims = int(report.get("claims", 0))
    failures = int(report.get("claim_failures", 0))
    no_work = int(report.get("no_work", 0))
    claimed = int(report.get("claimed", 0))
    accepted = int(report.get("accepted", 0))
    replayed = int(report.get("replayed", 0))
    rejected = int(report.get("rejected", 0))
    lease_lost = int(report.get("lease_lost", 0))
    bridge = int(report.get("bridge_failures", 0))
    unknown = int(report.get("unknown", 0))
    readiness_waits = int(report.get("readiness_waits", 0))
    reported = int(report.get("failures_reported", 0))
    report_failed = int(report.get("failure_report_failures", 0))

    if claims == 0 and readiness_waits > 0:
        outcome = (
            f"model not ready — {readiness_waits} readiness wait(s); "
            "no job was claimed"
        )
    elif claims == 0:
        outcome = "no claim was attempted (poll budget 0, or a stop was already requested)"
    elif claimed == 0 and failures == claims:
        outcome = (
            f"every claim attempt failed ({failures}); "
            "the server returned no claim outcome"
        )
    elif claimed == 0:
        also = f"; {failures} claim attempt(s) also failed" if failures else ""
        outcome = f"NO_WORK only — the server reported no runnable job for this tenant{also}"
    else:
        outcome = (
            f"claimed {claimed} job(s): {accepted} accepted, {replayed} replayed, "
            f"{rejected} rejected, {lease_lost} lease-lost, "
            f"{bridge} bridge-failure(s), {unknown} unknown, "
            f"{reported} failure(s) reported"
        )

    return (
        f"claims={claims} claim-failures={failures} no-work={no_work} claimed={claimed} "
        f"accepted={accepted} replayed={replayed} rejected={rejected} "
        f"lease-lost={lease_lost} bridge-failures={bridge} unknown={unknown} "
        f"readiness-waits={readiness_waits} "
        f"failures-reported={reported} failure-report-failures={report_failed} "
        f"— outcome: {outcome}"
    )


def bounded_failure_message(reason: str) -> str:
    """One line, bounded, secret-free, and payload-free.

    The message is a FIXED TAXONOMY description produced by
    :func:`classify_processing_failure`, never exception text and never model
    output, so it cannot carry a credential or a financial payload. It is still
    normalised here (newlines collapsed, length bounded) because it crosses the
    wire into the job's stored error envelope.
    """
    text = " ".join(str(reason or "").split())
    return text[:200]


def classify_processing_failure(exc: BaseException) -> Tuple[str, str]:
    """``(error_code, bounded_reason)`` for a candidate that was never produced.

    The codes are the SERVER's existing vocabulary. Retryability is not decided
    here: the server's ``classify_failure`` owns that, so this function only has
    to name the condition honestly.

      * rate limit / unreachable / 5xx   → MODEL_UNAVAILABLE   (retryable)
      * model credential refused         → UNAUTHORIZED        (permanent)
      * model endpoint refused the shape → REQUEST_MALFORMED   (permanent)
      * unusable model output            → VALIDATION_FAILED   (permanent)
      * anything else                    → INTERNAL_ERROR      (retryable)
    """
    if isinstance(exc, ModelRequestRejected):
        if exc.code == FAILURE_CODE_UNAUTHORIZED:
            return FAILURE_CODE_UNAUTHORIZED, "the model endpoint rejected the credential"
        return FAILURE_CODE_REQUEST_MALFORMED, "the model endpoint refused the request shape"
    if isinstance(exc, ModelRateLimitError):
        return (
            FAILURE_CODE_MODEL_UNAVAILABLE,
            "the model endpoint rate-limited the request (429) and no safe retry remained",
        )
    if isinstance(exc, BridgeUnavailableError):
        return FAILURE_CODE_MODEL_UNAVAILABLE, "the model endpoint or device bridge was unavailable"
    if isinstance(exc, BridgeResponseError):
        return (
            FAILURE_CODE_VALIDATION_FAILED,
            "the model output was unusable (empty, malformed, or an incomplete stream)",
        )
    return FAILURE_CODE_INTERNAL_ERROR, "an unexpected worker error prevented a candidate"


# Exit code for a FATAL claim rejection (a non-retryable ApiError, e.g. HTTP
# 401). Deliberately distinct from 0 (run finished), 2 (configuration error)
# and 130 (interrupt), so an operator can tell a refused credential from a bad
# flag or a clean stop without reading the text.
EXIT_FATAL_CLAIM = 3


def fatal_claim_message(exc: Any) -> str:
    """One bounded, secret-free line naming a fatal claim rejection.

    Deliberately NOT ``str(exc)``: an ``ApiError`` built from an unexpected
    status carries the server's RAW RESPONSE BODY as its message (see the
    ``status != 200`` branch of :meth:`claim`), and this line is printed to
    the operator's terminal. Only the HTTP status and a shape-checked error
    code appear — never a request header, API key, DSN, response body or
    traceback. An error code that is not a bounded identifier degrades to a
    fixed token instead of being echoed.
    """
    code = str(getattr(exc, "code", "") or "")
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", code) is None:
        code = "UNSPECIFIED"
    try:
        status = int(getattr(exc, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    return f"fatal claim error: HTTP {status} {code} (not retryable; run stopped)"


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------


class OutboundInferenceWorker:
    """Claims inference jobs outbound, bridges them locally, and submits them."""

    #: Device-wide limiter (scripts/platrixa_slot_limiter.SlotLimiter) or None.
    #: Injected by ``main`` when ``--slot-dir`` is configured, so an embedder
    #: or a test that constructs the worker directly keeps today's behaviour.
    _slot_limiter: Optional[Any] = None
    _slot_wait_s: float = 5.0

    def __init__(
        self,
        config: WorkerConfig,
        *,
        session: Optional[Any] = None,
        bridge_session: Optional[Any] = None,
        model_session: Optional[Any] = None,
        now: Callable[[], float] = time.monotonic,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._config = config
        self._api_base_url = normalize_api_base_url(config.api_base_url)
        self._bridge_base_url = normalize_bridge_url(config.bridge_url)
        self._api_key = (config.api_key or "").strip()
        if not self._api_key:
            raise WorkerConfigError(f"no API key configured ({API_KEY_ENV} / --api-key)")
        self._worker_id = (config.worker_id or "").strip()
        if not BOUNDED_IDENTIFIER_RE.match(self._worker_id):
            raise WorkerConfigError(
                "worker id must match ^[A-Za-z0-9._-]{1,128}$ (the server discards anything else, "
                "which would make every renewal proof mismatch)"
            )
        self._bridge_key = (config.bridge_key or "").strip() or None
        self._bridge_paths = tuple(config.bridge_paths) or DEFAULT_BRIDGE_PATHS
        # Direct model endpoint (optional): validated exactly like the bridge.
        self._model_base_url = normalize_model_url(config.model_url)
        self._model_id = (config.model_id or "").strip() or DEFAULT_MODEL_ID
        if not BOUNDED_IDENTIFIER_RE.match(self._model_id):
            raise WorkerConfigError(
                "model id must match ^[A-Za-z0-9._-]{1,128}$ "
                f"(got {self._model_id!r})"
            )
        self._model_key = (config.model_key or "").strip() or None
        self._model_timeout_s = float(config.model_timeout_s)
        if self._model_timeout_s <= 0:
            raise WorkerConfigError(
                f"model timeout must be positive (got {config.model_timeout_s!r})"
            )
        dialect = (config.model_dialect or "").strip().lower()
        if dialect not in MODEL_DIALECTS:
            raise WorkerConfigError(
                f"model dialect must be one of {MODEL_DIALECTS} (got {config.model_dialect!r})"
            )
        self._model_dialect = dialect
        # Provider provenance is CONFIGURATION, never model output: the value is
        # fixed here, before any request, and is never read back from a response.
        self._model_provider = self._resolve_model_provider(config)
        retries = int(config.rate_limit_max_retries)
        if retries < 0 or retries > 10:
            raise WorkerConfigError(
                f"rate limit retries must be between 0 and 10 (got {config.rate_limit_max_retries!r})"
            )
        self._rate_limit_max_retries = retries
        max_wait = float(config.rate_limit_max_wait_s)
        if max_wait <= 0:
            raise WorkerConfigError(
                f"rate limit max wait must be positive (got {config.rate_limit_max_wait_s!r})"
            )
        self._rate_limit_max_wait_s = max_wait
        fallback_wait = float(config.rate_limit_fallback_s)
        if fallback_wait < 0:
            raise WorkerConfigError(
                f"rate limit fallback must not be negative (got {config.rate_limit_fallback_s!r})"
            )
        self._rate_limit_fallback_s = fallback_wait
        # The lease currently being served, if any. Used ONLY to refuse a wait
        # that would outlive the confirmed lease; the server fence stays the
        # authority on ownership.
        self._active_lease: Optional[LeaseState] = None
        self._now = now
        self._session = session if session is not None else requests.Session()
        self._bridge_session = bridge_session if bridge_session is not None else requests.Session()
        self._model_session = model_session if model_session is not None else requests.Session()
        # ONE shutdown signal, shared with the heartbeat, so stopping the worker
        # also stops renewals without waiting on a network call.
        self._stop_event = threading.Event()
        self._sleep = sleep if sleep is not None else self._stop_event.wait
        # Stage 2 O2 reporting: fresh acceptances vs idempotent replays, kept
        # apart so a run log cannot claim more committed results than it made.
        self._last_run_stats: Dict[str, int] = {"accepted": 0, "replayed": 0}
        # Claim-stage diagnostics: distinguishes an idle queue from a run that
        # never got a claim answer at all (see ``format_run_report``).
        self._last_run_report: Dict[str, int] = {key: 0 for key in RUN_REPORT_KEYS}
        # S1/S3: the most recent readiness probe (None until the first probe).
        self._last_readiness: Optional[ModelReadiness] = None
        # S3: observable lifecycle. Wall-clock timestamps are for humans and for
        # the status file; lease timing still uses the injected monotonic clock.
        self._state: str = STATE_STARTING
        self._state_since: float = time.time()
        self._started_at: float = time.time()
        self._liveness_at: float = self._started_at
        self._last_claim_at: Optional[float] = None
        self._last_claim_job_id: Optional[str] = None
        self._last_completed_job_id: Optional[str] = None
        self._last_completed_at: Optional[float] = None
        self._last_failure_category: Optional[str] = None
        self._status_reporting = bool(getattr(config, "status_reporting", False))
        self._inference_state: str = "unknown"
        self._last_inference_ok: Optional[bool] = None
        self._last_latency_ms: Optional[int] = None
        self._last_error_code: Optional[str] = None
        self._last_job_latency_ms: Optional[int] = None

    # -- introspection ----------------------------------------------------

    @property
    def config(self) -> WorkerConfig:
        return self._config

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def stop_event(self) -> threading.Event:
        """The shutdown signal. Shared with the heartbeat by design."""
        return self._stop_event

    @property
    def last_run_stats(self) -> Dict[str, int]:
        """``{accepted, replayed}`` from the last ``run_forever`` (Stage 2 O2)."""
        return dict(self._last_run_stats)

    @property
    def last_run_report(self) -> Dict[str, int]:
        """The claim/processing counters behind the last ``run_forever``.

        Unlike :attr:`last_run_stats` (a Stage 2 O2 contract other code reads),
        this is diagnostic: it says whether the run saw NO_WORK, whether its
        claims failed, and what happened to the jobs it did claim.
        """
        return dict(self._last_run_report)

    @property
    def last_readiness(self) -> Optional[ModelReadiness]:
        """The most recent local-model readiness probe, or None before the first."""
        return self._last_readiness

    @property
    def state(self) -> str:
        """The worker-local lifecycle state (one of :data:`WORKER_STATES`)."""
        return self._state

    # -- observability (S3) ------------------------------------------------

    def set_state(self, state: str, *, detail: str = "") -> None:
        """Record a lifecycle transition, log it, and refresh the status file.

        Logging only on a CHANGE keeps the log readable; the status file is
        refreshed on every call so a reader sees the latest counters.
        """
        if state not in WORKER_STATES:
            raise ValueError(f"unknown worker state: {state!r}")
        changed = state != self._state
        self._state = state
        if changed:
            self._state_since = time.time()
            if detail:
                logger.info("worker state → %s (%s)", state, detail)
            else:
                logger.info("worker state → %s", state)
        self._write_status_file()

    def _touch_liveness(self) -> None:
        self._liveness_at = time.time()

    def health_snapshot(self) -> Dict[str, Any]:
        """A secret-free, operator-facing view of this worker (S3).

        Contains NO tenant key, NO model key, NO authorization header, and NO
        transaction text: the model ids and bounded reason strings are the only
        free-form values. ``liveness`` says whether the process is running;
        ``readiness`` says whether it can serve a job right now — a worker
        blocked on a cold model is live but not ready.
        """
        now = time.time()
        readiness = self._last_readiness
        return {
            "worker_id": self._worker_id,
            "model_id": self._model_id,
            "model_endpoint": self._model_base_url,
            "state": self._state,
            "state_since": _iso(self._state_since),
            "started_at": _iso(self._started_at),
            "uptime_seconds": round(max(0.0, now - self._started_at), 1),
            "liveness": {
                "alive": not self._stop_event.is_set(),
                "last_heartbeat_at": _iso(self._liveness_at),
            },
            "readiness": {
                "probe_configured": bool(readiness.configured) if readiness else False,
                "ready": bool(readiness.ready) if readiness else False,
                "reason": readiness.reason if readiness else "not probed yet",
                "model_ids": list(readiness.model_ids) if readiness else [],
                "checked_at": _iso(readiness.checked_at) if readiness and readiness.checked_at else None,
            },
            "last_claim_at": _iso(self._last_claim_at),
            "last_claim_job_id": self._last_claim_job_id,
            "last_completed_job_id": self._last_completed_job_id,
            "last_completed_at": _iso(self._last_completed_at),
            "last_failure_category": self._last_failure_category,
            "counters": dict(self._last_run_report),
        }

    def _write_status_file(self) -> None:
        """Atomically replace the status file, if one is configured.

        Written to a sibling temp file and renamed, so a reader never sees a
        half-written snapshot. A write failure is logged once and never affects
        job processing: observability must not take the worker down.
        """
        path = (self._config.status_file or "").strip()
        if not path:
            return
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            payload = json.dumps(self.health_snapshot(), indent=2, sort_keys=True)
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            os.replace(tmp_path, path)
        except OSError as exc:  # pragma: no cover - filesystem failure path
            logger.warning("status file write failed (non-fatal): %s", exc)

    # -- secret hygiene ---------------------------------------------------

    def _redact(self, text: str) -> str:
        out = str(text)
        for secret in (self._api_key, self._bridge_key, self._model_key):
            if secret:
                out = out.replace(secret, "***")
        return out

    def _api_headers(self) -> Dict[str, str]:
        """API credentials ONLY. The bridge key is never sent to the API."""
        return {
            API_KEY_HEADER: self._api_key,
            WORKER_ID_HEADER: self._worker_id,
            "Content-Type": "application/json",
        }

    def _bridge_headers(self) -> Dict[str, str]:
        """Bridge credentials ONLY. The tenant API key is never sent to the bridge."""
        headers = {"Content-Type": "application/json"}
        if self._bridge_key:
            headers[BRIDGE_KEY_HEADER] = self._bridge_key
        return headers

    def _model_headers(self) -> Dict[str, str]:
        """Model endpoint credentials ONLY. The tenant API key never reaches the model."""
        headers = {"Content-Type": "application/json"}
        if self._model_key:
            headers["Authorization"] = f"Bearer {self._model_key}"
        return headers

    # -- provenance -------------------------------------------------------

    def _resolve_model_provider(self, config: WorkerConfig) -> Optional[str]:
        """The provider label to RECORD, resolved from configuration alone.

        Rules, in order:

          1. An explicit ``--model-provider`` / ``PLATRIXA_WORKER_MODEL_PROVIDER``
             wins. ``unknown`` (and its aliases) resolves to the explicit
             ``PROVENANCE_UNKNOWN`` sentinel rather than inventing a name.
          2. Otherwise, when this worker calls a model endpoint itself, the
             backend IS the phone's llama.cpp server, so ``android-llama-server``
             is accurate — and it is exactly what the previous hardcoded value
             said, which is why existing device records do not change.
          3. In device-bridge mode the worker never constructs a model block (the
             bridge app reports its own identity), so it records nothing: ``None``.

        A provider label that is not a bounded identifier is a configuration
        error, not something to silently sanitise into a false claim.
        """
        raw = (config.model_provider or "").strip()
        if raw:
            if raw.lower() in UNKNOWN_PROVIDER_ALIASES:
                return PROVENANCE_UNKNOWN
            if BOUNDED_PROVIDER_RE.match(raw) is None:
                raise WorkerConfigError(
                    "model provider must match ^[A-Za-z0-9._-]{1,64}$ "
                    f"(got {raw[:40]!r})"
                )
            return raw
        return DEFAULT_MODEL_PROVIDER if self._model_base_url is not None else None

    # -- model discovery ---------------------------------------------------

    def needs_model_discovery(self) -> bool:
        """True when the id must be resolved from the endpoint at STARTUP.

        Only ``--model-id auto`` (or ``PLATRIXA_WORKER_MODEL_ID=auto``) and a
        configured model endpoint qualify. Any explicit id, and device-bridge
        mode, are left exactly as they were.
        """
        return self._model_base_url is not None and self._model_id == MODEL_ID_AUTO

    def preflight_model_endpoint(self) -> Optional[str]:
        """Resolve ``auto`` from ``GET /v1/models`` — loopback only, once.

        llama.cpp servers answer ``/v1/models`` with the id of the model they
        actually loaded, which is the only authoritative answer to "what model
        is this?". Resolving it BEFORE the first claim means an unusable or
        ambiguous endpoint is a configuration error (exit 2), never a job that
        fails one at a time.

        Only a single, unambiguous id is accepted: guessing between several
        would put a possibly wrong model in the recorded provenance. On success
        the resolved id is used for the request payload AND the provenance
        block, so the two can never disagree.
        """
        if not self.needs_model_discovery():
            return self._model_id

        url = f"{self._model_base_url}{MODEL_LIST_PATH}"
        try:
            response = self._get(
                url,
                headers=self._model_headers(),
                timeout=min(30.0, float(self._model_timeout_s)),
                session=self._model_session,
            )
        except TransportError as exc:
            raise WorkerConfigError(
                "model discovery failed: the model endpoint is unreachable "
                f"at {self._model_base_url}"
            ) from exc

        status = int(response.status_code)
        if status != 200:
            raise WorkerConfigError(
                f"model discovery failed: GET {MODEL_LIST_PATH} returned HTTP {status}"
            )
        try:
            body = response.json()
        except Exception as exc:
            raise WorkerConfigError("model discovery failed: /v1/models is not valid JSON") from exc

        ids: List[str] = []
        if isinstance(body, dict) and isinstance(body.get("data"), list):
            for item in body["data"]:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    candidate = item["id"].strip()
                    if candidate:
                        ids.append(candidate)
        unique = sorted(set(ids))
        if not unique:
            raise WorkerConfigError(
                "model discovery failed: /v1/models advertised no model id"
            )
        if len(unique) > 1:
            raise WorkerConfigError(
                f"model discovery is ambiguous: /v1/models advertised {len(unique)} ids; "
                f"set {MODEL_ID_ENV} explicitly instead of 'auto'"
            )
        resolved = unique[0]
        if BOUNDED_IDENTIFIER_RE.match(resolved) is None:
            raise WorkerConfigError(
                "model discovery returned an unusable model id: "
                f"{resolved[:40]!r}"
            )
        self._model_id = resolved
        logger.info("model discovery: using the endpoint's only advertised id (%s)", resolved)
        return resolved

    # -- rate-limit waiting ------------------------------------------------

    def _retry_after_header(self, response: Any) -> Optional[str]:
        headers = getattr(response, "headers", None) or {}
        raw = headers.get("Retry-After")
        if raw is None:
            # A test double's plain dict is case-sensitive; requests' mapping is not.
            for key, value in dict(headers).items():
                if str(key).lower() == "retry-after":
                    raw = value
                    break
        return None if raw is None else str(raw)

    def _rate_limit_wait_s(self, response: Any, attempt: int) -> float:
        """How long to wait after a 429: the provider's hint, else backoff.

        The provider's ``Retry-After`` is honoured when it is usable; when it is
        absent or invalid a bounded exponential fallback is used. Either way the
        result is clamped to ``[0, rate_limit_max_wait_s]``, so a header saying
        "wait an hour" can never park a leased job for an hour.
        """
        hint = parse_retry_after(self._retry_after_header(response))
        if hint is None:
            wait = self._rate_limit_fallback_s * (2 ** max(0, int(attempt) - 1))
        else:
            wait = hint
        return min(max(float(wait), 0.0), self._rate_limit_max_wait_s)

    def _sleep_within_lease(self, seconds: float) -> bool:
        """Sleep only while the CONFIRMED lease can still cover the wait.

        Returns ``False`` when the wait would outlive the lease's safe window
        (the caller must then stop waiting and report a retryable failure);
        raises :class:`LeaseLost` when the lease is lost while waiting.

        The wait is sliced into short sleeps so a stop request or a lost lease is
        noticed promptly instead of after the whole delay. Slices are counted,
        not measured against the clock, so an injected test clock cannot spin.
        """
        if seconds <= 0:
            return True
        state = self._active_lease
        if state is not None:
            if state.is_lost:
                raise LeaseLost(state.lost_reason or "lease lost")
            remaining = state.deadline - self._now()
            # Keep a quarter-lease margin: the wait must fit even if no renewal
            # lands while we sleep. Renewals extend the deadline; this check
            # never assumes one that has not happened.
            margin = max(1.0, state.lease_seconds * 0.25)
            if float(seconds) > remaining - margin:
                return False

        slice_s = 0.25
        slices = max(1, int((float(seconds) + slice_s - 1e-6) / slice_s))
        for _ in range(slices):
            if self._stop_event.is_set():
                break
            if state is not None and state.is_lost:
                raise LeaseLost(state.lost_reason or "lease lost")
            self._sleep(slice_s)
        return True

    # -- transport --------------------------------------------------------

    def _post(
        self,
        url: str,
        payload: Optional[Dict[str, Any]],
        *,
        headers: Dict[str, str],
        timeout: float,
        session: Optional[Any] = None,
    ) -> Any:
        client = session if session is not None else self._session
        try:
            if payload is None:
                return client.post(url, headers=headers, timeout=timeout)
            return client.post(url, json=payload, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            raise TransportError(self._redact(f"POST {url} failed: {exc}")) from exc

    def _get(
        self,
        url: str,
        *,
        headers: Dict[str, str],
        timeout: float,
        session: Optional[Any] = None,
    ) -> Any:
        """GET a read-only endpoint (model discovery / readiness).

        Discovery-style probes are GETs by contract. Sending a POST instead —
        the pre-S1 behaviour — asks a llama.cpp server to interpret a body it
        never received, so a healthy endpoint can look broken. This helper
        keeps the probe on the documented verb.
        """
        client = session if session is not None else self._session
        try:
            return client.get(url, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            raise TransportError(self._redact(f"GET {url} failed: {exc}")) from exc

    # -- readiness gate ---------------------------------------------------

    def model_ready(self) -> ModelReadiness:
        """Probe whether the local model can serve a job RIGHT NOW (S1).

        The worker calls its own device's llama.cpp-compatible server, whose
        documented discovery contract is ``GET /v1/models``. A job is claimed
        only when that probe succeeds, advertises a model id, and includes the
        configured id (or resolves a single id when ``--model-id auto`` is in
        effect).

        Fail-closed cases (all read as NOT ready, and none of them claim):
        unreachable endpoint, timeout, non-200 status, invalid JSON, an empty
        model list, an ambiguous list under ``auto``, and a configured id the
        server does not advertise.

        Device-bridge mode is deliberately reported as ``configured=False,``
        ``ready=True``: the bridge process owns its model lifecycle and there is
        no documented bridge health route to probe, so inventing one would be a
        false claim. Existing bridge behaviour is therefore unchanged.

        Every call performs a FRESH probe (no caching), so a model that goes
        down between polls is noticed before the next claim rather than
        discovered by burning a claimed job.
        """
        if self._model_base_url is None:
            return self._record_readiness(
                configured=False,
                ready=True,
                reason="device-bridge mode: the bridge owns model readiness",
            )

        url = f"{self._model_base_url}{MODEL_LIST_PATH}"
        try:
            response = self._get(
                url,
                headers=self._model_headers(),
                timeout=min(DEFAULT_READINESS_TIMEOUT_S, float(self._model_timeout_s)),
                session=self._model_session,
            )
        except TransportError:
            return self._record_readiness(
                configured=True,
                ready=False,
                reason="model endpoint unreachable",
            )

        status = int(getattr(response, "status_code", 0) or 0)
        if status != 200:
            return self._record_readiness(
                configured=True,
                ready=False,
                reason=f"model endpoint returned HTTP {status}",
            )
        try:
            body = response.json()
        except Exception:
            return self._record_readiness(
                configured=True,
                ready=False,
                reason=f"GET {MODEL_LIST_PATH} is not valid JSON",
            )

        ids = self._advertised_model_ids(body)
        if not ids:
            return self._record_readiness(
                configured=True,
                ready=False,
                reason=f"GET {MODEL_LIST_PATH} advertised no model id",
            )
        if self._model_id == MODEL_ID_AUTO:
            if len(ids) > 1:
                return self._record_readiness(
                    configured=True,
                    ready=False,
                    reason=f"model discovery is ambiguous ({len(ids)} ids)",
                    model_ids=tuple(ids),
                )
            self._model_id = ids[0]
        elif self._model_id not in ids:
            return self._record_readiness(
                configured=True,
                ready=False,
                reason=(
                    f"configured model id {self._model_id!r} is not advertised "
                    "by the model endpoint"
                ),
                model_ids=tuple(ids),
            )
        return self._record_readiness(
            configured=True,
            ready=True,
            reason="model ready",
            model_ids=tuple(ids),
        )

    @staticmethod
    def _advertised_model_ids(body: Any) -> List[str]:
        """The bounded model ids in a ``GET /v1/models`` body.

        Anything malformed is simply not an id: a readiness probe must never
        invent one from a partial response.
        """
        ids: List[str] = []
        if isinstance(body, dict) and isinstance(body.get("data"), list):
            for item in body["data"]:
                if not isinstance(item, dict):
                    continue
                candidate = item.get("id")
                if not isinstance(candidate, str):
                    continue
                trimmed = candidate.strip()
                if trimmed and BOUNDED_IDENTIFIER_RE.match(trimmed):
                    ids.append(trimmed)
        return sorted(set(ids))

    def _record_readiness(
        self,
        *,
        configured: bool,
        ready: bool,
        reason: str,
        model_ids: Tuple[str, ...] = (),
    ) -> ModelReadiness:
        readiness = ModelReadiness(
            configured=bool(configured),
            ready=bool(ready),
            reason=reason,
            model_ids=tuple(model_ids),
            checked_at=time.time(),
        )
        self._last_readiness = readiness
        return readiness

    def _api_post(self, url: str, payload: Optional[Dict[str, Any]]) -> Any:
        return self._post(
            url,
            payload,
            headers=self._api_headers(),
            timeout=float(self._config.request_timeout_s),
        )

    def _report_status(
        self,
        *,
        model_ready: Optional[bool] = None,
        model_reason: str = "",
        model_ids: Tuple[str, ...] = (),
        inference_performed: bool = False,
        reset_inference: bool = False,
    ) -> None:
        """Best-effort operational status post for shared runners.

        Disabled by default so the existing Android worker makes no new calls.
        A 404/405 from an older API is ignored: status reporting is additive.
        No credential, tenant input, or model output is included.
        """
        if not self._status_reporting:
            return
        payload: Dict[str, Any] = {
            "state": self._state,
            "model_ready": model_ready,
            "model_reason": model_reason,
            "model_ids": list(model_ids),
            "inference_state": self._inference_state,
            "last_inference_ok": self._last_inference_ok,
            "last_latency_ms": self._last_latency_ms,
            "last_error_code": self._last_error_code,
            "inference_performed": bool(inference_performed),
            "reset_inference": bool(reset_inference),
        }
        try:
            response = self._api_post(self._api_base_url + STATUS_PATH, payload)
            status = int(getattr(response, "status_code", 0) or 0)
            if status in (404, 405):
                logger.debug("worker status endpoint not available (HTTP %s)", status)
            elif status >= 400:
                logger.debug("worker status report refused (HTTP %s)", status)
        except Exception as exc:
            logger.debug("worker status report skipped: %s", type(exc).__name__)

    # -- claim ------------------------------------------------------------

    def claim(self) -> ClaimResult:
        """Claim at most ONE inference job for this tenant.

        An explicit NO_WORK answer carries a bounded pacing hint; the worker
        backs off instead of spinning.
        """
        response = self._api_post(self._api_base_url + CLAIM_PATH, None)
        status = int(response.status_code)
        if status == 401 or status == 403:
            raise ApiError(status, error_code_of(response) or "UNAUTHORIZED",
                           "the API rejected this tenant key", retryable=False)
        if status == 503:
            # Two different 503s reach here: the admission guard refusing the
            # request because metering is unreachable (METERING_UNAVAILABLE),
            # and the queue's own store being down (ASYNC_UNAVAILABLE). The
            # status and the code are unchanged; only the human message stops
            # blaming the durable store when the store was never asked.
            claim_code = error_code_of(response) or "ASYNC_UNAVAILABLE"
            claim_reason = (
                "the metering/admission boundary is unavailable; no claim outcome"
                if claim_code == "METERING_UNAVAILABLE"
                else "the durable store is unavailable"
            )
            raise ApiError(status, claim_code, claim_reason, retryable=True)
        if status != 200:
            raise ApiError(status, error_code_of(response) or "UNEXPECTED_STATUS",
                           _response_text(response)[:200], retryable=status >= 500)

        body = self._decode_json_object(response, what="claim response")
        state = body.get("status")
        if state == STATUS_NO_WORK:
            return ClaimResult(
                no_work=True,
                retry_after_seconds=self._clamp_poll(body.get("retry_after_seconds")),
            )
        if state != STATUS_CLAIMED:
            raise MalformedResponseError(f"claim response has an unknown status: {state!r}")

        job = body.get("job")
        if not isinstance(job, dict):
            raise MalformedResponseError("claim response has no job object")
        return ClaimResult(no_work=False, job=self._build_claimed_job(job))

    def _clamp_poll(self, value: Any) -> float:
        try:
            hint = float(value)
        except (TypeError, ValueError):
            hint = self._config.poll_interval_s
        if hint != hint or hint <= 0:
            hint = self._config.poll_interval_s
        return min(max(hint, 0.05), self._config.max_poll_interval_s)

    def _build_claimed_job(self, job: Dict[str, Any]) -> ClaimedJob:
        """Validate a claimed job + its lease, then build the live lease state.

        Everything the server sends is validated before it is trusted: the job
        id, the raw input, the lease proof, the timings, and both URLs.
        """
        job_id = _bounded_identifier(job.get("job_id"), what="job_id")

        mode = job.get("mode") or MODE_SINGLE
        if not isinstance(mode, str) or mode not in (MODE_SINGLE, MODE_INDEPENDENT, MODE_ORDERED):
            raise MalformedResponseError(f"claimed job has an unknown mode: {mode!r}")

        transactions: Tuple[BatchTransactionSpec, ...] = ()
        raw_input = job.get("raw_input")
        if mode == MODE_SINGLE:
            if not isinstance(raw_input, str) or not raw_input.strip():
                raise MalformedResponseError("claimed job has no usable raw_input")
        else:
            raw_items = job.get("transactions")
            if not isinstance(raw_items, list) or not raw_items:
                raise MalformedResponseError("claimed batch job has no transactions")
            parsed_transactions = []
            seen_ids: set = set()
            for position, item in enumerate(raw_items):
                if not isinstance(item, dict):
                    raise MalformedResponseError("claimed batch transaction is not an object")
                tx_id = item.get("transaction_id")
                if not isinstance(tx_id, str) or not TRANSACTION_ID_RE.match(tx_id):
                    raise MalformedResponseError("claimed batch transaction has an unusable id")
                if tx_id in seen_ids:
                    raise MalformedResponseError("claimed batch repeats a transaction id")
                seen_ids.add(tx_id)
                tx_input = item.get("input")
                if not isinstance(tx_input, str) or not tx_input.strip():
                    raise MalformedResponseError("claimed batch transaction has no input")
                batch_index = item.get("batch_index", position)
                if (
                    isinstance(batch_index, bool)
                    or not isinstance(batch_index, int)
                    or batch_index < 0
                ):
                    raise MalformedResponseError("claimed batch transaction has an unusable index")
                parsed_transactions.append(
                    BatchTransactionSpec(
                        transaction_id=tx_id, index=batch_index, input=tx_input
                    )
                )
            transactions = tuple(parsed_transactions)
            # Batch mode never uses raw_input; the first input keeps the field
            # non-optional without inventing transaction text.
            raw_input = transactions[0].input

        budget_raw = job.get("batch_budget_seconds")
        try:
            batch_budget_seconds = float(budget_raw) if budget_raw is not None else 0.0
        except (TypeError, ValueError):
            batch_budget_seconds = 0.0
        if batch_budget_seconds != batch_budget_seconds or batch_budget_seconds < 0:
            batch_budget_seconds = 0.0

        prior_state = job.get("prior_state")
        if not isinstance(prior_state, dict):
            prior_state = None

        transaction_result_url = job.get("transaction_result_url")
        if not isinstance(transaction_result_url, str) or not transaction_result_url.strip():
            transaction_result_url = None
        elif "{transaction_id}" not in transaction_result_url:
            # A template without the placeholder cannot address a transaction;
            # discard it and use the canonical derived path below.
            transaction_result_url = None

        request_id = job.get("request_id")
        if request_id is not None and not isinstance(request_id, str):
            raise MalformedResponseError("claimed job request_id must be a string when present")

        tenant_id = job.get("tenant_id")
        if tenant_id is not None:
            if not isinstance(tenant_id, str) or not TENANT_ID_RE.match(tenant_id):
                raise MalformedResponseError("claimed job tenant_id is not a bounded tenant identifier")

        lease = job.get("lease")
        if not isinstance(lease, dict):
            raise MalformedResponseError("claimed job has no lease object")

        owner = _bounded_identifier(lease.get("owner"), what="lease owner")
        generation = _generation(lease.get("generation"))
        lease_seconds = _positive_number(lease.get("lease_seconds"), what="lease_seconds")
        renew_every = _positive_number(lease.get("renew_every_seconds"), what="renew_every_seconds")
        if renew_every > lease_seconds:
            raise MalformedResponseError(
                "renew_every_seconds must not exceed lease_seconds "
                f"(got {renew_every} > {lease_seconds})"
            )

        renew_url = resolve_lease_endpoint(self._api_base_url, lease.get("renew_url"), job_id, RENEW_SUFFIX)
        result_url = resolve_lease_endpoint(self._api_base_url, lease.get("result_url"), job_id, RESULT_SUFFIX)

        state = LeaseState(
            LeaseProof(owner=owner, generation=generation),
            lease_seconds=lease_seconds,
            renew_every_seconds=renew_every,
            renew_url=renew_url,
            result_url=result_url,
            now=self._now,
        )
        return ClaimedJob(
            job_id=job_id,
            request_id=request_id if isinstance(request_id, str) and request_id else None,
            raw_input=raw_input,
            state=state,
            tenant_id=tenant_id,
            mode=mode,
            transactions=transactions,
            batch_budget_seconds=batch_budget_seconds,
            transaction_result_url=transaction_result_url,
            prior_state=prior_state,
        )

    # -- renewal ----------------------------------------------------------

    def renew_lease(self, state: LeaseState) -> None:
        """Renew ONE lease, proving owner + generation.

        Raises :class:`LeaseLost` on 409 (the fence refused us), and a
        :class:`MalformedResponseError` when the returned proof is not ours —
        a renewal we cannot verify is not evidence of ownership.
        """
        response = self._api_post(state.renew_url, {"lease": state.proof.to_wire()})
        status = int(response.status_code)
        if status == 409:
            raise LeaseLost(
                self._error_code(response) or CODE_LEASE_LOST
            )
        if status == 404:
            raise ApiError(404, self._error_code(response) or CODE_JOB_NOT_FOUND,
                           "no such job for this tenant", retryable=False)
        if status == 503:
            raise ApiError(503, self._error_code(response) or "ASYNC_UNAVAILABLE",
                           "the durable store is unavailable", retryable=True)
        if status != 200:
            raise ApiError(status, self._error_code(response) or "UNEXPECTED_STATUS",
                           _response_text(response)[:200], retryable=status >= 500)

        body = self._decode_json_object(response, what="renewal response")
        lease = body.get("lease")
        if not isinstance(lease, dict):
            raise MalformedResponseError("renewal response has no lease object")
        owner = lease.get("owner")
        generation = lease.get("generation")
        if owner != state.proof.owner or generation != state.proof.generation:
            raise MalformedResponseError(
                "renewal proof does not match this worker: "
                f"expected {state.proof.owner}/{state.proof.generation}, got {owner!r}/{generation!r}"
            )
        renewed_seconds = lease.get("lease_seconds")
        if renewed_seconds is not None:
            _positive_number(renewed_seconds, what="renewal lease_seconds")

    def _error_code(self, response: Any) -> str:
        return error_code_of(response)

    # -- heartbeat lifecycle ----------------------------------------------

    def start_heartbeat(self, state: LeaseState) -> LeaseHeartbeat:
        """Start renewing ``state`` on its own thread.

        The heartbeat gets its OWN stop event (per job) plus the worker-wide
        shutdown event, so finishing one job cannot stop the worker and stopping
        the worker still tears down an in-flight heartbeat.
        """
        heartbeat = LeaseHeartbeat(
            state=state,
            renew=lambda: self.renew_lease(state),
            stop_event=threading.Event(),
            tick_s=float(self._config.heartbeat_tick_s),
            now=self._now,
            shutdown_event=self._stop_event,
        )
        heartbeat.start()
        return heartbeat

    def stop_heartbeat(self, heartbeat: LeaseHeartbeat) -> bool:
        """Signal and join THIS job's heartbeat. True when it exited cleanly.

        Deliberately does NOT set the worker-wide shutdown event: this runs on
        every job boundary, and setting the shutdown signal there would end the
        poll loop after a single job. Shutdown never waits on a renewal either —
        the thread waits on an event, so it returns promptly even if a renewal is
        in flight or the network is black-holing packets.
        """
        heartbeat.request_stop()
        heartbeat.join(timeout=float(self._config.shutdown_timeout_s))
        return not heartbeat.is_alive()

    # -- bridge -----------------------------------------------------------

    def call_bridge(
        self,
        raw_input: str,
        prior_state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """POST the raw input to the LOCAL model bridge; return its FULL body.

        Nothing is parsed, extracted, repaired, or rewritten: the body is passed
        to the API verbatim so the server's shared parser sees exactly what the
        model produced. ``/interpret`` is tried first and ``/`` only when the
        bridge answers 404/405 (the existing fallback rule); a connection error
        short-circuits, because the paths share one host.
        """
        if not isinstance(raw_input, str) or not raw_input.strip():
            raise BridgeResponseError("refusing to bridge an empty input")

        # Direct model mode: when a loopback model endpoint is configured the
        # worker calls the model itself; otherwise the device bridge.
        text = build_contextual_input(raw_input, prior_state)
        if self._model_base_url is not None:
            return self.call_model(raw_input, prior_state=prior_state)

        connection_error: Optional[str] = None
        for path in self._bridge_paths:
            url = f"{self._bridge_base_url}{path}"
            try:
                response = self._post(
                    url,
                    {"text": text},
                    headers=self._bridge_headers(),
                    timeout=float(self._config.bridge_timeout_s),
                    session=self._bridge_session,
                )
            except TransportError as exc:
                connection_error = self._redact(str(exc))
                break  # same host — further paths cannot help

            status = int(response.status_code)
            if status == 200:
                return self._decode_bridge_body(response)
            if status in (404, 405):
                continue  # wrong mount point; try the next candidate path
            if status == 422:
                raise BridgeResponseError(
                    "the bridge rejected the request shape (422): "
                    + self._redact(_response_text(response))[:200]
                )
            if status == 503:
                raise BridgeUnavailableError(
                    "the bridge reports the model unavailable (503) on "
                    f"{path}: {self._redact(_response_text(response))[:200]}"
                )
            raise BridgeUnavailableError(
                f"bridge error {status} on {path}: {self._redact(_response_text(response))[:200]}"
            )

        raise BridgeUnavailableError(
            connection_error or f"no bridge route matched; tried {list(self._bridge_paths)}"
        )

    # -- direct model endpoint (the phone adapter) ------------------------

    def call_model(
        self,
        raw_input: str,
        prior_state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """POST the raw input to the phone's OpenAI-compatible llama-server.

        The model server runs on the same device as this worker, so the
        endpoint is loopback-only (validated by normalize_model_url); there is
        no inbound port, public endpoint, tunnel, or relay. The prompt is the
        byte-exact Phase-H Alpaca SFT prompt (build_model_prompt mirrors the
        shared contract; the test suite enforces byte-equality).

        Dialects:
          * "chat"       → POST /v1/chat/completions with the prompt as ONE user
                           message (the phone app's native endpoint, OpenAI-style);
          * "completion" → POST /v1/completions with the raw prompt, the exact
                           SFT framing the Phase-H adapter was trained on
                           (platrixa_prompt.py's prompt-fidelity contract).

        STREAMING: the request always asks for a non-streamed answer, but a
        model that streams anyway is handled by collecting EVERY ``data:``
        chunk until ``[DONE]`` and only then parsing — an incomplete stream
        (no ``[DONE]``) fails closed and is never submitted.

        Returns the device-bridge response BODY SHAPE so the submission path,
        the server's shared parser, and the deterministic kernel are unchanged:
        {"interpretation_text", "completion_status", "finish_reason", "model"}.
        No field is added, defaulted, or repaired here; a truncated or
        malformed candidate surfaces as BridgeResponseError and is discarded.
        """
        prompt = build_model_prompt(build_contextual_input(raw_input, prior_state))
        if not is_alpaca_prompt(prompt):
            # Cannot happen with the mirrored constants; fail closed anyway so
            # a future edit cannot silently substitute a different prompt.
            raise BridgeResponseError("the canonical Alpaca prompt guard failed")

        if self._model_dialect == MODEL_DIALECT_CHAT:
            url = f"{self._model_base_url}{CHAT_COMPLETIONS_PATH}"
            payload: Dict[str, Any] = {
                "model": self._model_id,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": MODEL_TEMPERATURE,
                "top_p": MODEL_TOP_P,
                "max_tokens": MODEL_MAX_NEW_TOKENS,
            }
        else:
            url = f"{self._model_base_url}{COMPLETIONS_PATH}"
            payload = {
                "model": self._model_id,
                "prompt": prompt,
                "stream": False,
                "temperature": MODEL_TEMPERATURE,
                "top_p": MODEL_TOP_P,
                "max_tokens": MODEL_MAX_NEW_TOKENS,
                "stop": list(MODEL_STOP_SEQUENCES),
            }

        attempts = 0
        while True:
            try:
                response = self._post(
                    url,
                    payload,
                    headers=self._model_headers(),
                    timeout=self._model_timeout_s,
                    session=self._model_session,
                )
            except TransportError as exc:
                raise BridgeUnavailableError(
                    f"model endpoint unreachable: {self._redact(str(exc))}"
                ) from exc
            status = int(response.status_code)

            if status == HTTP_429_RATE_LIMITED:
                # A rate limit is NOT a bad candidate: the lease is still held
                # and the same request may well succeed shortly. Wait (bounded,
                # lease-safe) and re-issue instead of burning the job.
                attempts += 1
                wait_s = self._rate_limit_wait_s(response, attempts)
                if attempts > self._rate_limit_max_retries:
                    raise ModelRateLimitError(
                        "model endpoint answered HTTP 429 and the retry budget is spent "
                        f"({attempts} attempt(s))",
                        retry_after_s=wait_s,
                        attempts=attempts,
                    )
                if not self._sleep_within_lease(wait_s):
                    raise ModelRateLimitError(
                        "model endpoint answered HTTP 429 and the retry wait does not "
                        "fit inside this lease's remaining safe window",
                        retry_after_s=wait_s,
                        attempts=attempts,
                    )
                logger.warning(
                    "model endpoint rate-limited (429); waiting %.1fs before attempt %d/%d",
                    wait_s, attempts + 1, self._rate_limit_max_retries + 1,
                )
                continue

            if status in HTTP_AUTH_REJECTED:
                raise ModelRequestRejected(
                    f"the model endpoint rejected the credential (HTTP {status})",
                    code=FAILURE_CODE_UNAUTHORIZED,
                    status_code=status,
                )
            if status in HTTP_REQUEST_REFUSED:
                raise ModelRequestRejected(
                    f"the model endpoint refused the request (HTTP {status})",
                    code=FAILURE_CODE_REQUEST_MALFORMED,
                    status_code=status,
                )
            if status != 200:
                # 5xx and anything else unexpected: infrastructure, retryable.
                raise BridgeUnavailableError(
                    f"model endpoint returned HTTP {status}: "
                    f"{self._redact(_response_text(response))[:200]}"
                )
            break

        text = _response_text(response)
        size = len(text.encode("utf-8", errors="replace"))
        if size > int(self._config.bridge_max_response_bytes):
            raise BridgeResponseError(
                f"model response is {size} bytes; the limit is "
                f"{self._config.bridge_max_response_bytes}"
            )

        content, finish_reason = self._parse_model_response(text)
        return {
            "interpretation_text": content,
            "completion_status": "TRUNCATED" if finish_reason == "length" else "COMPLETE",
            "finish_reason": finish_reason,
            "model": {
                # From CONFIGURATION only. The response body's own "model" field
                # is never read: a model server cannot name the provider that
                # served it, and it must never be able to edit this block.
                "provider": self._model_provider or PROVENANCE_UNKNOWN,
                "model": self._model_id,
                "dialect": self._model_dialect,
                "artifact_identity": PROVENANCE_UNKNOWN,
            },
        }

    def _parse_model_response(self, text: str) -> Tuple[str, Optional[str]]:
        """Extract (content, finish_reason) from a 200; fail closed on anything partial."""
        if _looks_like_sse(text):
            return self._collect_model_stream(text)
        try:
            body = json.loads(text)
        except ValueError as exc:
            raise BridgeResponseError(f"model response is not valid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise BridgeResponseError("model response is not a JSON object")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise BridgeResponseError(
                f"model response has no choices; keys={sorted(body.keys())}"
            )
        first = choices[0]
        if not isinstance(first, dict):
            raise BridgeResponseError("model response choice is not an object")
        content: Optional[str] = None
        message = first.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            content = message["content"]
        elif isinstance(first.get("text"), str):
            content = first["text"]
        if content is None or not content.strip():
            raise BridgeResponseError("model returned empty or missing completion text")
        finish = first.get("finish_reason")
        if not isinstance(finish, str) or not finish:
            raise BridgeResponseError(
                "model response has a missing, null, or empty finish_reason; "
                "completion cannot be established (fail closed)"
            )
        if finish not in ("stop", "length"):
            raise BridgeResponseError(
                f"model response has an unrecognized finish_reason {finish!r}; "
                "completion cannot be established (fail closed)"
            )
        return content, finish

    def _collect_model_stream(self, text: str) -> Tuple[str, Optional[str]]:
        """Collect streamed chunks; parse ONLY after [DONE]. Incomplete → fail closed."""
        pieces: List[str] = []
        finish_reason: Optional[str] = None
        saw_done = False
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if not data:
                continue
            if data == "[DONE]":
                saw_done = True
                continue
            try:
                chunk = json.loads(data)
            except ValueError as exc:
                raise BridgeResponseError(f"stream chunk is not valid JSON: {exc}") from exc
            if not isinstance(chunk, dict):
                raise BridgeResponseError("stream chunk is not a JSON object")
            choices = chunk.get("choices")
            if not isinstance(choices, list):
                continue  # e.g. a usage-only chunk contributes nothing
            for choice in choices:
                if not isinstance(choice, dict):
                    raise BridgeResponseError("stream choice is not an object")
                delta = choice.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                    pieces.append(delta["content"])
                if isinstance(choice.get("text"), str):
                    pieces.append(choice["text"])
                reason = choice.get("finish_reason")
                if isinstance(reason, str) and reason:
                    finish_reason = reason
        if not saw_done:
            raise BridgeResponseError(
                "model stream ended without [DONE]; the output is incomplete and "
                "will not be submitted"
            )
        content = "".join(pieces)
        if not content.strip():
            raise BridgeResponseError("streamed model output was empty")
        if finish_reason is None:
            raise BridgeResponseError(
                "model stream completed without a finish_reason; "
                "completion cannot be established (fail closed)"
            )
        if finish_reason not in ("stop", "length"):
            raise BridgeResponseError(
                f"model stream has an unrecognized finish_reason {finish_reason!r}; "
                "completion cannot be established (fail closed)"
            )
        return content, finish_reason

    def _decode_bridge_body(self, response: Any) -> Dict[str, Any]:
        """Fail closed on anything that is not a bounded JSON object."""
        text = _response_text(response)
        size = len(text.encode("utf-8", errors="replace"))
        if size > int(self._config.bridge_max_response_bytes):
            raise BridgeResponseError(
                f"bridge response is {size} bytes; the limit is {self._config.bridge_max_response_bytes}"
            )
        try:
            body = json.loads(text) if text.strip() else None
        except ValueError as exc:
            raise BridgeResponseError(f"bridge 200 response is not valid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise BridgeResponseError(
                f"bridge 200 response is not a JSON object (got {type(body).__name__})"
            )
        return body

    # -- submission -------------------------------------------------------

    def submit_result(
        self,
        job: ClaimedJob,
        bridge_body: Dict[str, Any],
        *,
        inference_latency_ms: Optional[int] = None,
    ) -> SubmitOutcome:
        """Submit the COMPLETE bridge body under this lease.

        The payload is ``{"lease": {...}, "bridge_body": {...}}`` exactly as the
        route documents. A 409 means the server fence refused the commit: the
        result is discarded and :class:`LeaseLost` is raised — never retried at
        the same generation.

        Stage 2 O2: the answer is a :class:`SubmitOutcome`, so a 200 that the
        server labelled as an idempotent replay is never reported as a fresh
        acceptance. An uninterpretable replay marker fails closed
        (:class:`MalformedResponseError`): the worker will not guess whether its
        own candidate became the authoritative result.
        """
        state = job.state
        if not isinstance(bridge_body, dict):
            raise BridgeResponseError("refusing to submit a non-object bridge body")

        state.ensure_held(self._now())

        payload: Dict[str, Any] = {"lease": state.proof.to_wire(), "bridge_body": bridge_body}
        if job.request_id:
            payload["request_id"] = job.request_id
        if inference_latency_ms is not None:
            payload["inference_latency_ms"] = max(0, int(inference_latency_ms))
        return self._submit_payload(state.result_url, payload, state)

    def _submit_payload(
        self, url: str, payload: Dict[str, Any], state: LeaseState
    ) -> SubmitOutcome:
        """POST one fenced submission and translate its transport outcome.

        Shared by the single-transaction result path, the independent batch
        submission and the ordered per-transaction submission, so all three
        interpret a 409/404/4xx/503 identically. A 409 always means the server
        fence refused us: the payload is discarded, never retried at the same
        generation.
        """
        encoded = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
        if len(encoded) > int(self._config.max_result_bytes):
            raise BridgeResponseError(
                f"refusing to submit a {len(encoded)}-byte result; the limit is {self._config.max_result_bytes}"
            )

        response = self._api_post(url, payload)
        status = int(response.status_code)
        if status == 409:
            code = error_code_of(response) or CODE_LEASE_LOST
            state.mark_lost(f"the server refused the submission at this owner/generation ({code})")
            raise LeaseLost(code)
        if status == 404:
            raise ApiError(404, error_code_of(response) or CODE_JOB_NOT_FOUND,
                           "no such job for this tenant", retryable=False)
        if status in (400, 413, 415, 422):
            # 400/413/415: the request shape was refused. 422: the deterministic
            # pipeline REFUSED the candidate and the server stored that terminal
            # envelope, so the job is finished — the candidate is discarded, not
            # retried, and the worker keeps serving other jobs.
            raise ApiError(status, rejection_code_of(response),
                           "the server rejected this submission; nothing was committed",
                           retryable=False)
        if status == 503:
            raise ApiError(503, error_code_of(response) or "SERVICE_UNAVAILABLE",
                           "the API could not validate the submission", retryable=True)
        if status != 200:
            raise ApiError(status, error_code_of(response) or "UNEXPECTED_STATUS",
                           _response_text(response)[:200], retryable=status >= 500)

        envelope = self._decode_json_object(response, what="result response")
        return SubmitOutcome(envelope, self._replay_flag(response))

    # -- batch submission --------------------------------------------------

    def submit_batch_results(
        self, job: ClaimedJob, results: list
    ) -> SubmitOutcome:
        """Submit an INDEPENDENT batch: every candidate in ONE fenced call.

        Each entry is ``{transaction_id, bridge_body}`` or, when this
        generation produced nothing usable for that transaction,
        ``{transaction_id, error: {code, message}}``. Transactions omitted from
        the list are DEFERRED by the server (budget exhausted), which is a
        partial outcome rather than a failure verdict.
        """
        state = job.state
        state.ensure_held(self._now())
        payload: Dict[str, Any] = {
            "lease": state.proof.to_wire(),
            "transactions": results,
        }
        if job.request_id:
            payload["request_id"] = job.request_id
        return self._submit_payload(state.result_url, payload, state)

    def submit_transaction_result(
        self,
        job: ClaimedJob,
        tx: BatchTransactionSpec,
        *,
        bridge_body: Optional[Dict[str, Any]] = None,
        error: Optional[Dict[str, str]] = None,
        deferred: bool = False,
    ) -> SubmitOutcome:
        """Submit ONE transaction of an ORDERED batch (lease-fenced).

        The response is either the next link's approved prior state
        (``next``) or the finalized batch envelope.
        """
        state = job.state
        state.ensure_held(self._now())
        payload: Dict[str, Any] = {"lease": state.proof.to_wire()}
        if bridge_body is not None:
            payload["bridge_body"] = bridge_body
        if error is not None:
            payload["error"] = error
        if deferred:
            payload["deferred"] = True
        if job.request_id:
            payload["request_id"] = job.request_id
        # The path is VALIDATED, not trusted verbatim: an absolute URL, a
        # query/fragment, traversal, a different job id or a wrong suffix is
        # refused by the same rule the renewal/result URLs already use, so a
        # hijacked claim cannot redirect this tenant's credential or candidate.
        suffix = f"/transactions/{tx.transaction_id}/result"
        candidate = (
            (job.transaction_result_url or "").replace(
                "{transaction_id}", tx.transaction_id
            )
            or f"/v1/worker/jobs/{job.job_id}{suffix}"
        )
        url = resolve_lease_endpoint(self._api_base_url, candidate, job.job_id, suffix)
        return self._submit_payload(url, payload, state)

    def release_claim(self, job: ClaimedJob, reason: str = "SLOT_BUSY") -> bool:
        """Return a claim to the queue because the DEVICE could not run it.

        Used only when the device-wide slot stayed busy: the server clears the
        lease and refunds the attempt, so a shared phone never fails a job
        another tenant's generation happened to be occupying.
        """
        state = job.state
        payload: Dict[str, Any] = {"lease": state.proof.to_wire(), "reason": reason}
        try:
            response = self._api_post(
                f"{self._api_base_url}/v1/worker/jobs/{job.job_id}/release", payload
            )
        except TransportError:
            return False
        if int(response.status_code) != 200:
            return False
        try:
            body = self._decode_json_object(response, what="release response")
        except MalformedResponseError:
            return False
        return bool(body.get("released"))

    # -- failure reporting ------------------------------------------------

    def failure_url(self, job: ClaimedJob) -> str:
        """The fenced failure-report URL for THIS job (derived, not trusted)."""
        return resolve_lease_endpoint(
            self._api_base_url,
            f"/v1/worker/jobs/{job.job_id}{FAILURE_SUFFIX}",
            job.job_id,
            FAILURE_SUFFIX,
        )

    def submit_failure(self, job: ClaimedJob, *, code: str, reason: str) -> Dict[str, Any]:
        """Tell the server this generation could NOT produce a submittable candidate.

        Why this exists: without it, a job whose model call failed stays in
        ``PROCESSING`` until its lease expires, and — once its attempt budget is
        spent — it can never be claimed again, so it stays there forever. The
        report moves the job to ``RETRY_WAIT`` (budget remaining) or ``FAILED``
        (terminal) using the server's OWN classification.

        It cannot make anything authoritative: no ``bridge_body``, no result,
        no kernel call, and the server write is fenced on owner + generation, so
        a superseded worker changes nothing. A refused report is never retried as
        this generation.

        Deliberately does NOT send a retryability flag: the server decides.
        """
        state = job.state
        state.ensure_held(self._now())

        payload: Dict[str, Any] = {
            "lease": state.proof.to_wire(),
            "error": {"code": code, "message": bounded_failure_message(reason)},
        }
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if len(encoded) > int(self._config.max_result_bytes):
            # Unreachable with a bounded message, but never send an oversized body.
            raise BridgeResponseError("refusing to submit an oversized failure report")

        response = self._api_post(self.failure_url(job), payload)
        status = int(response.status_code)
        if status == 409:
            code_sent = error_code_of(response) or CODE_LEASE_LOST
            state.mark_lost(f"the server refused the failure report at this owner/generation ({code_sent})")
            raise LeaseLost(code_sent)
        if status == 404:
            raise ApiError(404, error_code_of(response) or CODE_JOB_NOT_FOUND,
                           "no such job for this tenant", retryable=False)
        if status in (400, 413, 415, 422):
            raise ApiError(status, rejection_code_of(response),
                           "the server refused the failure report", retryable=False)
        if status == 503:
            raise ApiError(503, error_code_of(response) or "ASYNC_UNAVAILABLE",
                           "the durable store is unavailable", retryable=True)
        if status != 200:
            raise ApiError(status, error_code_of(response) or "UNEXPECTED_STATUS",
                           _response_text(response)[:200], retryable=status >= 500)

        body = self._decode_json_object(response, what="failure-report response")
        outcome = body.get("status")
        if outcome not in FAILURE_OUTCOMES:
            raise MalformedResponseError(
                f"failure-report response has an unknown status: {outcome!r}"
            )
        return body

    def _report_processing_failure(
        self, job: ClaimedJob, exc: BaseException, report: Dict[str, int]
    ) -> None:
        """Submit the failure report and account for it. Never raises.

        A reporting problem is itself a diagnostic event, not a reason to stop
        serving: the lease will expire and the job will be reclaimed, which is
        exactly the pre-existing recovery path. Nothing here can commit a result.
        """
        code, reason = classify_processing_failure(exc)
        logger.warning(
            "job %s: no submittable candidate (%s: %s); nothing submitted",
            job.job_id, code, reason,
        )
        try:
            outcome = self.submit_failure(job, code=code, reason=reason)
        except LeaseLost as lost:
            report["lease_lost"] += 1
            logger.info("job %s: lease lost before the failure report (%s)", job.job_id, lost)
            return
        except WorkerError as report_exc:
            report["failure_report_failures"] += 1
            logger.warning(
                "job %s: failure report was not stored (%s); the lease will expire and the job will be reclaimed",
                job.job_id, type(report_exc).__name__,
            )
            return
        report["failures_reported"] += 1
        logger.info(
            "job %s: failure reported (%s → server status %s)",
            job.job_id, code, outcome.get("status"),
        )

    def _replay_flag(self, response: Any) -> bool:
        """Read the server's replay marker. Absent means "not replayed".

        The result route sets ``Idempotent-Replayed: true`` on exactly the two
        paths that return a previously committed envelope, and sets the header
        to nothing on a fresh commit (inference_api.py:757-763 and 900-912), so
        "absent" is the route's statement that this response was not a replay.
        Any OTHER value is undefined by the contract and is refused rather than
        guessed at.
        """
        headers = getattr(response, "headers", None) or {}
        raw = headers.get(REPLAY_HEADER)
        if raw is None:
            # requests' headers mapping is case-insensitive, but a test double's
            # plain dict is not: look up the canonical spelling as a fallback.
            for key, value in dict(headers).items():
                if str(key).lower() == REPLAY_HEADER.lower():
                    raw = value
                    break
        if raw is None:
            return False
        text = str(raw).strip().lower()
        if text == "true":
            return True
        if text == "false":
            return False
        raise MalformedResponseError(
            f"the server sent an unusable {REPLAY_HEADER} marker: {raw!r}"
        )

    # -- orchestration ----------------------------------------------------

    def process_job(self, job: ClaimedJob) -> SubmitOutcome:
        """Bridge, then submit, while the heartbeat keeps the lease alive.

        On ANY exit path the heartbeat is stopped and joined, so no renewal
        thread outlives the job it was serving. A batch job is handed to
        :meth:`process_batch`, which keeps the SAME lease/heartbeat/slot
        discipline and processes its transactions strictly sequentially.
        """
        # Check BEFORE spending model time: a lease already known lost is not
        # worth a bridge call. (The server fence, not this check, is authority.)
        job.state.ensure_held(self._now())
        heartbeat = self.start_heartbeat(job.state)
        # Expose the live lease to the model path so a Retry-After wait can be
        # refused when it would outlive this lease's confirmed deadline.
        self._active_lease = job.state
        slot_token = None
        try:
            # Device-wide limiter (M8). Acquiring AFTER the claim is deliberate:
            # the slot is held only for the model call, never across polling, so
            # an idle instance cannot occupy capacity it is not using.
            # If the phone is already at its proven concurrency, we do NOT wait
            # for the lease to expire: a retryable failure is reported through
            # the normal fenced failure path, so the job goes to RETRY_WAIT with
            # its capacity held and no job is ever lost.
            if self._slot_limiter is not None:
                # The worker id is the queue label: it is what the operator sees
                # in `platrixa_slot_limiter.py status`, and it is NEVER an
                # authorization input (the tenant always comes from the key).
                slot_token = self._slot_limiter.acquire(
                    self._slot_wait_s, tenant=self._worker_id
                )
                if slot_token is None:
                    raise SlotUnavailableError(
                        "device inference slot unavailable within the wait budget; "
                        "generation not started"
                    )
            if job.is_batch:
                return self._process_batch_locked(job, deadline=self._batch_deadline(job))
            model_started = time.perf_counter()
            self._last_job_latency_ms = None
            bridge_body = self.call_bridge(job.raw_input)
            self._last_job_latency_ms = max(0, int((time.perf_counter() - model_started) * 1000))
            # S3: the model phase is over; the submission phase is observable on
            # its own so "slow model" and "slow API" are distinguishable.
            self.set_state(STATE_REPORTING, detail=f"job {job.job_id}")
            return self.submit_result(
                job, bridge_body, inference_latency_ms=self._last_job_latency_ms
            )
        finally:
            if slot_token is not None and self._slot_limiter is not None:
                try:
                    self._slot_limiter.release(slot_token)
                except Exception:
                    logger.warning("slot release failed; the limiter will recover it")
            self._active_lease = None
            self.stop_heartbeat(heartbeat)

    # -- batch execution ---------------------------------------------------

    def _batch_deadline(self, job: ClaimedJob) -> Optional[float]:
        """The wall-clock budget for this batch, or None when unbounded.

        The server owns the bound (``batch_budget_seconds``); a device never
        invents one. The deadline uses the worker's injected monotonic clock,
        the same clock lease timing uses.
        """
        budget = float(job.batch_budget_seconds or 0.0)
        if budget <= 0:
            return None
        return self._now() + budget

    def _batch_budget_spent(self, deadline: Optional[float]) -> bool:
        return deadline is not None and self._now() >= deadline

    def _process_batch_locked(
        self, job: ClaimedJob, *, deadline: Optional[float]
    ) -> SubmitOutcome:
        """Run the batch's transactions SEQUENTIALLY under the held slot.

        Transactions inside a job are never parallelised: an ordered sequence
        must be applied in order, and even an independent batch is one unit of
        device work. The device-wide slot was already acquired by
        :meth:`process_job`, so exactly one generation runs at a time per slot.
        """
        if job.mode == MODE_ORDERED:
            return self._process_ordered_batch(job, deadline)
        return self._process_independent_batch(job, deadline)

    def _process_independent_batch(
        self, job: ClaimedJob, deadline: Optional[float]
    ) -> SubmitOutcome:
        """Generate every transaction independently, then submit once.

        A generation that fails for ONE transaction is reported for THAT
        transaction only, so the others keep their real outcomes. When the
        budget runs out the untouched remainder is simply not submitted and the
        server records it as DEFERRED — never as a failure.
        """
        results: list = []
        for tx in job.transactions:
            if self._batch_budget_spent(deadline):
                logger.info(
                    "job %s: batch budget exhausted after %d transaction(s); "
                    "remaining transactions are deferred",
                    job.job_id, len(results),
                )
                break
            self.set_state(
                STATE_PROCESSING, detail=f"job {job.job_id} tx {tx.transaction_id}"
            )
            try:
                body = self.call_bridge(tx.input)
            except (BridgeUnavailableError, BridgeResponseError) as exc:
                code, reason = classify_processing_failure(exc)
                logger.warning(
                    "job %s: transaction %s produced no candidate (%s); "
                    "other transactions are unaffected",
                    job.job_id, tx.transaction_id, code,
                )
                results.append(
                    {
                        "transaction_id": tx.transaction_id,
                        "error": {
                            "code": code,
                            "message": bounded_failure_message(reason),
                        },
                    }
                )
                continue
            results.append(
                {"transaction_id": tx.transaction_id, "bridge_body": body}
            )
        self.set_state(
            STATE_REPORTING,
            detail=f"job {job.job_id} ({len(results)} transaction(s))",
        )
        return self.submit_batch_results(job, results)

    def _process_ordered_batch(
        self, job: ClaimedJob, deadline: Optional[float]
    ) -> SubmitOutcome:
        """Submit an ordered sequence link by link, using only APPROVED state.

        Each answer carries the previous transaction's kernel-approved state and
        hash, which becomes the next prompt's context. When a link is not
        VERIFIED the server halts the chain itself and returns the finalized
        batch envelope, so this loop never decides that a later transaction may
        proceed on an unapproved state.
        """
        prior_state = job.prior_state
        outcome: Optional[SubmitOutcome] = None
        for tx in job.transactions:
            if self._batch_budget_spent(deadline):
                logger.info(
                    "job %s: batch budget exhausted before transaction %s; "
                    "the remainder is deferred",
                    job.job_id, tx.transaction_id,
                )
                return self.submit_transaction_result(job, tx, deferred=True)
            self.set_state(
                STATE_PROCESSING, detail=f"job {job.job_id} tx {tx.transaction_id}"
            )
            try:
                body = self.call_bridge(tx.input, prior_state=prior_state)
            except (BridgeUnavailableError, BridgeResponseError) as exc:
                code, reason = classify_processing_failure(exc)
                logger.warning(
                    "job %s: transaction %s produced no candidate (%s); "
                    "the ordered chain cannot continue",
                    job.job_id, tx.transaction_id, code,
                )
                return self.submit_transaction_result(
                    job,
                    tx,
                    error={"code": code, "message": bounded_failure_message(reason)},
                )
            self.set_state(
                STATE_REPORTING, detail=f"job {job.job_id} tx {tx.transaction_id}"
            )
            outcome = self.submit_transaction_result(job, tx, bridge_body=body)
            nxt = outcome.get("next")
            if not isinstance(nxt, dict):
                # The server finalized the batch (complete, halted, or deferred).
                return outcome
            next_prior = nxt.get("prior_state")
            prior_state = next_prior if isinstance(next_prior, dict) else None
            job.prior_state = prior_state
        if outcome is not None:
            return outcome
        # Unreachable with a non-empty claimed transaction list; refuse to
        # invent an outcome rather than report one.
        raise MalformedResponseError("ordered batch had no transaction to submit")

    def run_forever(
        self,
        *,
        max_polls: Optional[int] = None,
        on_result: Optional[Callable[[ClaimedJob, Dict[str, Any]], None]] = None,
    ) -> int:
        """Bounded poll loop: claim → process → repeat, with backoff.

        Never spins: NO_WORK honours the server's pacing hint (clamped), and a
        transport failure backs off exponentially up to ``max_backoff_s``.

        Returns the number of FRESH acceptances (Stage 2 O2). A replayed result
        is counted separately in :attr:`last_run_stats` and never added here, so
        "N jobs accepted" cannot silently mean "N candidates committed".
        """
        completed = 0
        replayed = 0
        polls = 0
        # Fresh counters, assigned BEFORE the loop so an abnormal exit still
        # reports exactly how far the run got. Mutated in place.
        report = self._last_run_report = {key: 0 for key in RUN_REPORT_KEYS}
        backoff = float(self._config.poll_interval_s)
        self._started_at = time.time()
        self.set_state(STATE_STARTING)
        self._report_status(reset_inference=True)
        while not self._stop_event.is_set():
            if max_polls is not None and polls >= max_polls:
                break
            self._touch_liveness()
            # S1 readiness gate: NEVER claim while the local model cannot serve.
            # Checking before the claim is what keeps an offline model from
            # burning a job's retry budget: no claim, so no attempt is spent
            # server-side. The probe is fresh on every iteration, so a model
            # that recovered is picked up on the next poll.
            if self._model_base_url is not None:
                readiness = self.model_ready()
                if not readiness.ready:
                    report["readiness_waits"] += 1
                    self.set_state(
                        STATE_WAITING_FOR_MODEL,
                        detail=f"{readiness.reason} (wait {report['readiness_waits']})",
                    )
                    logger.warning(
                        "model not ready (%s); no job claimed (wait %d)",
                        readiness.reason, report["readiness_waits"],
                    )
                    self._report_status(
                        model_ready=False,
                        model_reason=readiness.reason,
                        model_ids=readiness.model_ids,
                    )
                    # A bounded run (--once / --max-polls) must terminate even
                    # when the model never becomes ready; a continuous run keeps
                    # waiting, which is what a supervised service wants.
                    if max_polls is not None and report["readiness_waits"] >= max_polls:
                        break
                    # Stay in WAITING_FOR_MODEL while sleeping: a model wait is
                    # not the same condition as queue/claim backoff.
                    self._sleep(float(self._config.poll_interval_s))
                    continue
            self.set_state(STATE_READY)
            readiness = self._last_readiness
            self._report_status(
                model_ready=True if readiness is not None and readiness.probe_configured else None,
                model_reason=readiness.reason if readiness is not None else "local bridge mode",
                model_ids=readiness.model_ids if readiness is not None else (),
            )
            polls += 1
            report["claims"] += 1
            try:
                claim = self.claim()
            except ApiError as exc:
                # Either way the attempt produced NO claim outcome, so it is
                # counted exactly once — including a FATAL (non-retryable)
                # rejection, whose final report must read "every claim attempt
                # failed" instead of the false "NO_WORK only" a zero-claimed run
                # would otherwise print (P4, 2026-10-25). Fail-fast is
                # unchanged: a fatal error still leaves the loop immediately.
                report["claim_failures"] += 1
                if not exc.retryable:
                    # S3: a fatal rejection is terminal and must be observable
                    # both in the status file and in the log.
                    self._last_failure_category = exc.code
                    self.set_state(STATE_FAILED, detail=f"fatal claim error: {exc.code}")
                    raise
                logger.warning("claim attempt %d failed (retryable): %s", report["claims"], exc)
                self.set_state(STATE_BACKING_OFF, detail="claim retry")
                self._sleep(backoff)
                backoff = min(backoff * 2, float(self._config.max_backoff_s))
                continue
            except TransportError as exc:
                report["claim_failures"] += 1
                logger.warning("claim attempt %d transport failure: %s", report["claims"], exc)
                self.set_state(STATE_BACKING_OFF, detail="claim transport failure")
                self._sleep(backoff)
                backoff = min(backoff * 2, float(self._config.max_backoff_s))
                continue

            backoff = float(self._config.poll_interval_s)
            if claim.no_work or claim.job is None:
                # Logged at INFO: an idle queue is normal, but it must be
                # OBSERVABLE. Without this line a NO_WORK run and a run whose
                # every claim was refused produce byte-identical output.
                report["no_work"] += 1
                logger.info(
                    "claim %d: NO_WORK (no runnable job for this tenant); next poll in %.2fs",
                    report["claims"], claim.retry_after_seconds,
                )
                self.set_state(STATE_BACKING_OFF, detail="idle queue")
                self._sleep(claim.retry_after_seconds)
                continue

            job = claim.job
            report["claimed"] += 1
            # S3: claim and completion are recorded separately so an operator can
            # tell "claimed but never finished" from "just finished".
            self._last_claim_at = time.time()
            self._last_claim_job_id = job.job_id
            self.set_state(STATE_PROCESSING, detail=f"job {job.job_id}")
            try:
                envelope = self.process_job(job)
            except LeaseLost as exc:
                # Expected under contention: the job will be reclaimed by
                # whoever holds the lease now. Nothing was committed here.
                report["lease_lost"] += 1
                self._last_failure_category = "LEASE_LOST"
                logger.info("job %s: lease lost, discarding candidate (%s)", job.job_id, exc)
                continue
            except SlotUnavailableError as exc:
                # A busy phone is NOT a bad job: hand the claim back so its
                # attempt budget is refunded and another worker can take it.
                report["slot_waits"] += 1
                self._last_failure_category = "SLOT_BUSY"
                logger.info(
                    "job %s: device inference slot busy; claim released (%s)",
                    job.job_id, exc,
                )
                if not self.release_claim(job):
                    logger.warning(
                        "job %s: the claim could not be released; its lease will expire and "
                        "the queue will reclaim it",
                        job.job_id,
                    )
                continue
            except (BridgeUnavailableError, BridgeResponseError) as exc:
                # Fail closed: an unavailable model, a rate limit that outlived
                # its budget, and a malformed/oversized/truncated candidate are
                # ALL never submitted. The difference is what happens next: the
                # failure is now REPORTED, so the server moves the job to
                # RETRY_WAIT (budget left) or FAILED instead of leaving it in
                # PROCESSING until the lease lapses.
                report["bridge_failures"] += 1
                self._last_failure_category = classify_processing_failure(exc)[0]
                self._report_processing_failure(job, exc, report)
                self._last_inference_ok = False
                self._inference_state = "unavailable"
                self._last_error_code = self._last_failure_category
                self._last_latency_ms = self._last_job_latency_ms
                self._report_status(
                    model_ready=False,
                    model_reason=self._last_failure_category or "inference failed",
                    model_ids=(),
                    inference_performed=True,
                )
                continue
            except ApiError as exc:
                # A SUBMISSION-stage rejection is the server's decision about this
                # one job. A terminal (non-retryable) 4xx refusal means the
                # candidate was processed and refused — the job is finished, so it
                # is counted as rejected. A retryable 5xx (e.g. 503) means the
                # server could not validate the submission and the commit outcome
                # is not established: that is ambiguous (unknown), never a
                # terminal rejection. Neither is a reason to stop serving; only the
                # CLAIM stage treats a non-retryable ApiError as fatal.
                self._last_failure_category = exc.code
                if exc.retryable:
                    report["unknown"] += 1
                    logger.warning(
                        "job %s: submission outcome UNKNOWN (retryable server error); "
                        "not counted as rejected (%s)", job.job_id, exc,
                    )
                else:
                    report["rejected"] += 1
                    logger.warning("job %s: submission rejected by the server (%s)", job.job_id, exc)
                continue
            except TransportError as exc:
                # Stage 2 O2: the submission may or may not have reached the
                # server. The outcome is UNKNOWN, so this is neither an
                # acceptance nor a rejection — it is not counted. The server is
                # idempotent on a committed result, so if the commit did land the
                # job is COMPLETED and any later observation replays it; if it
                # did not, the lease expires and the job is reclaimed. Nothing
                # is inferred from the silence.
                self._last_failure_category = "TRANSPORT_ERROR"
                logger.warning(
                    "job %s: submission outcome UNKNOWN (transport failure); "
                    "not counted as accepted (%s)", job.job_id, exc,
                )
                report["unknown"] += 1
                continue
            except MalformedResponseError as exc:
                # A 200 we cannot interpret (bad envelope or undefined replay
                # marker) is not evidence of acceptance either. The candidate is
                # never resubmitted at this generation.
                report["unknown"] += 1
                self._last_failure_category = "MALFORMED_RESPONSE"
                logger.warning(
                    "job %s: submission response unusable; outcome not claimed (%s)",
                    job.job_id, exc,
                )
                continue

            # The server decides; this only reports what it said.
            if envelope.replayed:
                replayed += 1
                report["replayed"] += 1
                self._last_run_stats = {"accepted": completed, "replayed": replayed}
                logger.info(
                    "job %s: result REPLAYED (an authoritative result already existed; "
                    "this candidate was not committed)", job.job_id,
                )
            else:
                completed += 1
                report["accepted"] += 1
                self._last_completed_job_id = job.job_id
                self._last_completed_at = time.time()
                self._last_run_stats = {"accepted": completed, "replayed": replayed}
                logger.info("job %s: result ACCEPTED (fresh fenced commit)", job.job_id)
            self._last_inference_ok = True
            self._inference_state = "verified" if not envelope.replayed else "replayed"
            self._last_error_code = None
            self._last_latency_ms = self._last_job_latency_ms
            self._report_status(inference_performed=True)
            # Record the confirmed submission outcome BEFORE invoking the callback:
            # if the callback raises after the server accepted the result, the
            # committed-result statistics must already reflect the server's
            # decision (P-C). The callback's exception still propagates.
            if on_result is not None:
                on_result(job, envelope)
        self._last_run_stats = {"accepted": completed, "replayed": replayed}
        self.set_state(STATE_STOPPED)
        self._report_status()
        return completed

    def stop(self) -> None:
        """Ask the poll loop and any in-flight heartbeat to exit.

        This is the ONLY place the worker-wide shutdown signal is set, so it
        always means "the operator wants this worker to stop" and never "a job
        finished". The state transition makes the shutdown observable (S3).
        """
        self._stop_event.set()
        self.set_state(STATE_STOPPED, detail="stop requested")

    # -- helpers ----------------------------------------------------------

    def _decode_json_object(self, response: Any, *, what: str) -> Dict[str, Any]:
        try:
            body = response.json()
        except Exception as exc:
            raise MalformedResponseError(f"{what} is not valid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise MalformedResponseError(f"{what} is not a JSON object")
        return body


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _read_key_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def default_worker_id() -> str:
    """A bounded, device-local lease-owner label (never an authorization input)."""
    raw = re.sub(r"[^A-Za-z0-9._-]", "-", (os.uname().nodename if hasattr(os, "uname") else "device"))
    raw = raw.strip("-")[:96] or "device"
    return f"{raw}-{secrets.token_hex(3)}"


def build_config(args: argparse.Namespace) -> WorkerConfig:
    api_key = (args.api_key or "").strip()
    if not api_key and args.api_key_file:
        api_key = _read_key_file(args.api_key_file)
    if not api_key:
        api_key = (os.environ.get(API_KEY_ENV, "") or "").strip()
    model_key = (args.model_key or "").strip()
    if not model_key and args.model_key_file:
        model_key = _read_key_file(args.model_key_file)
    if not model_key:
        model_key = (os.environ.get(MODEL_KEY_ENV, "") or "").strip()
    raw_model_timeout = (os.environ.get(MODEL_TIMEOUT_ENV, "") or "").strip()
    if args.model_timeout is not None:
        model_timeout_s = float(args.model_timeout)
    elif raw_model_timeout:
        try:
            model_timeout_s = float(raw_model_timeout)
        except ValueError as exc:
            raise WorkerConfigError(
                f"{MODEL_TIMEOUT_ENV} must be a number, got {raw_model_timeout!r}"
            ) from exc
    else:
        model_timeout_s = DEFAULT_MODEL_TIMEOUT_S
    rate_limit_max_retries = _int_option(
        args.rate_limit_max_retries, RATE_LIMIT_MAX_RETRIES_ENV, 2
    )
    rate_limit_max_wait_s = _float_option(
        args.rate_limit_max_wait, RATE_LIMIT_MAX_WAIT_ENV, 60.0
    )
    return WorkerConfig(
        api_base_url=args.api_base_url or os.environ.get(API_BASE_URL_ENV, ""),
        api_key=api_key,
        worker_id=args.worker_id or os.environ.get(WORKER_ID_ENV, "") or default_worker_id(),
        bridge_url=args.bridge_url or os.environ.get(BRIDGE_URL_ENV, "") or DEFAULT_BRIDGE_URL,
        bridge_key=args.bridge_key or os.environ.get(BRIDGE_KEY_ENV, "") or None,
        bridge_timeout_s=args.bridge_timeout,
        model_url=args.model_url or os.environ.get(MODEL_URL_ENV, "") or None,
        model_id=args.model_id or os.environ.get(MODEL_ID_ENV, "") or DEFAULT_MODEL_ID,
        model_key=model_key or None,
        model_timeout_s=model_timeout_s,
        model_dialect=args.model_dialect or os.environ.get(MODEL_DIALECT_ENV, "") or MODEL_DIALECT_CHAT,
        model_provider=args.model_provider or os.environ.get(MODEL_PROVIDER_ENV, "") or None,
        rate_limit_max_retries=rate_limit_max_retries,
        rate_limit_max_wait_s=rate_limit_max_wait_s,
        # getattr: build_config is also used by tests/harnesses that construct a
        # Namespace before the S3 flag existed.
        status_file=getattr(args, "status_file", None) or os.environ.get(STATUS_FILE_ENV, "") or None,
        status_reporting=bool(getattr(args, "report_worker_status", False))
        or _bool_option(STATUS_REPORTING_ENV),
    )


def _bool_option(env_name: str) -> bool:
    raw = (os.environ.get(env_name, "") or "").strip().lower()
    if not raw:
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise WorkerConfigError(f"{env_name} must be a boolean (true/false)")


def _int_option(explicit: Optional[int], env_name: str, default: int) -> int:
    """CLI value, else env value, else default — with a fail-fast parse."""
    if explicit is not None:
        return int(explicit)
    raw = (os.environ.get(env_name, "") or "").strip()
    if not raw:
        return int(default)
    try:
        return int(raw)
    except ValueError as exc:
        raise WorkerConfigError(f"{env_name} must be an integer, got {raw[:20]!r}") from exc


def _float_option(explicit: Optional[float], env_name: str, default: float) -> float:
    if explicit is not None:
        return float(explicit)
    raw = (os.environ.get(env_name, "") or "").strip()
    if not raw:
        return float(default)
    try:
        return float(raw)
    except ValueError as exc:
        raise WorkerConfigError(f"{env_name} must be a number, got {raw[:20]!r}") from exc


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Platrixa outbound inference worker (Stage 2). Makes only outbound requests: "
                    "HTTPS to the API and loopback HTTP to the local model bridge.",
    )
    parser.add_argument("--api-base-url", default=None,
                        help=f"hosted API origin, https (or loopback http); env {API_BASE_URL_ENV}")
    parser.add_argument("--api-key", default=None,
                        help=f"tenant API key; env {API_KEY_ENV} (never logged)")
    parser.add_argument("--api-key-file", default=None, help="file containing the API key")
    parser.add_argument("--worker-id", default=None,
                        help=f"bounded lease-owner label; env {WORKER_ID_ENV}")
    parser.add_argument("--bridge-url", default=None,
                        help=f"loopback model bridge; env {BRIDGE_URL_ENV} (default {DEFAULT_BRIDGE_URL})")
    parser.add_argument("--bridge-key", default=None,
                        help=f"optional device bridge key; env {BRIDGE_KEY_ENV}")
    parser.add_argument("--bridge-timeout", type=float, default=120.0,
                        help="seconds to wait for the device model (default 120)")
    parser.add_argument("--model-url", default=None,
                        help=f"direct loopback llama-server root, e.g. http://127.0.0.1:11434; "
                             f"env {MODEL_URL_ENV} (unset = use the device bridge)")
    parser.add_argument("--model-id", default=None,
                        help=f"model id sent to the endpoint; env {MODEL_ID_ENV} "
                             f"(default {DEFAULT_MODEL_ID}); 'auto' resolves it from "
                             f"GET {MODEL_LIST_PATH} before claiming")
    parser.add_argument("--model-key", default=None,
                        help=f"optional bearer key for the model endpoint; env {MODEL_KEY_ENV}")
    parser.add_argument("--model-key-file", default=None, help="file containing the model key")
    parser.add_argument("--model-timeout", type=float, default=None,
                        help=f"seconds to wait for the model; env {MODEL_TIMEOUT_ENV} "
                             f"(default {DEFAULT_MODEL_TIMEOUT_S})")
    parser.add_argument("--model-dialect", default=None, choices=list(MODEL_DIALECTS),
                        help=f"chat = /v1/chat/completions (default), completion = /v1/completions "
                             f"(exact SFT framing); env {MODEL_DIALECT_ENV}")
    parser.add_argument("--model-provider", default=None,
                        help="provider identity recorded for THIS backend (e.g. android-llama-server); "
                             "'unknown' keeps it PROVENANCE_UNKNOWN; "
                             f"env {MODEL_PROVIDER_ENV}")
    parser.add_argument("--rate-limit-max-retries", type=int, default=None,
                        help="extra attempts after an HTTP 429 (0 disables waiting); "
                             f"env {RATE_LIMIT_MAX_RETRIES_ENV} (default 2)")
    parser.add_argument("--rate-limit-max-wait", type=float, default=None,
                        help="ceiling in seconds for any 429 wait, including a Retry-After hint; "
                             f"env {RATE_LIMIT_MAX_WAIT_ENV} (default 60)")
    parser.add_argument("--once", action="store_true", help="claim and process at most one job, then exit")
    parser.add_argument("--max-polls", type=int, default=None, help="stop after this many claim attempts")
    parser.add_argument("--status-file", default=None,
                        help="write a secret-free JSON health snapshot here after every state change; "
                             f"env {STATUS_FILE_ENV}")
    parser.add_argument("--report-worker-status", action="store_true",
                        help="report model readiness and inference outcome to the API; "
                             f"env {STATUS_REPORTING_ENV} (shared multi-tenant runner)")
    parser.add_argument("--print-status", action="store_true",
                        help="print the JSON at --status-file and exit (no network, no worker)")
    parser.add_argument("--slot-dir", default=os.environ.get("PLATRIXA_SLOT_DIR", ""),
                        help="device-wide concurrency limiter directory shared by every "
                             "worker instance on this phone (env PLATRIXA_SLOT_DIR); "
                             "unset = no device-wide limit")
    parser.add_argument("--slot-max", type=int,
                        default=int(os.environ.get("PLATRIXA_SLOT_MAX", "1") or "1"),
                        help="maximum concurrent generations on this device (env PLATRIXA_SLOT_MAX; "
                             "default 1 — raise only after an on-device benchmark proves it safe)")
    parser.add_argument("--slot-wait", type=float,
                        default=float(os.environ.get("PLATRIXA_SLOT_WAIT_S", "5") or "5"),
                        help="seconds to wait for a slot before reporting a retryable failure "
                             "(env PLATRIXA_SLOT_WAIT_S)")
    parser.add_argument("--verbose", action="store_true", help="log at INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # S3: local status reader. Deliberately BEFORE config validation: an operator
    # asking "what is this worker doing?" must not need a key or a reachable API.
    if args.print_status:
        status_path = args.status_file or os.environ.get(STATUS_FILE_ENV, "")
        if not status_path:
            print(
                "worker configuration error: --print-status requires --status-file "
                f"or {STATUS_FILE_ENV}",
                file=sys.stderr,
            )
            return 2
        try:
            with open(status_path, "r", encoding="utf-8") as handle:
                snapshot = json.load(handle)
        except (OSError, ValueError) as exc:
            print(f"worker status unavailable: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(snapshot, indent=2, sort_keys=True))
        return 0

    try:
        config = build_config(args)
        worker = OutboundInferenceWorker(config)
        # Device-wide concurrency limiter (M8). Off unless a slot directory is
        # configured, so an unconfigured worker behaves exactly as before.
        slot_dir = (getattr(args, "slot_dir", "") or "").strip()
        if slot_dir:
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                from platrixa_slot_limiter import SlotLimiter as _SlotLimiter

                max_slots = int(getattr(args, "slot_max", 1) or 1)
                if max_slots < 1:
                    raise WorkerConfigError("--slot-max must be >= 1")
                worker._slot_limiter = _SlotLimiter(slot_dir, max_slots)
                worker._slot_wait_s = max(0.0, float(getattr(args, "slot_wait", 5.0) or 0.0))
            except WorkerConfigError:
                raise
            except Exception as exc:
                raise WorkerConfigError(
                    f"device slot limiter unavailable at {slot_dir}: {exc}"
                ) from exc
        # `--model-id auto`: ask the endpoint what it loaded, before claiming
        # anything. Unreachable/ambiguous → configuration error (exit 2).
        if worker.needs_model_discovery():
            worker.preflight_model_endpoint()
    except (WorkerConfigError, UnsafeEndpointError) as exc:
        # Configuration failures are the operator's problem: say exactly what
        # is wrong and exit non-zero without touching the network.
        print(f"worker configuration error: {exc}", file=sys.stderr)
        return 2

    max_polls = 1 if args.once else args.max_polls
    try:
        completed = worker.run_forever(max_polls=max_polls)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        worker.stop()
        print("interrupted; stopped cleanly", file=sys.stderr)
        return 130
    except ApiError as exc:
        # P4 (2026-10-25): a FATAL claim rejection (non-retryable ApiError —
        # HTTP 401/403, a 4xx body, ...) used to escape main() entirely: a raw
        # traceback, no run report, and Python's generic exit 1. Fail-fast is
        # unchanged — the run still stops immediately and exits non-zero — but
        # the operator now gets the final run report plus ONE bounded,
        # secret-free reason line (no traceback, no headers, no key, no body).
        # Retryable failures never reach here: run_forever absorbs them and
        # keeps backing off until the poll budget runs out.
        print(fatal_claim_message(exc), file=sys.stderr)
        print(f"  run report: {format_run_report(worker.last_run_report)}")
        return EXIT_FATAL_CLAIM
    print(f"worker stopped; {completed} job(s) submitted and accepted")
    # The count alone cannot say WHY it is zero: an idle queue, a run whose
    # claims were all refused, and a run that could not commit all print the
    # line above. This second line is what distinguishes them.
    print(f"  run report: {format_run_report(worker.last_run_report)}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    sys.exit(main())
