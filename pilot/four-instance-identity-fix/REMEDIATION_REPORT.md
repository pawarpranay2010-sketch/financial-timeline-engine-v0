# Remediation Report — C-1, C-2, C-3, H-1

Isolated remediation of four blockers in the additive four-instance identity kit.
Nothing was published, committed, pushed, installed or executed on a device.

| Item | Value |
|---|---|
| Repository | `reconstruction-worktree` |
| Branch | `candidate/platrixa-clean-20261205` (unchanged) |
| HEAD (start) | `734125cc363e81a8a003c441981ed0ba421a84d8` |
| HEAD (end) | `734125cc363e81a8a003c441981ed0ba421a84d8` (unchanged) |
| `git status --short` (start) | `?? pilot/` |
| `git status --short` (end) | `?? pilot/` |
| Tracked files | 906, all unchanged |
| Files in this kit (start) | 11 (91 291 B) |
| Files in this kit (end) | 14 (11 + `test_four_remediation_regression.py`, `REMEDIATION_REPORT.md`, `SHA256SUMS`; see §9) |
| Parent tracked-file diff | 0 lines (`git diff` and `git diff --cached`) |
| Publication / install / device | none |

All changes are confined to `pilot/four-instance-identity-fix/`. The tracked
originals (`device/termux/...`, `scripts/...`) were not modified.

---

## 1. Starting state verification

Verified before any edit, and the pre-remediation copy of the kit was preserved
outside the worktree so that every blocker could be re-demonstrated afterwards.

```console
$ git rev-parse HEAD
734125cc363e81a8a003c441981ed0ba421a84d8
$ git rev-parse --abbrev-ref HEAD
candidate/platrixa-clean-20261205
$ git status --short
?? pilot/
$ git diff | wc -l ; git diff --cached | wc -l
0
0
$ git ls-tree -r --name-only HEAD | wc -l
906
```

Pre-remediation hashes of the four files that were changed:

| File | SHA-256 (before) |
|---|---|
| `service/platrixa-worker/run` | `f4ad102fddae9e8b298f534694fd137c4219d32f9e1ea02e32a81861f17da6f9` |
| `service/platrixa-worker/finish` | `6b06a0f29c2c094cf53a9b43d823ab7f14f7d6fd591728afdda9885515220bcb` |
| `test_four_env_and_credential_isolation.py` | `8c8bf562bce53d5069aa788b1e3fed89669580351436ac1e0fd0b1f74c0f82ad` |
| `test_four_service_identity.py` | `2d1fb94bfbd5db3731109b7025eeb62e5b5e3df787d26874ebada5652dc05b0c` |

Unchanged: `identity/platrixa_instance_identity.sh`
(`bc20edc7c35edbe4a18debd834783822dc23f74ffe1341f28c51d9ffab6cbaab`),
`README.md`, `IDENTITY_DESIGN.md`, `FOUR_INSTANCE_ACCEPTANCE.md`,
`ANDROID_ACCEPTANCE_COMMANDS.md`, `SECURITY_REVIEW_REPORT.md`,
`test_four_process_shared_slot.py` (only its documented content gained a
remediation note; see §9) and the pre-remediation manifest.

### 1.1 Before/after demonstration (the previous failure, and the corrected behaviour)

Each scenario was run twice with the same fixture: once against the preserved
pre-remediation scripts, once against the remediated scripts.

```console
C-1: same effective credential, one file with a trailing newline
  PRE-REMEDIATION  alice rc=0  bob(same key + newline) rc=0  registry=['alice.hash', 'bob.hash']
                   stored=[('alice.hash', '44877a9b7a7d4a56...'), ('bob.hash', 'cfcfaf6f6b1fb5f4...')]
                   sha256(b'PLX_C1_KEY')=44877a9b7a7d4a56... sha256(b'PLX_C1_KEY\n')=cfcfaf6f6b1fb5f4...
  REMEDIATED       alice rc=0  bob(same key + newline) rc=78  registry=['alice.hash']
                   stored=[('alice.hash', '44877a9b7a7d4a56...')]
                   sha256(b'PLX_C1_KEY')=44877a9b7a7d4a56... sha256(b'PLX_C1_KEY\n')=cfcfaf6f6b1fb5f4...
==============================================================================
C-2: named instance whose env file contains INSTANCE=default
  PRE-REMEDIATION  rc=0 registry=['default.hash'] worker_id=android-worker-alice
                   best_effort_log=no
  REMEDIATED       rc=78 registry=[] worker_id=android-worker-alice
                   best_effort_log=no
==============================================================================
C-3: lock path already exists with an incomplete/missing owner record
  PRE-REMEDIATION  lock directory with NO pid file (the mkdir->write window)
                   rc=0 started_worker=True lock_still_present=False
  REMEDIATED       lock file with an empty owner record
                   rc=78 started_worker=False lock_still_present=True
==============================================================================
H-1: alice's script, PLATRIXA_SERVICE_DIR pointing at bob's service
  PRE-REMEDIATION  rc=0 resolved_identity=android-worker-bob refused=False
  REMEDIATED       rc=78 resolved_identity=none refused=True
```

Reading of the pre-remediation results:

* **C-1** — the same effective credential (`PLX_C1_KEY` and `PLX_C1_KEY\n`, which
  the worker both reduce to `PLX_C1_KEY`) registered *twice*: raw bytes were
  hashed, so the two spellings produced two different digests
  (`44877a9b…` vs `cfcfaf6f…`). After the fix, bob is refused with exit 78 and
  only `alice.hash` exists.
* **C-2** — the env file's `INSTANCE=default` reached the registration logic, so
  alice's credential was recorded as `default.hash` and the named-instance
  duplicate policy was skipped entirely (the registration was classified as the
  legacy best-effort default). Paths were already derived, which is why the
  worker id still says alice — the bypass is in the credential policy, not the
  log path. After the fix, the reassignment fails closed and nothing is
  registered.
* **C-3** — a lock directory with no `pid` file (exactly the state the previous
  `mkdir` then `echo $$ >pid` sequence exposed) was classified as stale,
  deleted, and the lock was stolen while the run proceeded. After the fix, the
  same information gap is refused: exit 78, worker not started, lock untouched.
* **H-1** — an unprivileged `PLATRIXA_SERVICE_DIR` made alice's script resolve
  bob's identity (`android-worker-bob`, bob's env, key and registry entry).
  After the fix the override is refused with a diagnostic.

---

## 2. C-1 — one credential normalization contract

### Root cause

`_read_key_file` in `scripts/platrixa_outbound_inference_worker.py` opens the key
file as UTF-8 text and applies `str.strip()`, so `"K"`, `"K\n"` and `"  K  "` are
the *same* credential to the worker. The registry hashed the raw file bytes
(`hashlib.sha256(open(path,"rb").read())`), so those three spellings produced
three different digests and could register as three distinct instances. The
whole F-04 guarantee (one credential per device) was defeated by a trailing
newline.

### Change

`service/platrixa-worker/run:588-620` (`_credential_digest`) implements the
single normalization function and is the only place a digest is produced:

```sh
"$PYTHON" - "$KEY_FILE" <<'PY'
...
value = text.strip()
if not value:            sys.exit(4)
if "\n" in value or "\r" in value: sys.exit(5)
sys.stdout.write(hashlib.sha256(value.encode("utf-8")).hexdigest())
PY
```

It is used for the initial hash; registry-entry comparison
(`run:624-680`) compares digests produced by that same function
(`hmac.compare_digest`), and re-registration during the same run reuses the same
`CRED_HASH`.

### Normalization contract (documented at `run:565-584`)

1. The key file is decoded as UTF-8 — the same read the worker performs.
2. Python `str.strip()` is applied — the same transformation as `_read_key_file`.
3. No case folding, Unicode normalization, truncation or other transformation.
4. The digest is SHA-256 over the UTF-8 encoding of that normalized value.
5. Rejected rather than normalized away: empty after stripping (exit 4), interior
   newline / multi-line (exit 5), NUL byte (exit 6), non-UTF-8 (exit 3).
6. Only digests are persisted, mode 600, under a 700 directory.
7. Comparison is constant-time (`hmac.compare_digest`).
8. Credential values are never passed in arguments, written to the registry, or
   logged; the worker receives `--api-key-file <path>` only.

`default` (legacy) remains best-effort and is never rejected, so an existing
single-instance deployment still starts if the registry is unavailable.

---

## 3. C-2 — resolved identity is immutable across configuration loading

### Root cause

The env file was sourced with `set -a` *after* identity resolution, and `INSTANCE`
/ `SUFFIX` are ordinary shell variables. A line such as `INSTANCE=default` in
`worker-alice.env` therefore reached the F-04 block, which (a) switched the
registry filename to `default.hash`, (b) took the `default` best-effort branch
that never rejects, and (c) skipped the named-instance duplicate check. The
registry directory, `PYTHON` and `REPO_DIR` were equally reachable.

### Change

* Snapshots before sourcing — `run:123-137`: `INSTANCE`, `SUFFIX`, `SERVICE_DIR`,
  the raw `PLATRIXA_CREDENTIAL_REGISTRY_DIR`, `PYTHON`, `REPO_DIR`, `PATH`, `IFS`.
* Post-source verification — `run:485-517`: `_platrixa_guard_protected` compares
  each protected variable with its snapshot and `_platrixa_verify_env_guard`
  fails closed (exit 78) with a diagnostic naming the variable if any differ.
* The registry namespace is taken from the *snapshot*
  (`REGISTRY_DIR="$_PLATRIXA_ID_REGISTRY_DIR"`, `run:585`), never from a value the
  env file can reach.
* Security-critical executables are pinned to absolute paths before the env file
  is evaluated (`run:139-158`), so a function of the same name defined by the env
  file cannot intercept `mkdir`/`ln`/`rm`/`mv`/`chmod`/`cat`/`stat`/`grep`/`sleep`/`id`.
* The lock helpers are re-established after sourcing (`run:519-524`) so a
  same-named function in the env file cannot replace them; the F-04 functions are
  defined after sourcing, so the script's definitions always win.
* `IFS` is restored from the snapshot, and the canonical `PLATRIXA_SERVICE_DIR` is
  exported after resolution (`run:95-97`) so the guard has a single authoritative
  value.

### Residual, stated plainly

POSIX `sh` builtins (`printf`, `test`, `eval`, `unset`) cannot be pinned to a path,
and an env file could define them. A config file that shadows those is out of
scope for C-2, which concerns *reassignment of identity/policy variables*: it
cannot change identity, the registry namespace, the credential policy or the
interpreter used for hashing. The claim that function overrides do not defeat
duplicate detection is tested directly (`C-2` §7, an env file defining `mkdir`,
`mv`, `_credential_is_duplicate` and `_platrixa_lock_try` as no-ops — the
duplicate is still rejected). The env file itself is required to be a
non-symlinked regular file, owner-only, owned by the service UID (F-03).

---

## 4. C-3 — atomic lock acquisition and recovery

### Root cause

`mkdir "$LOCK"` created a visible, empty lock directory, and the owner PID was
written afterwards. Between those two syscalls the lock existed with no owner
record, and the recovery path treated "no PID" as stale: `rm -rf` and re-create.
A peer could therefore delete a *live* lock, and two processes could both
believe they held it (defeating both registry serialization and the
same-instance guard). The registry lock had the same sequence.

### Change

* `_platrixa_lock_try` (`run:289-332`) writes a complete owner record
  (`pid=<pid>`, `start=<proc start time>`) to a private temp file in the lock's
  own directory and publishes it with a single `ln` — a hard link. Link creation
  is atomic and the record is complete the instant the name exists, so there is
  no window in which an incomplete owner record is observable. It then verifies
  that the published path really is its own regular file
  (`_platrixa_lock_is_ours`, `run:270-287`); this specifically prevents
  `ln <tmp> <dir>` from creating a link *inside* an existing directory (the
  previous on-disk format) and falsely reporting success.
* `_platrixa_lock_owner_state` (`run:213-268`) classifies an existing lock as
  `alive`, `stale` or `ambiguous`, using PID liveness plus the recorded start
  time so PID reuse is detected conservatively. A missing, unreadable,
  symlinked, malformed, or token-less record is `ambiguous`.
* `_platrixa_lock_acquire` (`run:370-...`) only reclaims a lock classified
  `stale`; `ambiguous` fails closed (exit 2 → 78) instead of being reported as a
  healthy holder, and waiting is bounded by attempts + sleep.
* `_platrixa_lock_reclaim` (`run:345-368`) serializes recovery with a second lock
  built the same way and re-verifies staleness while holding it, so two
  reclaimers cannot delete the same record twice or a record that became live.
* `_platrixa_lock_release` (`run:334-343`) removes a lock only when the record
  names the current PID; it never deletes an unknown or foreign lock.
* If the filesystem cannot publish with `ln` (or the directory is not writable),
  acquisition fails closed rather than degrading to the old pattern.
* The on-disk form is now `~/.platrixa/locks/worker-<instance>.lock` (a file).
  Registry locks follow the same code path
  (`<registry>.lock`, `<registry>.lock.reclaim`).

### Safety properties and how they are tested

| Property | Mechanism | Test |
|---|---|---|
| Only one process owns a lock | atomic `ln` | C-3 §10, §11 (gate-synchronised) |
| Incomplete record never reclaimable | record published complete | C-3 §2, §5 |
| Malformed/unreadable record never deleted | `ambiguous` → fail closed | C-3 §3, §4, §6 |
| Dead owner recoverable | `/proc` + start token | C-3 §7 |
| PID reuse handled | start-time mismatch → stale | C-3 §8 |
| Foreign/live lock never deleted | release checks PID; reclaim re-verifies | C-3 §1, §9 |
| Bounded waiting | attempts × sleep | C-3 §9 |
| No leftover locks | trap on EXIT, ownership-checked | C-3 §12 |
| Unpublishable filesystem | fail closed | C-3 §13 |

### Limitation — keep in mind, not hidden

Hard-link atomicity was exercised on this container's `ext4`-backed filesystem
only. Android/Termux `$HOME` is normally `ext4`, which supports `ln`, and the
code fails closed if it does not — but **the on-device behaviour of
`ln`/`rename` on the intended Termux storage was NOT RUN** (no device). C-3 stays
conditional on that device check.

---

## 5. H-1 — service identity bound to the real service directory

### Root cause

`SERVICE_DIR="${PLATRIXA_SERVICE_DIR:-$RUN_DIR}"` let any caller replace the
service directory, and therefore the resolved identity, the env/key/status paths
and the registry entry, with no check that both named the same service.
Beginning at alice's script could resolve bob's identity.

### Change

* `run:31-75` and `finish:4-45` canonicalize `$RUN_DIR` with `pwd -P`, resolve any
  override independently, and **refuse the override outright** unless
  `PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE=1`.
* Traversal spellings are rejected before resolution, symlinked overrides are
  rejected, and a non-directory override is rejected.
* The canonical directory is then exported as `PLATRIXA_SERVICE_DIR`
  (`run:95-97`, `finish:75-78`) so `run`, `finish` and the resolver agree on one
  value, and the C-2 guard keeps the env file from moving it.
* Canonicalization failure or an ambiguous result fails closed (exit 78).
* `finish` applies the identical contract, so it cannot rotate another
  instance's log.

### The one documented exception

`PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE=1` exists only for the desktop test
harnesses, which execute the kit's scripts from their repository location against
temporary service directories. It is a deliberate, loudly documented test switch:

* production service files must never set it;
* with it unset, configuration has **zero** influence over the service
  directory — the production path cannot be influenced at all;
* with it set, the override selects the identity (that is the fixture's purpose);
  symlinks, traversal and non-directories are still refused.

Tested both ways: the same override is accepted with the flag (H-1 §9) and
refused without it (H-1 §9, last check).

---

## 6. Regression tests

New suite: `test_four_remediation_regression.py` (121 checks, all driving the real
`run`/`finish` shell scripts through `subprocess`; Python only builds fixtures and
computes the expected digest independently).

Concurrency synchronisation: cases that must interleave are started behind an
explicit gate file — each child is launched as
`sh -c 'while [ ! -e "$1" ]; do sleep 0.01; done; exec sh "$2"'`, and the parent
creates the gate only after every child is alive. Cases that must not rely on the
scheduler instead *construct* the interleaving: the vulnerable state (an empty or
malformed owner record, a lock held by a live process, a live PID with a
mismatched start time) is written directly, so the outcome is deterministic.

Every case uses a fresh temporary `HOME`, synthetic credentials, an explicit
child environment (not inherited), a loopback fake model endpoint and
`https://api.example.invalid`. Nothing is written outside the temp root; no
persistent lock, registry entry or background process is left behind (asserted in
C-3 §10–§12).

### Test inventory

Columns: real code path exercised / shell script invoked / synchronisation /
expected observable result.

| Scenario (check names) | Invariant | Code path | Sync | Expected |
|---|---|---|---|---|
| **C-1 §1** clean credential: run exits 0 · registry digest equals sha256(normalized value) | digest = SHA-256(strip(value)) | `run:588-620`, `_credential_is_duplicate` `run:624` | sequential | exit 0; entry == independently computed digest |
| **C-1 §2** trailing newline: first accepted · duplicate rejected (78) · diagnostic · one entry | `K` and `K\n` are one credential | same | sequential | exit 0 then 78, `already registered`, 1 entry |
| **C-1 §3** surrounding whitespace: accepted · rejected · diagnostic | leading/trailing whitespace is not part of the credential | same | sequential | exit 0 then 78 |
| **C-1 §3b** padded credential: exits 0 · digest is the stripped value's digest | normalization applied before hashing | same | sequential | entry == `sha256(b"plx_c1_padded_value_B2")` |
| **C-1 §4** different credential: both accepted · two entries | distinct credentials still allowed | same | sequential | two distinct entries |
| **C-1 §5** empty / whitespace-only / multi-line / interior-newline: rejected (78) | malformed credentials refused, not normalized | `run:588-620`, `run:700-720` | sequential | exit 78, `empty or multi-line` |
| **C-1 §6** leak canary: exits 0 · argv carries path only · value absent from output/argv/files/registry | no plaintext credential anywhere | the printed command `run:770-790` | sequential | only the key *path* appears |
| **C-1 §7** four spellings of one credential: exactly one accepted · three rejected · one entry | one credential ⇒ one instance, regardless of spelling | `run:588-680` | sequential | 1×exit 0, 3×exit 78 |
| **C-2 §1** `INSTANCE=default`: fails closed · names the variable · no `default.hash` · never reaches best-effort | env file cannot reassign identity | guard `run:485-517` | sequential | exit 78 |
| **C-2 §2** `INSTANCE=bob`: fails closed · names the variable | same | same | sequential | exit 78 |
| **C-2 §3** `SUFFIX=-bob`: fails closed · names the variable | derived suffix immutable | same | sequential | exit 78 |
| **C-2 §4** registry redirect: fails closed · names the variable · redirected dir never created · real registry empty | env file cannot move the registry | `run:123-137`, `run:585` | sequential | exit 78 |
| **C-2 §5** service-dir redirect: fails closed · names the variable | env file cannot move the service directory | guard | sequential | exit 78 |
| **C-2 §6** `PYTHON` / `PATH` change: fails closed · names the variable | security-critical executables immutable | `run:139-158` | sequential | exit 78 |
| **C-2 §7** function overrides (`mkdir`, `mv`, `_credential_is_duplicate`, `_platrixa_lock_try`): first registration succeeds · entry written · duplicate rejected (78) · real duplicate diagnosis | env-file functions cannot defeat the registry | pinned tools + post-source re-establishment | sequential | 0 then 78 |
| **C-2 §8** legitimate configuration: accepted · worker options honoured | valid options preserved | env sourcing `run:474-483` | sequential | exit 0, `--model-timeout 45` |
| **C-2 §9** `INSTANCE=alice` (same value): accepted | restating the truth is not an error | guard | sequential | exit 0 |
| **C-2 §10** default instance: starts · `default.hash` · unsuffixed paths | legacy compatibility preserved | full default path | sequential | exit 0, unsuffixed key/status |
| **C-2 §11** collision attempt leaves the registry untouched | no identity/registry collision | guard + F-04 | sequential | exit 78, registry empty |
| **C-3 §1** live lock: refused (exit 0) · `already holds` · not deleted · record unmodified · no worker started | a live owner is never disturbed | `_owner_state`, `_lock_acquire` | constructed (live PID + real start token) | exit 0, byte-identical lock |
| **C-3 §2** empty owner record: fails closed (78) · `not verifiable` · not deleted · content unchanged | the old incomplete-record window is not reclaimable | `_owner_state` → `ambiguous` | constructed (empty file) | exit 78, file kept |
| **C-3 §3** malformed record: fails closed · not deleted | same | same | constructed | exit 78, file kept |
| **C-3 §4** record without start token: fails closed · not deleted | ownership must be verifiable | same | constructed (`pid=` only) | exit 78, file kept |
| **C-3 §5** legacy directory lock: fails closed · directory not deleted | `ln`-into-directory trick cannot claim the lock | `_lock_try` pre-check + `_lock_is_ours` | constructed (directory) | exit 78, directory kept |
| **C-3 §6** unreadable record: fails closed · not deleted | permission errors are conservative | same | constructed (mode 000) | exit 78; skipped as root |
| **C-3 §7** dead owner: recovered (exit 0) · worker command produced · lock cleaned up | provably dead locks are recoverable | `_lock_reclaim` | constructed (pid 999999999) | exit 0, no lock left |
| **C-3 §8** PID reuse (alive PID, wrong start time): recovered · worker command produced | PID reuse detected conservatively | `_proc_start_token`, `_owner_state` | constructed (live PID + token 1) | exit 0 |
| **C-3 §9** held registry lock: fails closed (78) · bounded under 20s · holder's lock not deleted or modified · no entry written | waiting is bounded; foreign locks untouched | `_registry_lock_acquire` | constructed (live holder) | exit 78 quickly, lock intact |
| **C-3 §10** concurrent same credential: exactly one accepted · three rejected · one entry · no lock/temp leftovers | serialization holds under real concurrency | registry lock + F-04 | gate file, 4 processes | 1×exit 0, 3×exit 78 |
| **C-3 §11** concurrent distinct credentials: all accepted · four entries · all 64-hex · no leftovers | no lost update under concurrency | same | gate file, 4 processes | 4×exit 0 |
| **C-3 §12** normal exit: lock released · restart accepted | clean exit path | `trap release_lock EXIT` | sequential | no lock file remains |
| **C-3 §13** unpublishable lock directory: fails closed · no worker command | no silent degradation | `_lock_try` return 2 | constructed (mode 500 dir) | exit 78; skipped as root |
| **H-1 §1** runit-style invocation: exits 0 · identity from the service directory · per-instance key/status · registry entry | `$0`-derived identity works with no override | `run:31-97` | sequential | exit 0, `android-worker-alice` |
| **H-1 §2** relative invocation from the service directory: exits 0 · identity resolved | runit chdir behaviour | same | sequential (cwd) | exit 0, `android-worker-bob` |
| **H-1 §3** equivalent override spelling: accepted · same identity | identical directory accepted | canonicalization | sequential | exit 0 |
| **H-1 §4** override to another service: refused (78) · diagnostic · other identity never resolved · env never sourced · no command | override cannot select another instance | `run:31-75` | sequential | exit 78 |
| **H-1 §5** symlinked override: refused · diagnostic | symlinks refused | same | sequential | exit 78 |
| **H-1 §6** traversal override: refused · diagnostic | traversal refused | same | sequential | exit 78 |
| **H-1 §7** `finish` with a foreign service directory: refuses (78) · other log not rotated · other log unchanged | `finish` cannot touch another instance's log | `finish:4-45` | sequential | exit 78 |
| **H-1 §8** `finish` in its own directory: exits 0 · rotates its own log | normal path preserved | `finish:75-105` | sequential | exit 0, `.log.1` created |
| **H-1 §9** explicit fixture opt-in: accepted · identity follows the fixture · same override without opt-in refused (78) | the exception is narrow and explicit | `run:37-42` | sequential | exit 0 / exit 78 |

Existing suites retained: `test_four_env_and_credential_isolation.py` (58 checks)
and `test_four_service_identity.py` (44 checks) were **revised only** to (a) pass
`PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE=1` because H-1 now refuses the fixture
override, and (b) expect the lock path `worker-<instance>.lock` instead of
`.lock.d`. No assertion was weakened or removed.
`test_four_process_shared_slot.py` (14 checks) needed no change.

---

## 7. Verification sequence and exact results

Run from the repository root, with the caller's environment scrubbed so no
ambient `PLATRIXA_*` variable can influence a case.

```console
$ cd reconstruction-worktree

# 2. shell syntax (1. static review done by reading the sources)
$ sh -n   pilot/four-instance-identity-fix/service/platrixa-worker/run
$ dash -n pilot/four-instance-identity-fix/service/platrixa-worker/run
$ bash --posix -n pilot/four-instance-identity-fix/service/platrixa-worker/run
$ sh -n   pilot/four-instance-identity-fix/service/platrixa-worker/finish
$ dash -n pilot/four-instance-identity-fix/service/platrixa-worker/finish
$ bash --posix -n pilot/four-instance-identity-fix/service/platrixa-worker/finish
# all exit 0 ("SYNTAX OK"); /bin/sh is dash; shellcheck is not installed

# 3. 4. 5. 6. 7. C-1 / C-2 / C-3 / H-1 focused suites (one file, sectioned)
$ env -i PATH=/usr/bin:/bin:/usr/local/bin HOME=/tmp/reviewer-home \
    python3 pilot/four-instance-identity-fix/test_four_remediation_regression.py
...
RESULT: 121/121 checks passed
RESULT: ALL PASS
# exit 0

# 8. existing identity suite
$ env -i PATH=/usr/bin:/bin:/usr/local/bin HOME=/tmp/reviewer-home \
    python3 pilot/four-instance-identity-fix/test_four_service_identity.py
RESULT: 44/44 checks passed
RESULT: ALL PASS
# exit 0

# 9. existing shared-slot suite
$ env -i PATH=/usr/bin:/bin:/usr/local/bin HOME=/tmp/reviewer-home \
    python3 pilot/four-instance-identity-fix/test_four_process_shared_slot.py
RESULT: 14/14 checks passed
RESULT: ALL PASS
# exit 0

# 10. entire isolated identity suite
$ env -i PATH=/usr/bin:/bin:/usr/local/bin HOME=/tmp/reviewer-home \
    python3 pilot/four-instance-identity-fix/test_four_env_and_credential_isolation.py
RESULT: 58/58 checks passed
RESULT: ALL PASS
# exit 0
```

Total executed: **237 checks, 237 passed**. The two root-only checks
(C-3 §6 unreadable record, C-3 §13 unpublishable directory) print `[SKIP]` only
when `euid == 0`; they ran here (the harness runs unprivileged) and are counted
in the 121.

### 11. Secret-leakage search

* C-1 §6 asserts a canary credential value is absent from stdout/stderr, the
  worker argument vector, every non-key file under the temp `HOME`, and the
  registry.
* The existing 58-check suite asserts the same for four instances.
* Manual review: no `echo`/`log`/`printf` of a credential value exists in `run`;
  the value is read only inside the digest subprocess and compared through
  `hmac.compare_digest` with the digest on the command line (never the value).

### 12. Parent tracked-file integrity

A 906-line SHA-256 manifest of every tracked file was generated from `HEAD` at
the start of the round; `sha256sum -c` over it returned `906` OK and zero
mismatches. The definitive end-state check uses git, which compares the same
content directly against the required commit:

```console
$ git rev-parse HEAD
734125cc363e81a8a003c441981ed0ba421a84d8
$ git rev-parse --abbrev-ref HEAD
candidate/platrixa-clean-20261205
$ git status --short
?? pilot/
$ git diff | wc -l ; git diff --cached | wc -l
0
0
$ git ls-tree -r --name-only HEAD | wc -l
906
```

`git diff` and `git diff --cached` both being empty means all 906 tracked files
are byte-identical to `HEAD`, and the only worktree change is the untracked
additive `pilot/` directory. Nothing outside `pilot/four-instance-identity-fix/`
was created, modified or deleted.

### 13. Unrelated additive files

Unchanged against the pre-remediation manifest:
`identity/platrixa_instance_identity.sh`,
`test_four_process_shared_slot.py`, `FOUR_INSTANCE_ACCEPTANCE.md`,
`ANDROID_ACCEPTANCE_COMMANDS.md`, `IDENTITY_DESIGN.md`, `README.md`,
`SECURITY_REVIEW_REPORT.md` (this round appended a remediation section; the
original review text is intact), and the previous manifest values recorded in §1.

Changed by design: `run`, `finish`, `test_four_env_and_credential_isolation.py`,
`test_four_service_identity.py`. Added: `test_four_remediation_regression.py`,
this report, `SHA256SUMS`.

---

## 8. Remediation mapping

| Finding | Change | Regression test | Result |
|---|---|---|---|
| **C-1** Credential digest normalization mismatch | `run:588-620` single `_credential_digest` using the worker's own UTF-8 + `str.strip()` semantics; empty/multi-line/NUL/non-UTF-8 rejected; digests only, `hmac.compare_digest`; contract documented at `run:565-584` | C-1 §1–§7 (`test_four_remediation_regression.py`) | **FIXED** — 121/121; before/after in §1.1 (`bob` rc 0 → 78) |
| **C-2** Env-file reassignment of instance identity | snapshots at `run:123-137`; `_platrixa_verify_env_guard` `run:485-517` fails closed on any change to `INSTANCE`, `SUFFIX`, `SERVICE_DIR`, `PLATRIXA_SERVICE_DIR`, `PLATRIXA_CREDENTIAL_REGISTRY_DIR`, `PYTHON`, `REPO_DIR`, `PATH`; registry taken from the snapshot; tools pinned `run:139-158`; helpers re-established `run:519-524`; canonical `PLATRIXA_SERVICE_DIR` exported `run:95-97` | C-2 §1–§11 | **FIXED** — `default.hash` written before, exit 78 and empty registry after |
| **C-3** Non-atomic lock initialization and stale-lock race | content-bearing record published by a single `ln` (`_lock_try` `run:289-332`); ownership verified after publish (`_lock_is_ours` `run:270-287`); `alive`/`stale`/`ambiguous` classification (`run:213-268`); reclaim only when stale, serialized by a guard lock (`run:345-368`); bounded acquire (`run:370`); ownership-checked release (`run:334-343`); fail closed if `ln` unavailable | C-3 §1–§13 | **FIXED on this filesystem; CONDITIONAL for Termux** — empty lock stolen before, exit 78 with the lock intact after; device `ln` behaviour NOT RUN |
| **H-1** Unchecked `PLATRIXA_SERVICE_DIR` override | canonical `$RUN_DIR` via `pwd -P`; override refused outright unless `PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE=1` (`run:31-75`, `finish:4-45`); traversal, symlink and non-directory refused; canonicalization failure fails closed; identical contract in `finish` | H-1 §1–§9 | **FIXED** — alice's script resolved bob before, refused with a diagnostic after; `finish` cannot rotate a foreign log |

---

## 9. File inventory after remediation

| File | Status | Notes |
|---|---|---|
| `service/platrixa-worker/run` | changed | C-1, C-2, C-3, H-1; 798 lines |
| `service/platrixa-worker/finish` | changed | H-1; 105 lines |
| `identity/platrixa_instance_identity.sh` | **unchanged** | no change required; the resolver already failed closed |
| `test_four_env_and_credential_isolation.py` | revised | opt-in flag (a) and lock path (b); no assertion weakened; 58 → 58 checks |
| `test_four_service_identity.py` | revised | opt-in flag; lock path; 44 → 44 checks |
| `test_four_process_shared_slot.py` | unchanged | 14 checks |
| `test_four_remediation_regression.py` | **new** | 121 checks |
| `REMEDIATION_REPORT.md` | **new** | this file |
| `SHA256SUMS` | **new** | manifest of the other 13 files in this kit |
| `SECURITY_REVIEW_REPORT.md` | updated | remediation section appended; original review preserved |
| `README.md`, `IDENTITY_DESIGN.md`, `FOUR_INSTANCE_ACCEPTANCE.md`, `ANDROID_ACCEPTANCE_COMMANDS.md` | updated | lock path is now a file; H-1 override rule; C-1/C-2 contract notes |

No tracked file was modified. No file outside this directory was touched.

---

## 10. Remaining findings F-05 – F-15

Unchanged by this round; none is directly implicated by C-1/C-2/C-3/H-1, and none
was reopened or downgraded. From the prior independent review:

| ID | Severity | Status |
|---|---|---|
| M-1 parent-component symlink in the identity-file path | Low | unchanged (not reached by these fixes) |
| M-2 group-readable key mode accepted vs the documented `600|400` policy | Low | unchanged |
| M-3 registry directory not validated before use | Low | unchanged (now also guarded against env-file redirection) |
| L-1 non-numeric `grep -c` treated as 0 in the resolver | Low | unchanged |
| L-2 stale registry entries are undocumented | Low | partially addressed: the C-1 normalization is now documented; entry lifecycle documentation is still outstanding |
| L-3 unsalted SHA-256 as an equality oracle | Low | unchanged; still acceptable for an equality-only local registry |
| L-4 vacuous check / nonexistent `check_ownership_simulation_note` | Low | unchanged in the 58-check suite |
| F-05 – F-10 | as previously reported | unchanged |

---

## 11. Not run (stated as limitations, not passes)

| Item | Why | Status |
|---|---|---|
| Real runit supervision on Android/Termux | no device, no Termux, no runit in this environment | NOT RUN |
| `ln` / hard-link atomicity on the intended Termux storage | no device; verified on this container's ext4 only | NOT RUN (C-3 conditional on it) |
| Real cross-owner file test (env ownership) | requires root; simulated with a `stat` stub | NOT RUN (simulated) |
| Four real model workers over a live network namespace | out of scope; no production access permitted | NOT RUN |
| group-readable `0644` key acceptance / OS-level differing-owner checks | root or device required | NOT RUN |
| C-3 §6 and §13 | print `[SKIP]` only under `euid == 0` | RAN here (unprivileged) |

---

## 12. Gates

* **Gate A — Implementation.** Complete. All changes are inside
  `pilot/four-instance-identity-fix/`; nothing published, committed or pushed.
* **Gate B — Evidence.** This report, the changed-file list, the source changes,
  the new suite and the manifest are presented for owner review. Awaiting review.
* **Gate C — Independent review.** Not performed and not self-approved. The
  revised `run`/`finish` and the new tests require a separate independent review
  before any claim of closure, and C-3 additionally requires the on-device
  hard-link check above.

No phase authorises the next one automatically. No branch, commit, push, PR,
install, device test or production action was performed.
