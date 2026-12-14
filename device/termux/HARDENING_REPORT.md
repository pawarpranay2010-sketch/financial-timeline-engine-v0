# Termux multi-instance hardening — implementation report

Branch: `feat/termux-multiinstance-hardening`
Base: `candidate/platrixa-clean-20261205` (`734125c`)

Desktop-only work. No Android device, no Railway deployment, no production
database or credential was used. Nothing here is Android acceptance evidence.

## What changed

| File | Change |
|---|---|
| `device/termux/service/platrixa-worker/run` | Physical-service-directory identity. The instance comes from the directory that holds the script (`platrixa-worker-<name>`), cross-checked with `instance.id` and `PLATRIXA_WORKER_INSTANCE`. Any conflict exits 78. The identity resolver is discovered only inside the canonical service directory; `PLATRIXA_SERVICE_DIR` and `PLATRIXA_IDENTITY_LIB` are refused. The env file cannot change the identity, the registry location or the security executables. Locks are atomic (`ln` of a complete owner record, PID + start time), stale locks are reclaimed only after proof, malformed locks fail closed. A SHA-256 credential registry (normalized exactly like the worker's `_read_key_file`) refuses one credential on two named instances. |
| `device/termux/service/platrixa-worker/finish` | Same directory-bound identity, so it can only rotate its own instance's log. |
| `device/termux/service/platrixa-worker/platrixa_instance_identity.sh` | New resolver installed next to `run`/`finish`. All present sources must agree. |
| `device/termux/install-termux-service.sh` | Never overwrites silently: a differing installed script or boot hook stops the install (exit 4) until `--update` is given; `--update` keeps `<file>.bak.<UTC>` first. Existing env files are kept. The key of a named instance is compared against every other `worker*.key` on the device by normalized SHA-256 digest and refused (exit 3) on a duplicate. Digest values are never printed. |
| `device/termux/boot/platrixa-worker-boot.sh` | Replaced the fixed `sleep 2` with a bounded retry loop for `runsvdir` and for each service. Reports `started:` / `ERROR:` lines in `~/.platrixa/logs/runsvdir.log`, exits 1 with a clear message on failure. |
| `device/termux/README.md`, `device/termux/worker.env.example` | Document the physical-directory identity contract, multi-instance setup, installer flags/exit codes, backups and boot behaviour. |
| `scripts/platrixa_termux_service_test.py` | Rewritten around a copied service directory; adds identity-contract, override-refusal, env-guard and malformed-lock checks; locks now use the shipped format. |
| `scripts/platrixa_termux_multiinstance_test.py` | Four named instances (alice, bob, carol, dave) plus a duplicate-credential fifth (eve); no `PLATRIXA_WORKER_INSTANCE` is set. |
| `scripts/platrixa_termux_installer_boot_test.py` | New. Isolated installer and boot behaviour tests with disposable fixtures and stub `sv`/`runsvdir`/`curl`. |

## Identity contract

```
$PREFIX/var/service/platrixa-worker-alice/run
  → instance alice → ~/.platrixa/worker-alice.{env,key}, logs/worker-alice.log,
    status/worker-alice.json, locks/worker-alice.lock
shared: ~/.platrixa/slots with PLATRIXA_SLOT_MAX=1
```

Identity sources: directory name, `instance.id` (optional), and
`PLATRIXA_WORKER_INSTANCE` (optional). All present sources must agree, else
exit 78. Only `platrixa-worker` may resolve to `default`.

## Test report (this host, Linux x86_64, no Android)

| Command | Result |
|---|---|
| `python3 scripts/platrixa_termux_service_test.py` | 40/40 checks, exit 0 |
| `python3 scripts/platrixa_termux_multiinstance_test.py` | 22/22 checks, exit 0 |
| `python3 scripts/platrixa_termux_installer_boot_test.py` | 27/27 checks, exit 0 |
| `sh -n` on run, finish, identity resolver, boot hook, installer | 5/5 clean |

Every test asserts that no key value appears in output. Tests use temporary
directories only and remove them afterwards.

## Not verified

* runit behaviour on a real phone (`sv up`, restart storms, `runsvdir` under
  Termux:Boot) — needs the device.
* Four instances running at once on one phone, the device-wide slot cap under
  real load, and screen-off behaviour — needs the device.
* The Android model app and Termux:Boot timing — needs the device.

Desktop fixtures do not count as Android acceptance. Android acceptance stays
BLOCKED until it is measured on a device with Termux and an isolated,
non-production API.
