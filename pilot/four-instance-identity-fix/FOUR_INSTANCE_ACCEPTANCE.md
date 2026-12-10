# Four-Instance Acceptance

## Executed desktop tests

- `test_four_service_identity.py`: 44/44 passed.
  - Four realistic service directories resolve distinct identities.
  - Run and finish use the same per-instance identity.
  - Env, key, status, log, and lock paths are distinct.
  - All four share one slot directory and `slot-max=1`.
  - Missing, invalid, conflicting, default-resolving, and escaping identities fail closed.
  - Duplicate worker IDs and credential paths are detectable.
  - No credential value appears in command output.
- `test_four_process_shared_slot.py`: 14/14 passed.
  - Four independent processes never exceed one slot.
  - FIFO arrival order is preserved.
  - Dead waiters are pruned.
  - A stopped worker's slot is reclaimed.
  - Foreign slot release is refused.
  - Independent slot directories do not interfere.
- `test_four_remediation_regression.py`: 121/121 passed.
  - C-1: trailing newline, surrounding whitespace and padded spellings of one
    credential register once; the stored digest equals the normalized value's
    digest; empty, multi-line, interior-newline and non-UTF-8 keys are rejected.
  - C-2: env-file reassignment of `INSTANCE`, `SUFFIX`, the service directory,
    the registry directory, `PYTHON` or `PATH` fails closed; legitimate worker
    options are still honoured; the default instance stays compatible.
  - C-3: a live lock is never deleted or modified; empty, malformed, token-less,
    unreadable and legacy-directory locks are never reclaimed; dead owners and
    PID reuse are recovered; waiting is bounded; concurrent registration admits
    exactly one winner; no lock or temp file is left behind.
  - H-1: `$0`-derived identity works with no override; a foreign override is
    refused; symlinked and traversal overrides are refused; `finish` cannot
    rotate another instance's log.

## Four-instance isolation matrix

| Property | alice | bob | carol | dave | Shared |
|---|---|---|---|---|---|
| Identity | alice | bob | carol | dave | no |
| Worker ID | android-worker-alice | android-worker-bob | android-worker-carol | android-worker-dave | no |
| Env file | worker-alice.env | worker-bob.env | worker-carol.env | worker-dave.env | no |
| Key file | worker-alice.key | worker-bob.key | worker-carol.key | worker-dave.key | no |
| Log file | worker-alice.log | worker-bob.log | worker-carol.log | worker-dave.log | no |
| Status file | worker-alice.json | worker-bob.json | worker-carol.json | worker-dave.json | no |
| Lock file | worker-alice.lock | worker-bob.lock | worker-carol.lock | worker-dave.lock | no |
| Model URL | same | same | same | same | yes |
| Slot directory | same | same | same | same | yes |
| Slot max | 1 | 1 | 1 | 1 | yes |

## Negative-test evidence

- Missing identity configuration: exit 78.
- Invalid identity: exit 78.
- Conflicting identity sources: exit 78.
- Named service resolving to `default`: exit 78.
- Identity file escaping service directory: exit 78.
- Duplicate worker IDs: detected by configuration validation.
- Duplicate credential paths: detected by configuration validation.

## Simulated vs physical

The tests above are desktop simulations using temporary directories and fake
runit prerequisites. They are not physical Android acceptance. No real runit
supervisor, real model, or Android device was used.
