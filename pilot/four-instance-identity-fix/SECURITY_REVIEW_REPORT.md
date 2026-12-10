# Security and Correctness Review — Platrixa Four-Instance Identity Fix

**Scope:** review of the additive files under `pilot/four-instance-identity-fix/` plus
the unchanged original scripts/installer/slot limiter they depend on.

**Baseline:** branch `candidate/platrixa-clean-20261205`, HEAD `734125cc363e81a8a003c441981ed0ba421a84d8`.
**Tracked files:** 906, unchanged (only untracked `pilot/` present).

**Reviewer mode:** Gate 1 (review only). F-01/F-02 were remediated in the additive
resolver during the first review. F-03 and F-04 were remediated in this follow-up
inside the additive `run` script and new test file. No tracked file was touched.

## Files reviewed

1. `pilot/four-instance-identity-fix/README.md`
2. `pilot/four-instance-identity-fix/IDENTITY_DESIGN.md`
3. `pilot/four-instance-identity-fix/FOUR_INSTANCE_ACCEPTANCE.md`
4. `pilot/four-instance-identity-fix/ANDROID_ACCEPTANCE_COMMANDS.md`
5. `pilot/four-instance-identity-fix/identity/platrixa_instance_identity.sh`
6. `pilot/four-instance-identity-fix/service/platrixa-worker/run`
7. `pilot/four-instance-identity-fix/service/platrixa-worker/finish`
8. `pilot/four-instance-identity-fix/test_four_service_identity.py`
9. `pilot/four-instance-identity-fix/test_four_process_shared_slot.py`
10. `pilot/four-instance-identity-fix/test_four_env_and_credential_isolation.py` (added for F-03/F-04)

Cross-checked against (unchanged):
- `device/termux/service/platrixa-worker/run`
- `device/termux/service/platrixa-worker/finish`
- `device/termux/install-termux-service.sh`
- `scripts/platrixa_slot_limiter.py`

## Verification executed

- `python3 pilot/four-instance-identity-fix/test_four_service_identity.py` → **44/44 PASS**
  (drives the real `run`/`finish` shell scripts)
- `python3 pilot/four-instance-identity-fix/test_four_process_shared_slot.py` → **14/14 PASS**
  (direct Python `SlotLimiter` helper; not shell end-to-end)
- `python3 pilot/four-instance-identity-fix/test_four_env_and_credential_isolation.py` → **58/58 PASS**
  (new; drives the real `run` shell script, includes F-01/F-02 adversarial cases)
- `bash -n` on resolver, run, finish → **PASS**
- `python3 -m py_compile` on the three test files → **PASS**
- Tracked-file SHA-256 comparison before/after → **906/906 unchanged**

## Findings

### BLOCKER
None.

### HIGH
- **F-01 (FIXED) Path traversal in `PLATRIXA_INSTANCE_FILE` override.**
  - File: `identity/platrixa_instance_identity.sh`, instance-file block.
  - Original code performed only a string prefix check
    `case "$_instance_file" in "$SERVICE_DIR"/*)`. A value such as
    `$SERVICE_DIR/sub/../../../outside.id` passed the prefix check (string begins
    with `$SERVICE_DIR/`) but resolved outside the service directory, allowing the
    resolver to read an arbitrary file's first line as the instance identity.
  - Remediation: canonicalize the containing directory before the prefix check,
    reject any `..` spelling outright, and reject symlinked identity files.
  - Verified fixed: traversal and symlink probes now return exit 78.

### MEDIUM
- **F-02 (FIXED) Symlinked `instance.id` could read an arbitrary file's first line.**
  - File: `identity/platrixa_instance_identity.sh`, before the `[ -e ]` read.
  - Remediation: reject any symlinked identity file (`-L`) with exit 78, for both
    the override path and the default `$SERVICE_DIR/instance.id`.
- **F-03 (FIXED) Env-file permissions were not validated.**
  - File: `service/platrixa-worker/run`, before `set -a; . "$ENV_FILE"`.
  - See "F-03 remediation" below.
- **F-04 (FIXED) Cross-instance credential distinctness was not enforced.**
  - File: `service/platrixa-worker/run`, before the readiness loop / `exec`.
  - See "F-04 remediation" below.
- **F-05 Slot limiter relies on PID liveness; PID reuse can delay recovery.**
  - File: `scripts/platrixa_slot_limiter.py`, `_is_stale`, `_prune_waiters`.
  - A dead holder whose PID is reused before stale detection could, in theory,
    block slot reclamation until the TTL backstop (900s) for no-PID records; live
    PIDs are never reclaimed on age. `_pid_alive` treats `PermissionError` as alive
    (safe, never steal). This is an inherent limitation of PID-based recovery.
- **F-06 Tautological assertions in the shared-slot test.**
  - File: `test_four_process_shared_slot.py`, checks
    `"all four reference the same slot directory"` (`all(True for _ in specs)`) and
    `"slot-max=1 for all workers"` (`True`). These assert nothing. Shared slot
    directory and slot-max are verified indirectly via the identity test's
    `PRINT_COMMAND` output, but the tautologies inflate the check count.
  - Recommendation: replace with real assertions reading the printed argv.
- **F-07 Shared-slot test does not exercise the shell run scripts end-to-end.**
  - File: `test_four_process_shared_slot.py`.
  - It drives `platrixa_slot_limiter.SlotLimiter` directly rather than the additive
    `run` scripts, so the shell→Python→slot integration is not covered.
  - The identity test covers argv derivation only (`PRINT_COMMAND`); the new F-03/F-04
    test drives the shell run script but does not submit real inference jobs.

### LOW
- **F-08 `acquire_lock` stale-recovery race window.**
  - File: `service/platrixa-worker/run`, `acquire_lock`.
  - `rm -rf` then `mkdir` is not atomic across two reclaimers; the loser fails
    `mkdir` and returns 1 (treated as "already held"). Bounded and self-correcting.
- **F-09 Worker ID / credential path distinctness is not asserted in the identity test.**
  - File: `test_four_service_identity.py`.
  - Permissions (600) are set but not asserted; distinctness is asserted for
    paths but not for permission bits. Recommend adding mode assertions.
  - (The new F-03/F-04 test asserts registry file/dir modes and credential-value
    non-leakage, but not every instance key-file mode.)
- **F-10 `finish` uses `set -u` only (no `set -e`).**
  - File: `service/platrixa-worker/finish`.
  - Relies on explicit `exit 78` after `platrixa_resolve_instance` failure.
    Verified to exit 78 on identity failure. Acceptable but fragile; recommend
    `set -eu` for consistency with `run`.
- **F-11 Empty `PLATRIXA_WORKER_INSTANCE` resolves to `default`.**
  - File: `identity/platrixa_instance_identity.sh`, env block.
  - An explicitly empty override becomes `default`. For a named service directory
    this conflicts with the basename and fails closed (verified). For a generic
    (non-`platrixa-worker*`) directory it could resolve to `default`; such
    directories are not produced by the installer. Low risk.
- **F-12 Env file is sourced (arbitrary shell execution).**
  - File: `service/platrixa-worker/run`.
  - `set -a; . "$ENV_FILE"; set +a` executes file contents. Env file is
    operator-controlled trusted config (mode 600, now also validated for owner and
    non-writability by F-03). Inherent design, not new.

### INFORMATIONAL
- **F-13 Example env file defaults to the production API URL.**
  - File: `device/termux/worker.env.example`
    (`PLATRIXA_API_BASE_URL=https://financial-timeline-engine-v0-production.up.railway.app`).
  - Operational risk only: real-device acceptance must override with
    `http://127.0.0.1:8099` (isolated candidate API). Never use production.
- **F-14 Real runit supervision, model, device, and network-namespace checks
  were not executed.** Desktop simulations only. Tracked as outstanding (Phase 6).
- **F-15 The resolver's direct-execution branch prints only `INSTANCE`; callers
  must invoke `platrixa_resolve_instance` when sourcing.** Documented contract;
  `run`/`finish` do this correctly.

## F-03 remediation (env-file permissions)

**Original risk.** `run` validated the worker key file but sourced `ENV_FILE`
without checking its type or permissions. A group/world-writable env file could be
tampered with to change `PLATRIXA_API_BASE_URL`, `PLATRIXA_WORKER_ID`, model
settings, or other config before the worker starts.

**Implementation (additive `service/platrixa-worker/run`, before sourcing):**
1. `-L` → reject symlinked env file (exit 78).
2. `! -e` → reject missing env file.
3. `! -f` → reject non-regular env file (e.g. a directory).
4. `! -r` → reject unreadable env file.
5. `stat -c '%a'`; reject if the mode is undeterminable or `mode & 0o022`
   (group-writable or other-writable).
6. `stat -c '%u'` vs `id -u`; reject if either is undeterminable or they differ.
7. No chmod is performed; diagnostics name the fix (`chmod 600`, `chown`).
8. Validation runs **before** `set -a; . "$ENV_FILE"`, so a rejected file is never
   sourced. No env contents or secrets are printed.

**Ownership policy and Termux compatibility.** The env file must be owned by the
current effective UID. On Termux, files under `$HOME` are owned by the Termux app
UID, which is also the UID runit runs the service as, so `stat %u == id -u` holds.
If a platform cannot report ownership, the check fails closed rather than guessing.

**Tests (in `test_four_env_and_credential_isolation.py`, driving the real `run`):**
- valid owner-only 600 file → exit 0 and file **is** sourced (marker file created);
- group-writable 0620 → exit 78, not sourced, diagnostic mentions writable;
- world-writable 0602 → exit 78, not sourced, diagnostic mentions writable;
- symlinked env file → exit 78, not sourced, diagnostic mentions symlink;
- missing env file → exit 78, not sourced, diagnostic mentions missing;
- non-regular env path (directory) → exit 78, not sourced, diagnostic mentions regular file;
- wrong-owner file → exit 78, not sourced, diagnostic mentions ownership.
  Ownership is simulated with a PATH `stat` stub because creating a real
  cross-owner file requires root; this is recorded as a limitation.

**Status: FIXED (desktop).**

## F-04 remediation (credential distinctness)

**Original risk.** Nothing prevented two named worker instances on one device from
pointing at the same worker credential. The installer's `cmp` guard only compares a
new instance against the legacy default key file, so two new instances could share
one credential and one tenant's work could be claimed under another's identity.

**Threat model.** Four service instances on one device, each a separate
tenant/worker identity. The goal is to catch accidental or misconfigured credential
reuse across named instances without exposing credential material. A credential may
legitimately be used on a different device; the registry is per-device under
`$HOME/.platrixa`, so multi-device use is not prohibited.

**Implementation (additive `service/platrixa-worker/run`, after key-file validation
and before the readiness loop / `exec`):**
1. Reject an empty or multi-line credential file (ambiguous state), exit 78.
2. Compute a SHA-256 digest of the credential **value** via `$PYTHON` reading the
   key file. The value is never printed and never passed in process arguments.
3. Registry: `${PLATRIXA_CREDENTIAL_REGISTRY_DIR:-$HOME/.platrixa/credential-registry}`.
   The override is captured before the env file is sourced so a config file cannot
   accidentally relocate it. Directory mode 700; entries mode 600.
4. A PID-aware, bounded-retry lock (`credential-registry.lock`) serializes
   check-and-write so concurrent starts cannot race past the duplicate check.
5. For every other `*.hash` entry: reject unreadable, symlinked, or malformed
   entries (fail closed), then compare digests with `hmac.compare_digest` (constant
   time on the digest strings). Digests, not plaintext, are stored.
6. On success, write the digest atomically (temp file → `mv`) as `<instance>.hash`.
7. A **named** instance fails closed (exit 78) on a duplicate or an unavailable/
   ambiguous registry.
8. The legacy **`default`** instance registers best-effort and is **never**
   rejected, so an existing single-instance deployment still starts even if the
   registry cannot be created. A named instance that reuses the default credential
   is rejected because `default` registers when the registry is available.

**Registry contents.** Only unsalted SHA-256 digests of credential values are
stored. This is not a plaintext secret registry. Worker credentials are
high-entropy secrets, so an unsalted digest is not a practical recovery vector;
a keyed digest would need a device key and is out of the additive-only scope.

**Tests (in `test_four_env_and_credential_isolation.py`, driving the real `run`):**
- four distinct credentials → all four accepted; four 64-hex digest entries;
  entries mode 600; directory mode 700;
- shared credential → first accepted, second rejected (78) with duplicate diagnostic;
  only one registry entry;
- duplicate detection regardless of key-file path (same value in a different file);
- credential values absent from run stdout/stderr, from every non-key file under the
  test home, and from the registry;
- concurrent startup of two instances with the same credential → exactly one
  accepted and exactly one rejected; one registry entry;
- restart of one instance → both starts accepted, one registry entry (no false duplicate);
- legacy default → starts, registers best-effort; a named instance reusing the
  default credential is rejected;
- broken registry (path is a regular file) → default still starts, named instance
  fails closed;
- single-instance default → exits 0 and prints the expected worker command;
- malformed registry entry → named instance fails closed;
- symlinked registry entry → named instance fails closed;
- unreadable registry entry (non-root) → named instance fails closed;
- empty credential → fails closed; multi-line credential → fails closed.

**Status: FIXED (desktop).**

## Remaining limitations

- F-05 through F-15 above are unchanged and still open/informational.
- The F-03 wrong-owner case is exercised with a `stat` stub, not a real
  cross-owner file (creating one needs root).
- Android/Termux specifics — `stat -c %u`, `id -u`, and `$HOME` ownership under
  runit — were not executed on a device. The implementation fails closed if the
  values are unavailable.
- F-04 stores an unsalted SHA-256 digest per named instance. Decommissioning an
  instance leaves its `<instance>.hash` entry; reusing that credential later is
  rejected until the operator removes the stale entry. This is documented,
  fail-closed behavior.
- The registry lock's stale recovery inherits the same PID-reuse caveat as F-05.
- The new test drives the shell `run` script but does not run a real worker,
  model, or candidate API; real inference remains Phase 6.

## Phase 1 verdict

**CONDITIONAL PASS (desktop).**

F-01, F-02, F-03, F-04 are FIXED and re-tested. No BLOCKER or HIGH issue remains
open. F-05 through F-15 remain as recorded above. Real-device acceptance (runit
supervision, model, four-tenant ownership, restart, network boundary) remains
outstanding and must be completed in Phases 3–6 before any final PASS verdict.

## Approval gate

Publication (Phase 2) is **not** authorized by this review. Awaiting explicit
owner approval to publish.

---

# Remediation round addendum — C-1, C-2, C-3, H-1

The review above is preserved unchanged as the pre-remediation record. This
addendum covers the isolated remediation of the four blockers it recorded, and
does not replace an independent review.

| Finding | Status after remediation | Where |
|---|---|---|
| C-1 credential digest normalization mismatch | fixed; one normalization function matching the worker's `str.strip()` semantics | `service/platrixa-worker/run` `_credential_digest`; tests C-1 §1–§7 |
| C-2 env-file reassignment of instance identity | fixed; protected values snapshotted before sourcing, any change fails closed | `service/platrixa-worker/run` `_platrixa_verify_env_guard`; tests C-2 §1–§11 |
| C-3 non-atomic lock initialization / stale-lock race | fixed on this filesystem with an atomic content-bearing `ln`; **conditional pending the on-device hard-link check** | `run` `_platrixa_lock_*`; tests C-3 §1–§13 |
| H-1 unchecked `PLATRIXA_SERVICE_DIR` override | fixed; override refused unless an isolated fixture opts in | `run`/`finish` H-1 block; tests H-1 §1–§9 |

The issues the earlier review recorded as M-1..M-3 and L-1..L-4 remain open and
unchanged. F-05 through F-15 are unaffected by this round.

Evidence, including the pre-remediation reproduction of each blocker, the exact
commands and results (237 checks across four suites), and the file inventory, is
in `REMEDIATION_REPORT.md`. The manifest is `SHA256SUMS`.

**Verdict of this addendum: CONDITIONAL PASS (desktop), unreviewed.**
The four blockers are demonstrated fixed on this host. Real runit supervision,
the Termux hard-link behaviour and device acceptance remain NOT RUN, and Gate C
(independent review) has not been performed.
