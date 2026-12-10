# Android Termux Four-Worker Acceptance Report

Date: 2026-12-10
Verdict: **BLOCKED — NOT PASS**

This report records an Android/Termux acceptance attempt for four independent
Platrixa worker instances. The attempt could not run on a real device. Every
device test is marked BLOCKED. No result in this file is device evidence.

## 1. Device and Termux environment

No Android device is reachable from the environment where this work ran.

Facts measured on the executing host:

| Check | Command | Result |
|---|---|---|
| OS kernel | `uname -a` | `Linux cbctrlxgg6 4.19.0-gvisor ... x86_64` |
| Architecture | `uname -m` | `x86_64` (not `aarch64`) |
| Termux marker | `echo "${TERMUX_VERSION:-unset} ${PREFIX:-unset}"` | `unset unset` |
| Termux data dir | `ls /data/data/com.termux` | `No such file or directory` |
| Android debug bridge | `command -v adb` | not found |
| runit supervisor | `command -v sv runsvdir` | not found |
| Termux tooling | `command -v termux-info` | not found |
| Model server | `curl http://127.0.0.1:{8080,8000,11434,5000}/health` | no listener (code `000`) |
| Listening sockets | `ss -ltn` | only `22022` (workspace agent), no model port |
| Host resources | `free -m`, `df -h` | 4096 MB RAM, 6.9 GB free (container, not the phone) |

No SSH host, serial device, or adb endpoint for the phone is configured in this
workspace (`~/.ssh/known_hosts` has no device entry; no `adb connect` target is
recorded anywhere in `device/`, `pilot/`, or `plx-impl/`).

Consequence: Termux version, device architecture (arm64 assumed, unverified),
installed Python/Git/runit versions, free RAM and storage on the phone, the real
llama.cpp health response, and the actual loaded model ID are all **unknown**.

Phase 1 (Android readiness) is BLOCKED in full. Nothing was installed on any
device, and no existing Termux directory (`~/platrixa-tools`,
`~/platrixa-candidate`, `~/platrixa-test-db`) was read, changed, or removed.

## 2. Source commit tested

- Git root of this workspace: the chat workspace repository (bare repo
  `/workspace/repo.git`).
- Working branch: `feat/platrixa-s1-s6-reliability`
- HEAD: `67ec47fbdd0a38ccf5ab69ecee5bedc8a505622b`
- Reviewed base of the fix: `734125cc363e81a8a003c441981ed0ba421a84d8`
  (branch `candidate/platrixa-clean-20261205`).
- Fix location: `plx-impl/wt/pilot/four-instance-identity-fix/` (untracked in
  the workspace before this task).
- Published branch for this work:
  `feat/platrixa-four-instance-android-acceptance`, created from the workspace
  HEAD `67ec47fbdd0a38ccf5ab69ecee5bedc8a505622b`. The kit is additive, so the
  branch changes no tracked file.

Only the desktop suites ran against HEAD `67ec47f`. No device ran any commit.

## 3. Android installation path

None. No acceptance directory was created on a device.

The planned, unused layout was:

- services: `$PREFIX/var/service/platrixa-worker-developer-0{1..4}`
- env files: `~/.platrixa/worker-developer-0{1..4}.env`
- key files: `~/.platrixa/worker-developer-0{1..4}.key`
- status: `~/.platrixa/status/worker-developer-0{1..4}.json`
- logs: `~/.platrixa/logs/worker-developer-0{1..4}.log`
- locks: `~/.platrixa/locks/worker-developer-0{1..4}.lock`
- shared: `~/.platrixa/slots`, slot max `1`, model `http://127.0.0.1:11434`

This path is a plan, not evidence.

## 4. Four service identities and states

| Identity | Tenant (planned) | Credential (planned) | Service state |
|---|---|---|---|
| developer-01 | synthetic test tenant 01 | synthetic test key 01 | BLOCKED — not installed |
| developer-02 | synthetic test tenant 02 | synthetic test key 02 | BLOCKED — not installed |
| developer-03 | synthetic test tenant 03 | synthetic test key 03 | BLOCKED — not installed |
| developer-04 | synthetic test tenant 04 | synthetic test key 04 | BLOCKED — not installed |

No identities were provisioned. No credentials were created, read, or printed.

## 5. Test matrix

Desktop checks are listed for completeness. They do not replace device checks.

| # | Requirement | Device result | Supporting desktop result |
|---|---|---|---|
| 1 | Four services start under real runit | BLOCKED | simulated supervisor: PASS |
| 2 | Four distinct identities reported | BLOCKED | `test_four_service_identity`: PASS 68/68 |
| 3 | Independent status and logs | BLOCKED | per-instance paths: PASS |
| 4 | All four poll a non-production API | BLOCKED | not tested (no API reachable) |
| 5 | No cross-developer job or credential access | BLOCKED | paths/digests isolated: PASS |
| 6 | No identity collision or shared per-instance state | BLOCKED | `test_four_remediation_regression`: PASS 156/156 |
| 7 | Device-wide limiter caps inference at 1 | BLOCKED | `test_four_process_shared_slot`: PASS 15/15 |
| 8 | Queue fairness and progress | BLOCKED | FIFO order: PASS (simulated) |
| 9 | Restart does not corrupt another worker | BLOCKED | restart cases: PASS (simulated) |
| 10 | Stopped worker does not block others | BLOCKED | stop/reclaim cases: PASS (simulated) |
| 11 | Lock contention and stale-lock recovery | BLOCKED | race and stale cases: PASS (simulated) |
| 12 | Invalid credentials rejected | BLOCKED | rejection cases: PASS (simulated) |
| 13 | No impersonation through environment changes | BLOCKED | C-2 immutable identity: PASS |
| 14 | Survives screen-off period | BLOCKED | not testable |
| 15 | Non-production API and disposable DB verified | BLOCKED | no endpoint available |

Suite counts from this run (desktop, HEAD `67ec47f`, one round):

- `test_four_remediation_regression.py`: 156/156, exit 0
- `test_four_env_and_credential_isolation.py`: 58/58, exit 0
- `test_four_service_identity.py`: 68/68, exit 0
- `test_four_process_shared_slot.py`: 15/15, exit 0
- total 297/297 checks, all exit 0

## 6. Evidence for identity separation

Desktop only. The fixed `run` and `finish` resolve identity from the canonical
service directory (`instance.id`), refuse conflicting sources, refuse a named
service that resolves to `default`, and refuse `PLATRIXA_IDENTITY_LIB` unless
`PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE=1` is set by a service-local test fixture.
All ten mandatory binding cases pass. No device evidence exists.

## 7. Evidence for shared model-slot behaviour

Desktop only. Four worker processes print their real slot directory and `--slot-max`
value, never exceed one slot in total, keep arrival order, prune dead waiters,
reclaim a stopped worker's slot, and refuse foreign release. No device evidence
exists; the real llama.cpp server was never contacted.

## 8. Restart and failure-recovery evidence

Desktop only. Covered cases: one worker stops, one worker restarts, invalid
credential, two workers compete for the slot, concurrent distinct-identity
admission, duplicate identity admission, lock disappearance during acquisition,
unreadable or malformed owner record, and loss of access to the worker's own
service configuration. Each fails closed without touching another instance.
No device evidence exists.

## 9. Resource usage and performance

Not measured on a device. The container figures in section 1 are irrelevant to
phone capacity. Inference throughput, memory pressure, thermal behaviour, and
battery cost remain unknown for four concurrent workers on one phone.

## 10. Android lifecycle limitations

Known and still unmeasured on a device:

- Android may kill Termux processes when the app is backgrounded, so runit
  supervision can stop without an error.
- Termux wake-lock and battery-optimisation settings decide whether workers keep
  running with the screen off.
- The shared storage (FUSE) may not support hard links, which the lock protocol
  needs. The script fails closed if hard links fail, but this was never tried on
  the device.
- Phone sleep can suspend the local model server, so a slot can appear held by a
  live but frozen process.
- No screen-off survival period was observed.

## 11. Known unresolved defects and gaps

1. No Android device access from this environment. This is the blocking defect.
2. `device/termux/service/platrixa-worker/{run,finish}` (the tracked installable
   copies) still contain the original code. The fix lives only in this additive
   kit, so a device install from the tracked path would still carry F-1 and F-4.
3. Phase 3 is blocked: no isolated non-production API or disposable database was
   available, and production was not used.
4. Independent review by a non-implementing reviewer is still outstanding.
5. Hard-link atomicity, real runit supervision, and cross-owner behaviour remain
   unverified on the device.

## 12. Verdict

**BLOCKED — NOT PASS.**

No real-device acceptance was performed. Four workers were never started on the
phone. This kit must not be described as four-developer ready, and no developer
was onboarded.

To clear the block, run `ANDROID_ACCEPTANCE_COMMANDS.md` on the phone itself and
record `sv status`, per-instance logs, distinct identity output, slot behaviour,
and restart results. Then replace this verdict with the measured result.
