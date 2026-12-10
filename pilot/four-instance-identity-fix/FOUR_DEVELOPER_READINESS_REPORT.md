# Platrixa four-developer pilot — readiness report

Date: 2026-12-10. Author: implementing agent (Buffy). Read-only starting point:
`reconstruction-worktree/` at `734125cc363e81a8a003c441981ed0ba421a84d8`.
All changes live in the isolated copy `plx-impl/wt/`. No commit, push, deploy, production
access, credential operation or Android execution was performed.

## 1. Starting-state verification

Branch `candidate/platrixa-clean-20261205`, HEAD `734125cc…`, `git status --short` = `?? pilot/`,
906 tracked files, empty diff, kit 14 files, `SHA256SUMS` 13/13 OK (digest
`7574503b…`), `SECURITY_REVIEW_REPORT.md` digest `9ef9ba12…`. The state matched the brief, so
work continued. It was re-checked afterwards: unchanged.

## 2. F-1 remediation and concurrency evidence

The lock state machine now separates acquired / held / gone / stale / ambiguous / publication
error. A vanished lock is retried with a bounded budget and a hard iteration cap. A vanished
record read is `gone`, a vanished owner is `stale` only under the reclaim guard, and a present
but unverifiable record still fails closed. The whole registration is retried at most five
times for "lock could not be acquired safely" only; nothing is registered or stolen on that
path, and the duplicate comparison always runs under the lock.

Deterministic reproduction, same fixture, first `ln` fails like `EEXIST` and leaves nothing:

```
ORIGINAL rc=78  no registry entry   "cannot acquire the instance lock safely"
FIXED    rc=0   1 registry entry    3 ln attempts (retry), lock released
```

Synchronized eight-worker admission on the final code: 10 distinct + 10 same-credential trials
in each of five consecutive rounds (100 trials). Every distinct trial registered all eight;
every same-credential trial accepted exactly one and rejected seven as duplicates; exactly one
registry entry after every trial; no leftovers. Detailed numbers: `IMPLEMENTATION_REPORT.md`.

## 3. F-4 remediation and identity-binding evidence

The resolver is discovered only from the canonical service directory (or `../identity`,
`../../identity`), must be a regular non-symlink file, and its canonical directory must be a
trusted location. `PLATRIXA_IDENTITY_LIB` is refused unless an explicit fixture opt-in is set,
and even then it must be service-local. `finish` follows the same rule.

Verified by tests: external absolute override refused with and without the opt-in; relative
external override refused; symlinked resolver not followed; canonical-equivalent service-local
path accepted; conflicting identity sources fail closed; `finish` cannot touch another
instance's log; no override produced another instance's registry entry, log, lock or status.

## 4. Five assertion replacements

Seven tautological assertions were found (the five reported plus two of the same class) and
replaced with runtime-derived checks: worker IDs, credential paths and the shared slot
directory are parsed from the four real command lines; the slot suite compares the limiter each
worker process actually built. Counter-evidence: forcing `max_slots = 2` fails two checks, and
giving `run` a per-instance slot directory fails the shared-slot check.

## 5. Repeated suite results (final code)

Five consecutive rounds, isolated `env -i`, scratch HOME:

| Round | regression | env/credential | identity | shared slot |
|---|---|---|---|---|
| 1–5 (all) | 156/156 | 58/58 | 68/68 | 15/15 |

All twenty suite executions returned rc=0. Shell syntax (`sh`, `dash`, `bash --posix`),
Python compilation, canary, registry-integrity, identity-conflict, slot-fairness and
lock-ownership checks are included in those suites or were run directly.

## 6. Independent review

The brief requires a reviewer that did not implement the changes. No such reviewer was
available in this environment. A separate, edit-free review pass was made by the same agent:
it re-read the final `run` and `finish`, challenged the state machine, verified the retry
bounds (20 vanish observations, reclaim guard 4 attempts, hard cap `tries + 200`, registration
retries 5), verified same-credential uniqueness under contention, verified the resolver
bounds, checked the replacement assertions, and inspected the diff and manifest.

**This is not an independent review.** Verdict of that pass: CONDITIONAL PASS — no correctness
defect found in the final code, but the independence requirement of Phase 5 is not satisfied,
so the Phase 6 gate is NOT cleared by this report.

## 7. Android / Termux acceptance

Not executed. Phase 6 needs explicit owner approval and a passing independent review. Not
authorized, not run, not claimed. The plan remains in `ANDROID_ACCEPTANCE_COMMANDS.md`.

## 8. Hosted API tenant isolation, quotas, metering

Not executed. Phase 7 needs a separately approved isolated non-production environment. No
production resource or database was contacted. Not claimed.

## 9. Remaining risks and limitations

1. Termux/FUSE hard-link atomicity, real runit supervision and device `/proc` behaviour are
   unverified; only host-side Linux behaviour was measured.
2. The ownership check is simulated with a `stat` stub (root is unavailable).
3. Explicit operator path variables remain configuration and can still point logs, keys,
   locks, status or the slot directory anywhere; this is the reviewed design, unchanged.
4. Resolver discovery is followed by an immediate `source`; write access to the service
   directory is required to change it (that access already owns the service).
5. The kit is untracked and is not installed in the tracked Termux deployment path.
6. The Phase 5 independence gate is unmet (section 6).

## 10. Decision

**CONDITIONAL GO — CONTROLLED NON-PRODUCTION PILOT.**

| Decision | Verdict | Reason |
|---|---|---|
| Four developer interviews / design partners | **GO** | No credential or system access is needed for interviews; the reviewed design is sufficient to discuss. |
| Four developers in non-production | **CONDITIONAL GO** | Host-side evidence is green and reproducible, but there is no independent review and no Android/Termux acceptance. |
| Four production credentials | **NO-GO** | F-1/F-4 fixes are not in any committed deployment path; no device test; no independent review. |
| Four real production job submissions | **NO-GO** | Hosted API tenant isolation, quota and metering are unverified; production access is prohibited. |

### Gates before the next phase

1. An independent reviewer (not the implementer) reproduces the suites and issues PASS.
2. Owner approval for Android execution.
3. Four named runit services, real Termux hard-link test, simultaneous start, one-instance
   restart, shared slot limit, `sv status`, clean shutdown (`ANDROID_ACCEPTANCE_COMMANDS.md`).
4. Owner approval for an isolated non-production hosted environment.
5. Tenant isolation, per-tenant quota, metering and credential revocation tests, all synthetic.
6. The remediation is committed on a separate branch and installed in the tracked Termux path.
7. The kit reports and `SHA256SUMS` are regenerated for that commit.
8. Owner sign-off that the pilot is non-production, with no real customer data.
