# Platrixa — Termux worker supervision (S2 + M7/M8)

This directory contains the reproducible, device-side service definition for the
outbound inference worker. Nothing here runs on Railway, and nothing here starts
the Android model app.

```
device/termux/
  boot/platrixa-worker-boot.sh                   → ~/.termux/boot/  (Termux:Boot)
  service/platrixa-worker/run                    → $PREFIX/var/service/platrixa-worker[-INSTANCE]/
  service/platrixa-worker/finish                 → $PREFIX/var/service/platrixa-worker[-INSTANCE]/
  service/platrixa-worker/platrixa_instance_identity.sh
                                                 → $PREFIX/var/service/platrixa-worker[-INSTANCE]/
  worker.env.example                             → ~/.platrixa/worker[-INSTANCE].env
  install-termux-service.sh                      installs the four assets above
```

## What this does and does not do

| | |
|---|---|
| Supervises the worker with runit | **yes** |
| Refuses to start on bad config / insecure key file | **yes** |
| Waits for `http://127.0.0.1:11434/v1/models` before starting | **yes**, bounded |
| Prevents a duplicate worker (atomic PID-aware lock, stale-lock recovery) | **yes** |
| Keeps one credential per instance (runtime registry + installer check) | **yes** |
| Bounded restart backoff + per-instance log rotation | **yes** (`finish`) |
| Starts the Android model app | **no** — it has no documented boot receiver |
| Starts Termux itself | **no** — Termux:Boot starts Termux after unlock |
| Contains or prints the API key | **never** — the key lives in `~/.platrixa/worker[-INSTANCE].key` |

The worker additionally re-checks model readiness before **every** claim (S1),
so even a model that dies after the service started cannot burn a job's retry
budget: the worker simply stops claiming until the endpoint answers again.

## Instance identity comes from the service directory

ONE INSTANCE = ONE TENANT = ONE PHYSICAL SERVICE DIRECTORY.

The identity of a running worker is the name of the service directory that
holds its `run` script:

| Service directory | Instance | Env file | Key file | Log | Status file |
|---|---|---|---|---|---|
| `platrixa-worker` | `default` | `worker.env` | `worker.key` | `worker.log` | `worker.json` |
| `platrixa-worker-alice` | `alice` | `worker-alice.env` | `worker-alice.key` | `worker-alice.log` | `worker-alice.json` |

`run` and `finish` derive the instance from their own directory. They also
read `instance.id` (optional, must agree) and `PLATRIXA_WORKER_INSTANCE` (must
agree if it is set). A disagreement fails closed with exit 78. A directory
name that is neither `platrixa-worker` nor `platrixa-worker-<name>` also fails
closed.

Two instances therefore cannot share a credential, a lock or a log by
accident. The only shared path is the device-wide slot directory
`~/.platrixa/slots` with `PLATRIXA_SLOT_MAX=1`.

`PLATRIXA_SERVICE_DIR` and `PLATRIXA_IDENTITY_LIB` are refused: configuration
cannot point a service at another service's directory or resolver. Only an
isolated test fixture may set `PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE=1` or
`PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE=1`. The credential registry lives at
`~/.platrixa/credential-registry` and holds SHA-256 digests only.

## One-time device setup

Run these **inside Termux** on the phone:

```sh
pkg update
pkg install python curl runit termux-api
# Termux:Boot must also be installed from F-Droid and opened once.

# 1. Clone the repository (any private location is fine).
cd "$HOME"
git clone https://github.com/pawarpranay2010-sketch/financial-timeline-engine-v0.git platrixa
cd platrixa

# 2. Put THIS INSTANCE's worker credential ('<tenant_id>:<secret>', issued by
#    the owner plane) in the protected file (paste it at the prompt; it is
#    never echoed into shell history by this form).
mkdir -p "$HOME/.platrixa"
read -r -s -p "tenant API key: " KEY; printf '%s' "$KEY" > "$HOME/.platrixa/worker.key"; unset KEY
chmod 600 "$HOME/.platrixa/worker.key"

# 3. Configure the service environment.
cp device/termux/worker.env.example "$HOME/.platrixa/worker.env"
chmod 600 "$HOME/.platrixa/worker.env"
nano "$HOME/.platrixa/worker.env"     # set PLATRIXA_REPO_DIR to this clone

# 4. Install the runit service and the boot hook (does NOT start anything).
sh device/termux/install-termux-service.sh
```

## Add a second instance

Each extra instance is a separate tenant with a separate credential:

```sh
# A credential for alice — never a copy of worker.key.
read -r -s -p "alice tenant API key: " KEY; printf '%s' "$KEY" > "$HOME/.platrixa/worker-alice.key"; unset KEY
chmod 600 "$HOME/.platrixa/worker-alice.key"

sh device/termux/install-termux-service.sh --instance alice
nano "$HOME/.platrixa/worker-alice.env"   # unique PLATRIXA_WORKER_ID, same slot dir/cap
sv up platrixa-worker-alice
```

The installer checks the new key against **every** other `worker*.key` on the
device, not only the default key. It compares SHA-256 digests of the
whitespace-normalized value (the same normalization the run script and the
worker use) and exits 3 on a duplicate. The value is never printed.

The runtime enforces the same rule through `~/.platrixa/credential-registry`,
so an instance that shares a credential is refused with exit 78 even if the
installer check is bypassed.

## Installer flags and exit codes

```
--instance NAME   target instance (default: the legacy "default" instance)
--start           also run `sv up platrixa-worker[-NAME]`
--dry-run         print the commands instead of running them
--update          replace a changed installed file, keeping a backup
```

| Exit | Meaning |
|---|---|
| 0 | installed, or everything already identical |
| 2 | bad argument, or not running inside Termux, or a required tool is missing |
| 3 | the key file duplicates another instance's credential (not installed) |
| 4 | an installed script or the boot hook differs; re-run with `--update` |

An existing installed file is **never** overwritten silently. `--update` first
copies it to `<file>.bak.<UTC timestamp>` (for example
`run.bak.20261214T101500Z`). An existing env file is kept as it is.

The installer creates `worker[-NAME].env` only when it is absent. It never
writes, prints, or asks for the API key.

## Boot hook behaviour

`~/.termux/boot/platrixa-worker-boot.sh` starts ONE `runsvdir` over
`$PREFIX/var/service`, then starts every installed `platrixa-worker*` service.
It does not use a fixed sleep:

* it waits for `runsvdir` with a bounded retry loop
  (`PLATRIXA_BOOT_SUPERVISOR_ATTEMPTS`, default 40 × 1s);
* it retries each service (`PLATRIXA_BOOT_SERVICE_ATTEMPTS`, default 10 × 1s);
* it writes `started: ...` or `ERROR: ...` lines to
  `~/.platrixa/logs/runsvdir.log`;
* it exits 1 and prints the failure when the supervisor or any service could
  not be started.

Confirm the model server is up **before** starting a worker:

```sh
curl -s http://127.0.0.1:11434/v1/models
# must list the id you set as PLATRIXA_WORKER_MODEL_ID (e.g. "default")
```

## Start / stop / status (per instance)

```sh
sv up platrixa-worker             # default instance
sv up platrixa-worker-alice       # named instance
sv status platrixa-worker-alice   # run / down / restarts
sv down platrixa-worker-alice     # stop
sv restart platrixa-worker-alice  # after editing worker-alice.env
tail -f ~/.platrixa/logs/worker-alice.log
```

On the very first run a worker may sit on:

```
model endpoint not ready at http://127.0.0.1:11434/v1/models (attempt 1/60); waiting 2s
```

until the Android model app is started and has loaded the GGUF. That is
expected; it is not a crash.

## Recovery procedures

| Symptom | Action |
|---|---|
| `sv status` shows `down` | `sv up platrixa-worker[-NAME]`; read the log first |
| Log shows `missing env file` / `missing API key file` | restore the file, `chmod 600`, then `sv restart platrixa-worker[-NAME]` |
| Log shows `refusing a key file with permissions` | `chmod 600 ~/.platrixa/worker[-NAME].key` |
| Log shows `this worker credential is already registered` | issue a new credential for this instance; never copy another key |
| Log shows `conflicting identity sources` | check the directory name, `instance.id` and `PLATRIXA_WORKER_INSTANCE`; all must agree |
| Log shows `model endpoint never became ready` | start the Android model app and load the model; the next restart attempt picks it up |
| Worker claims but every model call 503s | the app's single inference slot is busy/loading; wait for `/v1/models` and check the app UI |
| Two workers of the SAME instance suspected | `run` refuses the duplicate and logs `not starting a duplicate`; check `sv status` and `ps -A -o pid,args \| grep -i platrixa` |
| Installer exits 4 | inspect the backup candidates, then re-run with `--update` |
| After a reboot, no worker | read `~/.platrixa/logs/runsvdir.log` first; then check Termux:Boot is installed, start the model app and `sv up platrixa-worker[-NAME]` |

## Uninstall one instance

```sh
sv down platrixa-worker-alice
rm -rf "$PREFIX/var/service/platrixa-worker-alice"
# the shared boot hook stays while other instances exist
# keep ~/.platrixa/worker-alice.key unless you intend to revoke it server-side
```

## Verified vs unverified

Verified by desktop tests in this repository (no device): shell syntax,
physical-directory identity resolution and conflict refusal, env validation,
key-permission refusal, credential distinctness at runtime and at install,
readiness wait/recovery, print-command contract, secret redaction, duplicate
refusal, stale-lock recovery, malformed-lock refusal, finish backoff, log
rotation, installer backup/update behavior, and boot-hook bounded retries with
failure reporting.

**Not verified here:** actual runit behaviour on the phone, Termux:Boot timing,
the Android model app's own lifecycle, real multi-instance load on one device,
and a real screen-off soak. Those require the device. Desktop fixtures do not
count as Android acceptance.
