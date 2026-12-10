# Platrixa Four-Instance Identity Fix (Additive)

This directory is an additive-only implementation and acceptance kit for running
four independent Platrixa Termux workers on one Android device. It does not
modify any tracked repository file.

## Root cause

The multi-instance run/finish scripts derived `INSTANCE` from
`PLATRIXA_WORKER_INSTANCE`, which is normally inherited from the parent shell.
Under runit supervision that variable is not established separately for each
service, so a named service could accidentally resolve to `default` or inherit
another instance's identity.

## Design summary

Each service directory now carries its own identity in `instance.id`. The additive
`run` and `finish` scripts resolve identity before deriving any path:

1. service directory name (`platrixa-worker-<name>`);
2. `$SERVICE_DIR/instance.id`;
3. `PLATRIXA_WORKER_INSTANCE`, only if explicitly set.

All present sources must agree. Missing identity fails for any service that is not
the original default service directory. Invalid names, conflicting sources, path
traversal, and a named service resolving to `default` fail closed with exit 78.

Per-instance derived paths:

- env file: `~/.platrixa/worker-<instance>.env`
- key file: `~/.platrixa/worker-<instance>.key`
- log file: `~/.platrixa/logs/worker-<instance>.log`
- status file: `~/.platrixa/status/worker-<instance>.json`
- process lock: `~/.platrixa/locks/worker-<instance>.lock` (a content-bearing file, not a directory)

Shared across all instances:

- model endpoint: `http://127.0.0.1:11434`
- slot directory: `~/.platrixa/slots`
- slot max: `1`
- slot wait policy: unchanged

## Compatibility

The original single-instance default service remains compatible: a service
directory named `platrixa-worker` with no `instance.id` resolves to `default`
and uses the original un-suffixed paths.

## Security assumptions

- Credentials are never placed in service scripts, logs, process arguments, or
  test output. Workers receive the API key by file path only.
- Identity names are restricted to `[A-Za-z0-9][A-Za-z0-9_-]{0,31}`.
- Identity-file overrides must stay inside the service directory.
- No production endpoint, credential, database, or deployment is touched by this
  kit.

## Known limitations

- Real runit supervision on Android was not executed in this environment.
- Real model, real device, and network-namespace checks remain outstanding.
- The additive scripts are copies; the tracked originals are intentionally
  unchanged.

## Remediation round (C-1, C-2, C-3, H-1)

Four blockers from the independent review are addressed inside this directory.
See `REMEDIATION_REPORT.md` for the evidence and `SHA256SUMS` for the manifest.

- **C-1 — credential normalization.** The registry digests the same normalized
  value the worker uses (UTF-8 text, `str.strip()`), so `K`, `K\n` and `  K  `
  are one credential. Empty, multi-line, NUL and non-UTF-8 key files are
  rejected. Only digests are stored; comparison is constant-time.
- **C-2 — immutable identity.** `INSTANCE`, `SUFFIX`, `SERVICE_DIR`,
  `PLATRIXA_SERVICE_DIR`, `PLATRIXA_CREDENTIAL_REGISTRY_DIR`, `PYTHON`,
  `REPO_DIR` and `PATH` are snapshotted before the env file is sourced. If the
  env file sets or changes any of them, `run` fails closed with exit 78 and a
  diagnostic naming the variable. A named instance can no longer be turned into
  `default`.
- **C-3 — atomic locks.** Locks are published with a single `ln` of a complete
  owner record (`pid`, process start time), so an incomplete record is never
  visible. Recovery only reclaims a lock proven `stale`; missing, unreadable,
  symlinked or malformed records are `ambiguous` and fail closed without being
  deleted. If hard links are unavailable the script fails closed.
- **H-1 — service directory binding.** The service directory comes from the
  script's own location. `PLATRIXA_SERVICE_DIR` is refused unless an isolated
  test fixture sets `PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE=1`; that switch is for
  the desktop harnesses only and must never appear in a production service file.
  `finish` applies the same rule, so it cannot rotate another instance's log.
