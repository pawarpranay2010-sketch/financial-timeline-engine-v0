# Platrixa four-instance identity remediation — implementation and verification report

Scope: phases 0 to 5 of the owner's ordered remediation brief. All work was done in an
isolated copy, never in the original worktree.

- Original worktree (read-only): `reconstruction-worktree/`
- Isolated implementation copy: `plx-impl/wt/` (same relative layout)
- Branch and HEAD were not changed. No commit was made.

## 1. Starting state (Phase 0, verified before any edit)

| Item | Observed |
|---|---|
| Repository | `pawarpranay2010-sketch/financial-timeline-engine-v0` (local clone) |
| Branch | `candidate/platrixa-clean-20261205` |
| HEAD | `734125cc363e81a8a003c441981ed0ba421a84d8` |
| `git status --short` | `?? pilot/` only |
| Tracked files | 906 |
| `git diff --stat` | empty |
| Kit inventory | 14 files (7 documents, 3 scripts, 4 test suites) |
| `sha256sum -c SHA256SUMS` | 13/13 OK (manifest does not list itself) |
| `SHA256SUMS` digest | `7574503bccd1bc29ed748653e42c53658b74bf7f11ec7a758d2e1ff5122a2cbd` |
| `SECURITY_REVIEW_REPORT.md` digest | `9ef9ba12d3bf47fecc1ac074c05bbefa4c05f7082f43d740e07f7d3037da1a0b` (unchanged) |
| `REMEDIATION_REPORT.md` digest | `cf3e02af2fbe7adc50a202cb7ec1a14129f5c729ca645c993fb9e14d8bff1556` |
| Script modes | `run` 755, `finish` 755, identity lib 644 |
| Stray build output | none (`__pycache__` absent) |

The state matched the brief exactly, so implementation continued. The original worktree was
re-checked after the work and is unchanged (same branch, HEAD, `?? pilot/`, 906 tracked files,
empty diff, same report digests).

## 2. F-1: concurrent registration retry race

The defect: when a peer published the lock with `ln` and released it before the contender's
existence re-check, the contender returned "cannot publish" (2) and the run aborted with
"refusing to start: cannot acquire the instance lock safely".

The fix separates the outcomes that were previously merged:

- `_platrixa_lock_try` returns `0` acquired, `1` held, `2` ambiguous/unreadable record or a
  genuine publication error, `3` the name vanished between the failed `ln` and the re-check.
- `_platrixa_lock_owner_state` returns `alive`, `stale`, `ambiguous` or `gone`. A vanished
  name is `gone` (retry), never `ambiguous` (fail closed).
- The owner record is read once through `cat` into a variable, then split. A redirection on a
  compound command (`done < "$lock"`) made dash exit the whole script when the file
  disappeared mid-open; that path is gone.
- A live owner that exits between the `/proc` check and the start-token read is classified
  `stale`, so it is reclaimed only under the reclaim guard. A record that is still present and
  unverifiable stays `ambiguous` and is never deleted.
- `_platrixa_lock_reclaim` now has three outcomes: `0` reclaimed or already gone, `1` a peer
  holds the reclaim guard (bounded retry), `2` unverifiable guard or owner record (fail closed).
- `_platrixa_lock_acquire` retries `gone` and guard contention immediately with a bounded
  budget (20 consecutive vanish observations, reset by any verified live owner), plus a hard
  iteration cap of `tries + 200`.
- The whole registration is retried at most 5 times only for "lock could not be acquired
  safely" (code 6). Nothing is registered or stolen on that path, and the duplicate comparison
  runs under the lock on every attempt, so uniqueness is not weakened.

Registry diagnostics were also split by cause (duplicate, malformed entry, unusable directory,
lock stayed busy, entry write failed, unsafe lock) instead of one "unavailable or ambiguous"
message. All paths still exit 78.

### Deterministic old/new evidence

A PATH `ln` stub fails the first call like `EEXIST` and leaves nothing behind — the exact F-1
window. Same fixture, same HOME, synthetic credential:

```
ORIGINAL rc=78 ln_attempts=1 entries=[]
   refusing to start: cannot acquire the instance lock safely ... (the lock could not be published atomically ...)
FIXED    rc=0  ln_attempts=3 entries=['alice.hash']
```

## 3. F-4: identity resolver bound to the canonical service directory

`PLATRIXA_IDENTITY_LIB` is no longer consulted by default. The resolver is discovered only
from the canonical `SERVICE_DIR`:

```
$SERVICE_DIR/platrixa_instance_identity.sh
$SERVICE_DIR/identity/platrixa_instance_identity.sh
$SERVICE_DIR/../identity/platrixa_instance_identity.sh
$SERVICE_DIR/../../identity/platrixa_instance_identity.sh
```

Each candidate must be a readable, regular, non-symlink file named
`platrixa_instance_identity.sh`, and its canonical directory must be one of those trusted
locations (canonicalized with `pwd -P`; a root-level parent is never trusted).

`PLATRIXA_IDENTITY_LIB` is refused unless `PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE=1` (the same
narrow fixture opt-in class as H-1), and even then it must resolve to a service-local resolver.
`finish` applies the identical rule.

Tests prove: an external absolute path is refused with and without the opt-in; a relative
external path is refused; a symlinked resolver is not followed; an equivalent canonical
spelling works; conflicting identity sources still fail closed; `finish` cannot be pointed at
another instance's log; and no resolver override creates another instance's registry entry,
log, lock or status file.

## 4. Five vacuous assertions (Phase 3)

Independently located and replaced:

| File | Assertion | Why it could not fail | Replacement |
|---|---|---|---|
| `test_four_process_shared_slot.py` | `"all four reference the same slot directory"`, `all(True ...)` | constant | each worker process prints `LIMITER <realpath> <max>` from the limiter it really built; the check compares the four real paths |
| `test_four_process_shared_slot.py` | `"slot-max=1 for all workers"`, `True` | constant | compares the four reported `max_slots` values with 1 |
| `test_four_service_identity.py` | `"all four share one slot directory"`, one-element set literal | constant | parses `--slot-dir` from each real run and compares `realpath` values |
| `test_four_service_identity.py` | `"duplicate worker IDs are detected"`, `"duplicate credential paths are detected"` | test-authored literals | removed; limitation documented — `run` does not enforce worker-ID uniqueness; runtime distinctness is asserted instead |
| `test_four_service_identity.py` | `"valid four-instance worker IDs are distinct"`, `"... credential paths are distinct"` | same literals | replaced by runtime `--worker-id` / `--api-key-file` parsing and equality with the configured key files |

Two extra tautologies in the same class were found and replaced, so seven assertions changed.

Counter-evidence in disposable copies (deliberately broken behaviour):

- `SlotLimiter.max_slots` forced to 2 → `max concurrency never exceeded 1` FAIL
  (`max_in_use=2`), `all four workers used slot-max=1` FAIL, suite 13/15.
- `run` given a per-instance `SLOT_DIR` → `the four scripts resolve exactly one shared slot
  directory` FAIL with four distinct paths, suite 67/68.

## 5. Repeated results (Phase 4)

Commands (run from `plx-impl/wt`, isolated env, scratch HOME outside both trees):

```
env -i PATH=/usr/bin:/bin:/usr/local/bin HOME=/tmp/plx-run/home PYTHONDONTWRITEBYTECODE=1 \
    python3 pilot/four-instance-identity-fix/<suite>.py
```

Five consecutive rounds of the full four-suite sequence on the final code:

| Round | regression | env/credential | service identity | shared slot |
|---|---|---|---|---|
| 1 | 156/156 rc=0 | 58/58 rc=0 | 68/68 rc=0 | 15/15 rc=0 |
| 2 | 156/156 rc=0 | 58/58 rc=0 | 68/68 rc=0 | 15/15 rc=0 |
| 3 | 156/156 rc=0 | 58/58 rc=0 | 68/68 rc=0 | 15/15 rc=0 |
| 4 | 156/156 rc=0 | 58/58 rc=0 | 68/68 rc=0 | 15/15 rc=0 |
| 5 | 156/156 rc=0 | 58/58 rc=0 | 68/68 rc=0 | 15/15 rc=0 |

Eight-worker admission, every round: distinct **10/10**, same-credential **10/10**
(100 trials total). In each distinct trial all eight registered and exactly eight registry
entries existed afterwards; in each same-credential trial exactly one process was accepted,
seven were rejected as duplicates, and exactly one entry existed. No lock or temp leftovers.
Registry entries were 64-hex digests with mode 600 in a mode-700 directory.

Other checks run: `sh -n`, `dash -n`, `bash --posix -n` on `run`, `finish` and the resolver
(all clean); credential canaries in the suites (no value in output, registry, logs or argv);
registry integrity and identity-conflict cases in the suites; slot fairness and lock
ownership/recovery cases in the suites.

Before the final code, the new tests exposed four further real defects that were then fixed
and re-verified: (1) dash exiting on a vanished lock redirection, (2) an owner that exits
during inspection being reported ambiguous, (3) reclaim-guard contention being treated as
fatal, (4) a vanished record read being reported ambiguous. During that work the admission
tests were red (for example 8/10 and 9/10 in one run, 154/156 checks). Those failures were
real and are reported here, not hidden: the final 5×4 results above are from the corrected
code.

## 6. Changes (files)

- `service/platrixa-worker/run` — F-1 state machine and retries; F-4 resolver binding; split
  registry diagnostics; bounded registration retry.
- `service/platrixa-worker/finish` — F-4 resolver binding.
- `test_four_remediation_regression.py` — F-1 lock-race cases (vanishing, persistent error,
  ambiguous-present, live owner); synchronized eight-worker admission (10 distinct + 10 same
  trials per run); fixtures install the resolver service-locally.
- `test_four_service_identity.py` — F-4 identity-binding cases; runtime-derived replacements
  for the tautologies.
- `test_four_process_shared_slot.py` — real limiter reporting; replacement checks.
- `test_four_env_and_credential_isolation.py` — fixtures install the resolver service-locally
  (no override); no behavioural assertions removed.
- `IMPLEMENTATION_REPORT.md`, `FOUR_DEVELOPER_READINESS_REPORT.md`, `CHANGES.diff` — new.
- `SHA256SUMS` — regenerated. It lists every file except itself and the derived
  `CHANGES.diff` (a self-referential loop otherwise); `CHANGES.diff` is produced with
  `diff -ruN -x SHA256SUMS -x CHANGES.diff <original kit> <this kit>`.

No existing report was edited: `SECURITY_REVIEW_REPORT.md`, `REMEDIATION_REPORT.md`,
`README.md`, `IDENTITY_DESIGN.md`, `FOUR_INSTANCE_ACCEPTANCE.md`,
`ANDROID_ACCEPTANCE_COMMANDS.md` are byte-identical to the reviewed versions.

## 7. Remaining risks and limitations

1. Host-side only. Termux/FUSE hard-link atomicity, real runit supervision and real device
   behaviour are not verified. `/proc` is assumed (with a `kill -0` fallback for owner state).
2. Cross-owner file tests need root; the ownership check is simulated with a `stat` stub.
3. Explicit operator path variables (`PLATRIXA_LOG_FILE`, `PLATRIXA_WORKER_KEY_FILE`,
   `PLATRIXA_LOCK_FILE`, `PLATRIXA_STATUS_*`, `PLATRIXA_SLOT_DIR`) are still configuration.
   Identity-derived defaults are per-instance, but an operator who sets these can point them
   anywhere. This is unchanged from the reviewed design and is documented, not fixed.
4. TOCTOU: a resolver discovered under the service directory is sourced immediately. Anyone
   who can write the service directory already controls the service.
5. The kit is still untracked and is not installed at `device/termux/service/platrixa-worker/`;
   no deployment path changed.
6. No independent reviewer was available. The Phase 5 pass is a separate, edit-free review by
   the implementing agent — see the readiness report, section 6.
