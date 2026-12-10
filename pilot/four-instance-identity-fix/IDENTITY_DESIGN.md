# Identity Design

## Exact service identity contract

The instance name is resolved by `identity/platrixa_instance_identity.sh`:

- Source 1: service directory basename.
  - `platrixa-worker` -> `default`
  - `platrixa-worker-<name>` -> `<name>`
- Source 2: `$SERVICE_DIR/instance.id`, containing exactly one safe instance
  name.
- Source 3: `PLATRIXA_WORKER_INSTANCE`, only when explicitly set.

All present sources must resolve to the same value. The final value must match
`[A-Za-z0-9][A-Za-z0-9_-]{0,31}`. `default` is valid only for the original
default service.

## How run and finish resolve the same identity

Both additive scripts:

1. derive `SERVICE_DIR` from their own script location (canonicalized with
   `pwd -P`); `PLATRIXA_SERVICE_DIR` is refused unless an isolated test fixture
   sets `PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE=1`;
2. source the same identity resolver;
3. derive `SUFFIX` from the same `INSTANCE`;
4. derive the same `worker-<instance>.log` path.

`run` uses the identity for lock, env, key, status, log, and slot paths.
`finish` uses the same identity for log rotation and backoff. Neither script
falls back to `default` for a named service.

## Failure behavior

- Missing identity for a non-default service: exit 78.
- Invalid identity: exit 78.
- Conflicting sources: exit 78.
- Named service resolving to `default`: exit 78.
- Identity file outside the service directory: exit 78.
- `finish` returns 78 on identity failure and does not rotate an unknown log.

## Restart behavior

Under runit, the service directory path is stable across restarts. Because
identity is read from `instance.id` in that directory, a restart resolves the
same instance without depending on the supervisor's environment. The process
lock is per-instance, so a restart of one instance does not affect another.

## Immutable resolved identity (C-2)

Identity is resolved before the per-instance env file is sourced. The resolved
value, its suffix, the service directory, the credential-registry directory,
the Python interpreter and the repository directory are snapshotted, and the
env file is sourced afterwards. Any difference between a snapshot and the value
reaching the registration logic fails closed with exit 78 and a diagnostic
naming the protected variable.

Consequences:

- A named instance cannot be reclassified as `default` by configuration, so the
  named-instance duplicate policy cannot be skipped and `default.hash` cannot be
  written in its place.
- The credential-registry location cannot be redirected, so duplicate
  enforcement cannot be pointed at an empty directory.
- The interpreter used to hash and compare credentials cannot be replaced, and
  the executables used by the registration logic are pinned to absolute paths
  resolved before the env file is read.

Legitimate worker configuration (`PLATRIXA_API_BASE_URL`,
`PLATRIXA_WORKER_ID`, `PLATRIXA_WORKER_MODEL_*`, and the other documented
worker options) is unaffected and still read from the env file.

## Service directory binding (H-1)

The service directory is derived from `$0`. An override is canonicalized
independently and is refused when it is a symlink, when it uses a traversal
spelling, when it is not a directory, or when the opt-in fixture switch is
absent. `run` and `finish` share the same contract, so neither can be pointed at
another instance's service directory (and `finish` cannot rotate another
instance's log).

## Lock protocol (C-3)

The per-instance lock is `~/.platrixa/locks/worker-<instance>.lock`, a regular
file holding `pid=<pid>` and `start=<process start time>`, published atomically
with `ln`. Registry locks use the same code path
(`<registry>.lock`, `<registry>.lock.reclaim`). A lock is reclaimed only when its
owner record is complete, valid and provably dead (including PID reuse, detected
by a start-time mismatch). Anything else fails closed rather than being deleted.
