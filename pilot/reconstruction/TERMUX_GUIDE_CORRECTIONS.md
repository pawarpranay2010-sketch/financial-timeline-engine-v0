# TERMUX GUIDE — CORRECTIONS AND VERIFIED COMMANDS

Branch: `candidate/platrixa-clean-20261205-tools`, based on the published
candidate commit `734125cc363e81a8a003c441981ed0ba421a84d8` (unchanged).

This file exists because the recovered `TERMUX_OWNER_EXECUTION_GUIDE.md` is kept
**byte-identical to the version written during the reconstruction** — it is
evidence, not a working draft — but several of its instructions do not execute
as written. The corrections below are the ones that actually ran here.

## 1. Files on this branch (sha256)

| File | sha256 |
| --- | --- |
| `pilot/reconstruction/tests/tools/android_worker_integration.py` | `73e8887fe86fa83ac04c82b7e8b80f14140194b800bcba6675547f3d631c61cf` |
| `pilot/reconstruction/tests/tools/termux_diagnostics.py` | `67b49aced30aa066d0458ac005529794650db73257d058e0dd48f9e672f094ce` |
| `pilot/reconstruction/TERMUX_OWNER_EXECUTION_GUIDE.md` | `2f32af130a2c040b90b42be4567d387f9db6eeabef92bfa087f5caf68099cb3e` |

Nothing else from `pilot/` was added to this branch.

## 2. What was verified, and with what

| Verification | Result |
| --- | --- |
| `android_worker_integration.py` full run (disposable PostgreSQL + loopback mock model) | `RESULT: PASS (14/14)`, exit 0 |
| `termux_diagnostics.py` against a loopback mock llama-server, `--expect-model default` | `RESULT: PASS (11/11)`, exit 0 |
| `--serve` starts on `127.0.0.1:8099`, `/v1/health` → 200 | confirmed |
| `--serve` output files | `customer.key` 600, `worker.key` 600, `tenant.json` 644 (contains no secret) |
| worker credential shape | 56 bytes, exactly one `:`, **no trailing newline** |
| customer key shape | `plx_`-prefixed, 52 bytes (cannot parse as a worker credential) |
| CLI flags | all read from live `--help`; none invented |
| secrets in the two scripts | none; the only literals are `harness-management-token-not-production`, `harness-visitor-secret-not-production`, `https://app.example.test` |
| non-loopback network targets in the two scripts | none |

Dependencies actually used by the harness: `fastapi uvicorn sqlalchemy
psycopg2-binary pgserver httpx requests python-dotenv`. `termux_diagnostics.py`
is standard-library only plus `requests` (the worker's own dependency).

## 3. Corrections to the recovered guide

| § | As written | Why it fails | Corrected |
| --- | --- | --- | --- |
| 0 | `CANDIDATE_ROOT=$PWD/reconstruction-worktree` | A fresh clone of this branch has no `reconstruction-worktree/`; that directory only existed in the reconstruction machine | `CANDIDATE_ROOT=$PWD` (the clone root *is* the candidate tree) |
| 0 | `python3 -m venv /tmp/plx-venv` | On Debian/Ubuntu without `python3-venv` this fails with `ensurepip is not available` | install `python3-venv` first, or use `virtualenv` |
| 1 | "Only one repository file is needed on the phone" | §3 then tells you to run `pilot/reconstruction/tests/tools/termux_diagnostics.py` on the phone, which that file list does not provide | clone the tools branch on the phone (§4 below); it supplies both the worker and the diagnostics script |
| 1 | `scp <laptop>:<repo>/reconstruction-worktree/scripts/...` | wrong path for a fresh clone | `<clone>/scripts/platrixa_outbound_inference_worker.py` |
| 3/8 | `python pilot/...` then `python ~/platrixa/platrixa_outbound_inference_worker.py` | two different, inconsistent locations for the same repo | one location: `~/platrixa-tools/` on the phone |
| 5 | `ssh -N -T -L 8099:127.0.0.1:8099 <user>@<laptop-LAN-IP>` **from the phone** | requires an SSH *server* on the laptop plus phone→laptop inbound on the LAN. Most laptops run no sshd, and the same guide's §6 `scp` already assumes the *phone* runs sshd — the two halves contradict each other | primary: phone runs `sshd`, laptop connects with `-R 8099:127.0.0.1:8099` (§6 below). The `-L` form remains valid only if the laptop really has sshd |
| 6 | `scp /tmp/plx-android/worker.key <phone>:~/.platrixa/worker.key` | must be `-P 8022` (Termux sshd port, uppercase `-P` for scp), needs the Termux user name, and the destination directory must already exist | `ssh -p 8022 … 'mkdir -p ~/.platrixa'` then `scp -P 8022 …` (§7 below) |
| 6 | `cat > ~/.platrixa/worker.key <<'EOF'` fallback | a heredoc **appends a trailing newline**, and the credential contract accepts no leading/trailing whitespace — this produces exactly the `HTTP 401` the same guide's troubleshooting table warns about | `printf '%s' '<credential>' > ~/.platrixa/worker.key` |
| 4 | `--serve` with no `--bind` | fine, but `--bind 0.0.0.0` would expose the API on the LAN; the tunnel makes that unnecessary | keep the default `127.0.0.1`; never pass `--bind 0.0.0.0` for this test |
| — | — | the job result endpoint needs the **customer** key, and the worker route needs the **worker** credential; mixing them is a 401 by design | §9 below has both, plus the two probes that prove the separation |

Everything else in the recovered guide (worker flags, `Idempotency-Key`
constraints, exit codes 0/1/2/3/130, `termux-wake-lock`, `finish_reason: length`
meaning truncation) matches the code.

## 4. Corrected runbook

### A. Laptop — clone this branch and prove the pipeline without the phone

```bash
git clone --branch candidate/platrixa-clean-20261205-tools --single-branch \
  https://github.com/pawarpranay2010-sketch/financial-timeline-engine-v0.git \
  ~/platrixa-tools
cd ~/platrixa-tools

sudo apt install -y python3-venv          # skip if `python3 -m venv` already works
python3 -m venv .venv
.venv/bin/pip install -q fastapi uvicorn sqlalchemy psycopg2-binary pgserver httpx requests python-dotenv

CANDIDATE_ROOT=$PWD .venv/bin/python pilot/reconstruction/tests/tools/android_worker_integration.py
```

Expected, verified here:

```
[PASS] candidate API answers on loopback — http://127.0.0.1:8099
...
[PASS] another tenant cannot retrieve the job — HTTP 404
{"checks": 14, "failed": 0, "note": "model endpoint was a LOOPBACK MOCK — no hardware, no inference"}
RESULT: PASS (14/14)
```

This step starts a disposable PostgreSQL in a temp directory, a loopback mock
model, and the candidate API on `127.0.0.1:8099`. It creates no durable state.

### B. Laptop — start the non-production API and issue credentials

```bash
cd ~/platrixa-tools
CANDIDATE_ROOT=$PWD HARNESS_API_PORT=8099 \
  .venv/bin/python pilot/reconstruction/tests/tools/android_worker_integration.py \
  --serve --out-dir ~/plx-android
```

Prints the API origin, the tenant id and a ready-made `curl`. Writes
`~/plx-android/customer.key` (600, laptop only), `~/plx-android/worker.key`
(600, goes to the phone), `~/plx-android/tenant.json` (644, no secret). Leave it
running; `Ctrl-C` in this window stops it.

### C. Phone — Termux prerequisites and a clone

```bash
pkg update -y && pkg install -y python openssh curl
pip install requests
termux-wake-lock

git clone --depth 1 --branch candidate/platrixa-clean-20261205-tools \
  https://github.com/pawarpranay2010-sketch/financial-timeline-engine-v0.git \
  ~/platrixa-tools
```

The phone now has `~/platrixa-tools/scripts/platrixa_outbound_inference_worker.py`
and `~/platrixa-tools/pilot/reconstruction/tests/tools/termux_diagnostics.py`.

### D. Phone — start llama-server, then diagnose it

Start llama.cpp (app or Termux build) on `127.0.0.1:11434`, then:

```bash
cd ~/platrixa-tools
python pilot/reconstruction/tests/tools/termux_diagnostics.py \
  --model-url http://127.0.0.1:11434 --expect-model default
```

Expected `RESULT: PASS (11/11)` (verified here against a loopback mock; on the
device the same 11 checks run against the real server). Add
`--api-base-url http://127.0.0.1:8099` once the tunnel from step E is up, and
`--screen-off-wait 90` for the wake-lock check. Stop on any `FAIL`.

### E. Private tunnel — the trap that must be right

The worker refuses plain HTTP to a non-loopback host by design, so the phone
must reach the laptop's loopback through an SSH forward. **The forward must be
opened so that the phone's own `127.0.0.1:8099` is the laptop's `127.0.0.1:8099`.**

**Primary (works on a stock laptop: no sshd needed on the laptop).**

Phone:

```bash
passwd                     # once, sets the Termux user's password
whoami                     # note this name for the laptop commands
sshd                       # Termux sshd listens on 8022
```

Laptop:

```bash
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -R 8099:127.0.0.1:8099 -p 8022 <termux-user>@<phone-LAN-IP>
```

`-R` asks the *phone's* sshd to listen on its loopback (sshd's `GatewayPorts`
default is `no`), so nothing is exposed on the LAN or the internet. Keep the
window open. If `ExitOnForwardFailure` aborts, something already holds 8099 on
the phone — close it and retry.

Verify, in a second phone session:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8099/v1/health   # expect 200
```

**Fallback, only if the laptop runs sshd and the phone may connect to it**
(this is the recovered guide's §5, with its prerequisites made explicit):

```bash
# on the laptop: ensure sshd listens and the firewall allows port 22 on the LAN
# on the phone:
ssh -N -T -o ExitOnForwardFailure=yes -L 8099:127.0.0.1:8099 <laptop-user>@<laptop-LAN-IP>
```

### F. Credential transfer — phone, over the same sshd

```bash
# laptop
ssh -p 8022 <termux-user>@<phone-LAN-IP> 'mkdir -p ~/.platrixa && chmod 700 ~/.platrixa'
scp -P 8022 ~/plx-android/worker.key <termux-user>@<phone-LAN-IP>:~/.platrixa/worker.key
ssh -p 8022 <termux-user>@<phone-LAN-IP> 'chmod 600 ~/.platrixa/worker.key; ls -l ~/.platrixa/worker.key'
```

`scp` uses uppercase `-P` for the port; `ssh` uses lowercase `-p`.

Confirm the shape **without printing the value**:

```bash
ssh -p 8022 <termux-user>@<phone-LAN-IP> \
  "awk -F: 'NF==2{print \"format ok: one colon\"} NF!=2{print \"format BAD: \",NF,\" fields\"}' ~/.platrixa/worker.key; \
   tail -c1 ~/.platrixa/worker.key | od -An -c"
```

`format ok: one colon` and no `\n` in the `od` output. If you must type the
credential by hand, use `printf '%s' '<credential>' > ~/.platrixa/worker.key`
(never a heredoc — it adds a newline and the credential is rejected).

### G. Submit one job (laptop)

```bash
curl -s -X POST http://127.0.0.1:8099/v1/inference-jobs \
  -H 'content-type: application/json' \
  -H "x-platrixa-api-key: $(cat ~/plx-android/customer.key)" \
  -H 'Idempotency-Key: owner-android-job-0001' \
  -d '{"raw_input":"purchased furniture from raj for rs.25000"}'
```

Save `job_id` and `result_id`. The job is `QUEUED`. `Idempotency-Key` must be
16–200 characters of `[A-Za-z0-9._~-]`; `owner-1` is rejected.

### H. Run the worker once (phone)

```bash
cd ~/platrixa-tools
python scripts/platrixa_outbound_inference_worker.py \
  --api-base-url http://127.0.0.1:8099 \
  --api-key-file ~/.platrixa/worker.key \
  --worker-id android-owner-01 \
  --model-url http://127.0.0.1:11434 \
  --model-id default \
  --model-dialect chat \
  --model-timeout 180 \
  --once --verbose
```

Expect `CLAIMED` → generation → `1 job(s) submitted and accepted`, exit `0`.
`--once` processes at most one job and exits, so the phone cannot drain a queue.

Every flag above is present in the worker's real `--help`. Exit `3` means the
credential was refused (wrong tenant, revoked, or a trailing newline) and is
**not** retried.

### I. Read the authoritative result, and prove the tenant boundary (laptop)

```bash
curl -s http://127.0.0.1:8099/v1/jobs/<job_id>     -H "x-platrixa-api-key: $(cat ~/plx-android/customer.key)"
curl -s http://127.0.0.1:8099/v1/results/<result_id> -H "x-platrixa-api-key: $(cat ~/plx-android/customer.key)"
```

The status is the kernel's verdict on the phone's real output. `REVIEW_REQUIRED`
is a legitimate outcome; `422`/`GROUNDING_FAILED` means the model produced
facts the text does not support.

Credential-class separation, from either machine (the tunnel makes the phone
look identical to the laptop):

```bash
# customer key on the worker route -> must be 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8099/v1/worker/jobs/claim \
  -H "x-platrixa-api-key: $(cat ~/plx-android/customer.key)"

# worker credential on the customer route -> must be 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8099/v1/inference-jobs \
  -H 'content-type: application/json' \
  -H "x-platrixa-api-key: $(cat ~/.platrixa/worker.key)" \
  -H 'Idempotency-Key: owner-android-job-0099' \
  -d '{"raw_input":"isolation probe"}'
```

### J. Cleanup

```bash
# phone
rm -f ~/.platrixa/worker.key
pkill sshd                      # stops the Termux sshd you started in step E
# laptop
rm -rf ~/plx-android            # deletes both keys and tenant.json
```

`Ctrl-C` the `--serve` process and close the `ssh` forward. The disposable
database lives in a temp directory owned by that process; when it exits, the
tenant, its key and its worker credential are gone.

## 5. Why this cannot touch production

* Both scripts contain **only** `127.0.0.1` endpoints. The single non-loopback
  string is `https://app.example.test` (a `PLATRIXA_PUBLIC_ORIGIN` value used for
  links, never dialled).
* The harness overwrites `DATABASE_URL` and `PLATRIXA_METERING_DATABASE_URL` with
  a temp-directory PostgreSQL DSN before importing the app, so the candidate API
  has no route to any configured production database.
* It sets harness-only `PLATRIXA_KEY_MANAGEMENT_TOKEN` / `PLATRIXA_VISITOR_HMAC_SECRET`
  values, and pops `PLATRIXA_DEV_API_KEY`.
* It binds the API to `127.0.0.1` and starts the mock model on `127.0.0.1`.
* It creates its own tenant and its own worker credential, so no production
  credential is read, needed or valid against it.
* The phone never sends the credential anywhere but the tunnel, which terminates
  on the laptop's loopback. There is no public tunnel, no Railway variable, no
  deployment and no production job.

### The one inherited-environment caveat

`configure_env()` overwrites the database DSNs and the harness secrets, but it
**does not clear the rest of your shell environment**. If that shell exports
`REDIS_URL`, `RAPIDAPI_HOST`, `RAPIDAPI_ENDPOINT` or financial/AI provider keys,
the child process inherits them. None of those are read on the job-admission or
worker path this harness exercises (`redis_status()` explicitly never connects
at startup; the Redis tracker and provider adapters are reached only by the
live market-data and AI-executive routes, which the harness never calls), so the
run stays loopback-only — verified here by running with a clean environment.
If your shell is an operator shell that sources production values, be explicit:

```bash
env -i HOME="$HOME" PATH="$PATH" \
  CANDIDATE_ROOT=$PWD .venv/bin/python pilot/reconstruction/tests/tools/android_worker_integration.py
```

That is the form in which the 14/14 result above was reproduced on a clean
environment; `env -i` removes the question entirely.
