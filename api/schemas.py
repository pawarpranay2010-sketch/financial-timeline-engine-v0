"""Stage 2 — Pydantic request/response schemas."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

class AnalyzeRequest(BaseModel):
    """Run the Agentic RAG pipeline for a company goal."""

    ticker: str = Field(..., min_length=1, max_length=20, examples=["AAPL"])
    goal: str = Field(
        ...,
        min_length=3,
        max_length=1000,
        examples=["Analyze AAPL's FY2024 revenue and net income"],
    )
    max_iterations: int = Field(default=3, ge=1, le=5)


class TickerRequest(BaseModel):
    """Fetch a market snapshot for a ticker."""

    ticker: str = Field(..., min_length=1, max_length=20, examples=["AAPL"])


# ---
# Phase 5G — developer API-key lifecycle (management plane)
# ---


class ApiKeyCreateRequest(BaseModel):
    """Create one developer API key. Length/set validation happens in the
    store so failures carry the specific machine-readable codes."""

    name: str = Field(
        ...,
        description="Developer-chosen label for the key (1-120 chars after trim).",
        examples=["Local development"],
    )
    environment: str = Field(
        default="test",
        description="Closed set: 'test' or 'live'.",
        examples=["test"],
    )


class ApiKeyCreatedResponse(BaseModel):
    """Creation response. The raw ``key`` appears HERE AND ONLY HERE —
    it is never stored, never logged, and never returned again."""

    id: str = Field(..., description="Public key identifier (UUID v4)")
    name: str
    environment: str
    key: str = Field(
        ...,
        description="The raw API key — shown EXACTLY ONCE at creation/rotation. Store it now; it cannot be recovered.",
        examples=["plx_test_EXAMPLE_ONLY_NOT_A_REAL_KEY"],
    )
    key_prefix: str = Field(..., description="Masked identification prefix")
    status: str = Field(..., description="ACTIVE")
    created_at: str


class ApiKeyRecoveredResponse(BaseModel):
    """Recovery response. The replacement ``key`` appears HERE AND ONLY HERE.

    A lost secret is never re-readable (only its SHA-256 digest was stored).
    Recovery therefore issues ONE replacement credential, shown exactly once;
    every later request gets 409 ``API_KEY_ALREADY_RECOVERED`` with the
    replacement's id and no secret.
    """

    id: str = Field(..., description="Public id of the NEW credential (UUID v4)")
    name: str
    environment: str
    key: str = Field(
        ...,
        description="The replacement raw key — shown EXACTLY ONCE. Store it now.",
        examples=["plx_test_EXAMPLE_ONLY_NOT_A_REAL_KEY"],
    )
    key_prefix: str
    status: str = Field(..., description="ACTIVE")
    created_at: str
    recovered_from: str = Field(..., description="Public id of the replaced (lost) key")
    usage_preserved: bool = Field(
        ..., description="True: the replacement inherits the old key's monthly usage"
    )


class TenantProvisionRequest(BaseModel):
    """Owner-only provisioning of ONE new developer tenant.

    ``tenant_id`` is owner-assigned. It is NEVER client-supplied at runtime:
    the data plane always resolves the tenant from the authenticated
    credential's stored row.
    """

    tenant_id: str = Field(
        ...,
        description="Owner-assigned tenant slug (lowercase letters, digits, internal hyphens; 3-64 chars).",
        examples=["dev-alice"],
    )
    developer_name: str = Field(
        ...,
        description="Developer label / invitation name stored on the key (1-120 chars after trim).",
        examples=["Alice (invited 2026-11-19)"],
    )
    environment: str = Field(
        default="test",
        description="Closed set: 'test' or 'live'.",
        examples=["test"],
    )
    monthly_limit: int = Field(
        default=100,
        ge=0,
        le=1000000,
        description="Quota units for the new tenant's monthly bucket.",
    )


class TenantProvisionedResponse(BaseModel):
    """Provisioned tenant. The raw ``key`` appears HERE AND ONLY HERE."""

    tenant_id: str
    key_id: str
    name: str
    environment: str
    monthly_limit: int
    key: str = Field(
        ...,
        description="The new tenant's raw API key — shown EXACTLY ONCE. Store it in a 0600 file; it cannot be recovered.",
        examples=["plx_test_EXAMPLE_ONLY_NOT_A_REAL_KEY"],
    )
    key_prefix: str = Field(..., description="Masked identification prefix")
    status: str = Field(..., description="ACTIVE")
    created_at: str


class ApiKeyView(BaseModel):
    """Masked key metadata — never contains key material (raw or hashed)."""

    id: str
    name: str
    environment: str
    key_prefix: str
    status: str = Field(..., description="ACTIVE | REVOKED")
    created_at: Optional[str] = None
    last_used_at: Optional[str] = None
    revoked_at: Optional[str] = None


class ApiKeyListResponse(BaseModel):
    """All keys owned by the authenticated management tenant,
    deterministic order (created_at DESC, id DESC)."""

    keys: List[ApiKeyView]


class ApiKeyRevokedResponse(BaseModel):
    """Revocation result — idempotent; a repeat returns the same view."""

    id: str
    name: str
    environment: str
    key_prefix: str
    status: str
    created_at: Optional[str] = None
    last_used_at: Optional[str] = None
    revoked_at: Optional[str] = None


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    stage: int
    uptime_seconds: float
    database: Dict[str, Any]
    redis: Dict[str, Any]
    providers: Dict[str, Any]


class ProviderStatus(BaseModel):
    name: str
    key_configured: bool
    env_var: str


class ProvidersResponse(BaseModel):
    status: str
    providers: List[ProviderStatus]
    financial_providers: Dict[str, Any]


class MarketSnapshotResponse(BaseModel):
    ticker: str
    success: bool
    data: Dict[str, Any]
    latency_ms: int
    error: Optional[str] = None


class AnalysisResponse(BaseModel):
    ticker: str
    goal: str
    terminal_state: str
    terminal_reason: Optional[str] = None
    iterations_used: int
    evidence_count: int
    resolved_count: int
    resolved_facts: List[Dict[str, Any]] = Field(default_factory=list)
    summary_text: str = ""


# ---------------------------------------------------------------------------
# Kernel boundary (Phase 7F)
# ---------------------------------------------------------------------------


class KernelProcessRequest(BaseModel):
    """
    Request for the authoritative Kernel workflow.

    Contains only what the Kernel actually needs: the student's raw input.
    The API performs request-shape validation only — no accounting,
    grounding, or schema-interpretation logic lives here.
    """

    raw_input: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="Raw student transaction text, sent to the Kernel verbatim.",
    )


class KernelProcessResponse(BaseModel):
    """
    Safe projection of a KernelResult.

    The Kernel terminal status taxonomy is preserved verbatim:
        VERIFIED, REVIEW_REQUIRED, VALIDATION_FAILED, GROUNDING_FAILED,
        FORBIDDEN_OUTPUT, MODEL_UNAVAILABLE, UNSUPPORTED_TRANSACTION

    Failures are never collapsed into a generic error, and no ML/provider
    internals (transformers, peft, Hugging Face, raw model output) are
    exposed. Hidden chain-of-thought is never included.
    """

    request_id: Optional[str] = None
    status: str
    status_label: str = ""
    success: bool = False
    next_action: Optional[str] = None
    issues: List[str] = Field(default_factory=list)
    grounding_issues: List[str] = Field(default_factory=list)
    verification_status: Optional[str] = None
    interpretation: Optional[Dict[str, Any]] = None
    accounting: Optional[Dict[str, Any]] = None
    # Phase 7E persistence outcome — explicit, never silently discarded:
    persisted: bool = False
    persistence_error: Optional[Dict[str, str]] = None


# ---------------------------------------------------------------------------
# Developer API (Phase 13 — versioned hosted boundary over the public
# developer interface; transport only, no status authority)
# ---------------------------------------------------------------------------


class DeveloperProcessResponse(BaseModel):
    """
    Stable versioned projection of a public-interface result.

    The state taxonomy is the Kernel's own, carried verbatim:
        VERIFIED, REVIEW_REQUIRED, BLOCKED, VALIDATION_FAILED,
        GROUNDING_FAILED, FORBIDDEN_OUTPUT, MODEL_UNAVAILABLE,
        UNSUPPORTED_TRANSACTION

    The HTTP layer can never create or upgrade states — the ``status``
    field is a verbatim copy of the Kernel's terminal state.

    Phase 5A adds the six-state PUBLIC API status alongside it (additive,
    back-compatible): ``api_status`` is the deterministic transport-layer
    mapping of the engine state onto the closed six-state contract
    (PROCESSING / VERIFIED / REVIEW_REQUIRED / UNSUPPORTED /
    INVALID_INPUT / FAILED). The engine ``status`` remains authoritative;
    ``api_status`` is derived from it by ``api.status`` and adds no
    financial semantics.
    """

    api_version: str = "v1"
    request_id: Optional[str] = None
    status: str
    status_label: str = ""
    success: bool = False
    next_action: Optional[str] = None
    issues: List[str] = Field(default_factory=list)
    grounding_issues: List[str] = Field(default_factory=list)
    rule_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    interpretation: Optional[Dict[str, Any]] = None
    accounting: Optional[Dict[str, Any]] = None
    # --- Phase 5A: six-state public API status (mapping only) ---
    api_status: str = ""
    api_status_label: str = ""
    retryable: bool = False
    reason_code: Optional[str] = None
    # Verbatim engine terminal state, carried beside the public mapping
    # so relabeling never loses information (None for pure transport
    # errors, which never reached the engine).
    engine_status: Optional[str] = None


class DeveloperDocumentProcessResponse(BaseModel):
    """Versioned response for the document submission path.

    Transport + provenance only. ``status`` is the Kernel's own terminal
    state carried verbatim — the document layer can never create, upgrade
    or soften it, and OCR output can never reach VERIFIED.

    ``document`` exposes the evidence a developer needs to audit a result:
    page count, per-page extraction status, which pages still need OCR, the
    OCR engine used, and citable evidence (page / bbox / text /
    confidence) for the supported semantic fields.
    """

    api_version: str = "v1"
    request_id: Optional[str] = None
    status: str
    status_label: str = ""
    success: bool = False
    next_action: Optional[str] = None
    issues: List[str] = Field(default_factory=list)
    grounding_issues: List[str] = Field(default_factory=list)
    rule_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    interpretation: Optional[Dict[str, Any]] = None
    accounting: Optional[Dict[str, Any]] = None
    # --- Phase 5A: six-state public API status (mapping only) ---
    api_status: str = ""
    api_status_label: str = ""
    retryable: bool = False
    reason_code: Optional[str] = None
    # Verbatim engine terminal state, carried beside the public mapping
    # so relabeling never loses information (None for pure transport
    # errors, which never reached the engine).
    engine_status: Optional[str] = None

    # --- document provenance (never a financial claim) ---
    document: Dict[str, Any] = Field(default_factory=dict)
    evidence: List[Dict[str, Any]] = Field(default_factory=list)
    timings_ms: Dict[str, Any] = Field(default_factory=dict)
    notes: List[str] = Field(default_factory=list)


class DeveloperCapabilityEntry(BaseModel):
    """One capability record, EXACTLY as the registry serializes it.

    Phase 5B: this is a verbatim projection of
    ``backend.maths.capability_registry.Capability.to_metadata()`` —
    the registry's own field names, types, and semantics. The API layer
    renames nothing, reinterprets nothing, and invents nothing: a field
    the registry leaves empty stays empty here.
    """

    capability_id: str
    authority: str
    canonical_name: str
    supported_status: str
    description: str = ""
    required_inputs: List[str] = Field(default_factory=list)
    deterministic_op: str = ""
    implementation_ref: str = ""
    test_ref: str = ""
    source_ref: str = ""
    jurisdiction: str = "general"
    framework: str = ""
    version: str = "1.0"
    limitations: List[str] = Field(default_factory=list)


class DeveloperCapabilitiesResponse(BaseModel):
    """Phase 5B capability discovery — a READ-ONLY adapter over the live
    capability registry (``backend/maths/capability_registry.py``).

    The registry is the single source of truth: this response is derived
    from it at request time (deterministic, ``capability_id``-ordered).
    The API layer maintains no capability list of its own and never
    collapses, renames, or upgrades registry statuses — UNSUPPORTED and
    PLANNED are legitimate capability metadata, not API failures.

    Discovery is a read operation: no model inference, no grounding, no
    authority execution. ``api_status`` is the six-state public transport
    status of THIS read (VERIFIED = the deterministic registry read
    succeeded); ``engine_status`` stays None because no engine ran.
    """

    api_version: str = "v1"
    request_id: Optional[str] = None
    # --- Phase 5A public status trio (transport read outcome only) ---
    api_status: str = ""
    api_status_label: str = ""
    retryable: bool = False
    # No engine participates in discovery — always None here.
    engine_status: Optional[str] = None
    # Derived live from registry.summary(): authority x status counts.
    registry_summary: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    count: int = 0
    capabilities: List[DeveloperCapabilityEntry] = Field(default_factory=list)


class DeveloperResultEnvelope(BaseModel):
    """Phase 5D — the canonical developer result envelope.

    One typed result contract shared by synchronous ``/v1/process`` and
    every asynchronous result (``GET /v1/results/{result_id}``). It is a
    projection of existing engine truth — never a re-computation:

    * ``status`` is the ENGINE terminal state verbatim (authoritative);
      ``api_status`` is its deterministic six-state public mapping, and
      ``engine_status`` carries the verbatim state again explicitly.
    * ``reason_codes`` reuse the central deterministic vocabulary.
    * ``evidence`` is a thin serialization of the document layer's
      deterministic evidence refs — bbox/confidence are null when the
      engine did not provide them and are NEVER fabricated.
    * ``accounting`` / ``accounting_result`` are the deterministic
      authority output (null whenever no authority ran — e.g.
      REVIEW_REQUIRED / UNSUPPORTED); both names carry the same value.
    * ``interpretation`` is the model's schema-validated suggestion;
      its ``amounts`` entries carry ``value_origin: EXTRACTED`` so a
      model-extracted amount is never blurred with a deterministic one.

    ``api_status`` semantics — VERIFIED (schema/grounding/capability/
    deterministic-authority requirements satisfied; never a claim of
    legal/tax compliance or advice), REVIEW_REQUIRED (insufficient
    evidence/capability; queue for human review), UNSUPPORTED (outside
    the supported boundary), INVALID_INPUT, FAILED, PROCESSING.
    """

    api_version: str = "v1"
    request_id: Optional[str] = None
    # --- status block (engine verbatim + six-state mapping) ---
    status: str
    status_label: str = ""
    api_status: str = ""
    api_status_label: str = ""
    success: bool = False
    retryable: bool = False
    engine_status: Optional[str] = None
    next_action: Optional[str] = None
    reason_code: Optional[str] = None
    reason_codes: List[str] = Field(default_factory=list)
    # --- substance (verbatim engine truth) ---
    interpretation: Optional[Dict[str, Any]] = None
    accounting: Optional[Dict[str, Any]] = None
    accounting_result: Optional[Dict[str, Any]] = None
    issues: List[str] = Field(default_factory=list)
    grounding_issues: List[str] = Field(default_factory=list)
    rule_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    # --- evidence / provenance (never fabricated) ---
    evidence: List[Dict[str, Any]] = Field(default_factory=list)
    document: Optional[Dict[str, Any]] = None
    lineage: Optional[Dict[str, Any]] = None
    # --- metadata ---
    metadata: Dict[str, Any] = Field(default_factory=dict)


class DeveloperJobAcceptedResponse(BaseModel):
    """Phase 5E — 202 Accepted for an asynchronously processed document.

    The idempotency key identifies the creation request (replays return
    the same job reference); the ``job_id`` is the handle for polling.
    Acceptance means admitted — never that the result will be VERIFIED.
    """

    api_version: str = "v1"
    request_id: Optional[str] = None
    job_id: str
    result_id: str
    status: str = "PROCESSING"
    status_label: str = "Processing"
    status_url: str
    result_url: str
    created_at: str


class DeveloperJobStatusResponse(BaseModel):
    """Phase 5E — job status. Completion is not VERIFIED: a completed job
    carries whichever real engine state the document produced (including
    REVIEW_REQUIRED / UNSUPPORTED / FAILED)."""

    api_version: str = "v1"
    job_id: str
    request_id: Optional[str] = None
    status: str
    status_label: str = ""
    retryable: bool = False
    reason_codes: List[str] = Field(default_factory=list)
    result_url: Optional[str] = None
    created_at: str
    updated_at: str


class DeveloperWebhookEndpointResponse(BaseModel):
    """Phase 5E — webhook endpoint registration.

    ``secret`` is returned EXACTLY ONCE at creation (the caller-supplied
    signing secret is accepted, or one is generated). It is never stored
    in plaintext (SHA-256 hash only) and never shown again.
    """

    api_version: str = "v1"
    webhook_id: str
    url: str
    events: List[str] = Field(default_factory=list)
    secret: Optional[str] = None
    created_at: str
    delivery: Dict[str, Any] = Field(default_factory=dict)


class DeveloperHealthResponse(BaseModel):
    """Liveness — the API process is alive. Touches nothing."""

    status: str
    service: str
    api_version: str


class DeveloperReadyResponse(BaseModel):
    """Readiness — dependencies available enough to process a request.

    Phase 5I: ``admission`` reports whether the credential/quota boundary
    a production deployment requires is actually configured. It contains
    configuration BOOLEANS and a coarse store-availability flag only —
    never key values, tokens, or connection strings. A deployment may be
    alive (/v1/health ok) yet not admission-ready (status not_ready).
    """

    status: str
    api_version: str
    provider: Dict[str, Any]
    rule_pack: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None
    admission: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Bulk (Phase 5J)
# ---------------------------------------------------------------------------


class BulkItem(BaseModel):
    """One independent item in a bulk request.

    ``raw_input`` is validated with the SAME contract the single-item route
    uses (``KernelProcessRequest``: 1..2000 characters). The batch layer
    never reinterprets, repairs, or relaxes an item's input — an item that
    fails this validation produces an explicit per-item INVALID_INPUT
    result rather than silently changing the input.

    ``item_id`` is an OPTIONAL caller-supplied correlation id. It is never
    an idempotency key: replay safety for the whole batch comes from the
    request-level ``Idempotency-Key`` header.
    """

    item_id: Optional[str] = Field(
        default=None,
        max_length=64,
        pattern=r"^[A-Za-z0-9._:-]{1,64}$",
        description="Optional caller-supplied identifier echoed back verbatim.",
    )
    raw_input: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="Raw financial text for this item, sent to the Kernel verbatim.",
    )


class BulkProcessRequest(BaseModel):
    """A bounded batch of independent items.

    The list itself is intentionally NOT constrained by ``min_length``:
    Pydantic would reject an empty batch during body validation, and the
    Phase 15 malformed-body handler would report the generic
    ``REQUEST_MALFORMED`` — making the specific ``BATCH_EMPTY`` rejection
    unreachable. Leaving the check to the route keeps one deterministic
    error code for the condition, as the schema docstring intends.

    Upper bound (``MAX_BATCH_ITEMS``) is likewise enforced by the route, so
    both batch limits are decided in exactly one place.
    """

    items: List[BulkItem] = Field(
        ...,
        description="1..MAX_BATCH_ITEMS independent items, processed in order.",
    )


class DeveloperBulkResultEnvelope(BaseModel):
    """Phase 5J — the batch envelope.

    Batch-level ``status`` / ``api_status`` reuse the EXISTING six-state
    public contract (owned by api/status.py); there is no competing
    vocabulary. They describe the BATCH outcome as a whole, aggregated from
    the items by the documented, deterministic rule (see
    reports/PHASE_5J_BULK_API.md) — a batch is VERIFIED only when EVERY
    item is VERIFIED.

    Each entry in ``results`` is one item's existing canonical contract: a
    Phase 5D result envelope for a processed item, or the canonical error
    envelope for an item that failed or was not attempted. Order is always
    the input order.
    """

    api_version: str = "v1"
    request_id: Optional[str] = None
    batch_id: str
    status: str
    status_label: str = ""
    api_status: str
    api_status_label: str = ""
    engine_status: Optional[str] = None
    success: bool = False
    retryable: bool = False
    reason_code: Optional[str] = None
    reason_codes: List[str] = Field(default_factory=list)
    next_action: Optional[str] = None
    total_items: int
    attempted_items: int = 0
    not_attempted_items: int = 0
    partial_success: bool = False
    counts: Dict[str, int] = Field(default_factory=dict)
    counts_by_engine_status: Dict[str, int] = Field(default_factory=dict)
    quota: Dict[str, Any] = Field(default_factory=dict)
    results: List[Dict[str, Any]] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)
