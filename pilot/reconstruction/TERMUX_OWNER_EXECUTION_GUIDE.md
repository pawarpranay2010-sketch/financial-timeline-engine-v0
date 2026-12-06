# TERMUX OWNER EXECUTION GUIDE — real phone, non-production API

Candidate: `734125cc363e81a8a003c441981ed0ba421a84d8`

Everything here runs on **your** laptop and **your** phone. It never touches
Railway, production data, a production credential or the public internet. The
API is the candidate code on your laptop against a disposable database; the
model is your phone's own llama.cpp.

> **Do not copy `device/termux/worker.env.example` for this test.** That file
> points at the production host and describes the production worker. This guide
> uses the candidate's non-production setup.

---

## 0. First, prove the pipeline without the phone (2 minutes)

On the laptop, from the repository root:

```bash
python3 -m venv /tmp/plx-venv
/tmp/plx-venv/bin/pip install -q fastapi uvicorn sqlalchemy psycopg2-binary pgserver httpx requests python-dotenv

CANDIDATE_ROOT=$PWD/reconstruction-worktree \
  /tmp/plx-venv/bin/python pilot/reconstruction/tests/tools/android_worker_integration.py
```

Expected: `RESULT: PASS (14/14)` and `"note": "model endpoint was a LOOPBACK
MOCK — no hardware, no inference"`. This is the only step that needs no device.

---

## 1. Phone preparation

```bash
pkg update -y && pkg install -y python openssh
pip install requests
termux-wake-lock
```

Only one repository file is needed on the phone — the worker is standalone:

```bash
mkdir -p ~/platrixa && cd ~/platrixa
# either clone, or copy just this file from the laptop:
#   scp <laptop>:<repo>/reconstruction-worktree/scripts/platrixa_outbound_inference_worker.py ~/platrixa/
```

---

## 2. Start llama.cpp on the phone

**Option A — an Android llama.cpp app with an OpenAI-compatible server** on
`127.0.0.1:11434` (whatever app you use; verify the port and model id in step 3).

**Option B — Termux build:**

```bash
pkg install -y git cmake clang make
git clone --depth 1 https://github.com/ggml-org/llama.cpp ~/llama.cpp
cd ~/llama.cpp
cmake -B build -DLLAMA_CURL=OFF
cmake --build build -j4 --target llama-server
./build/bin/llama-server -m ~/models/<your-model>.gguf \
  --host 127.0.0.1 --port 11434 -c 2048 -t 4
```

Leave it running in its own Termux session.

---

## 3. Diagnose the model — before anything else

```bash
cd <repo-on-phone-or-laptop>
python pilot/reconstruction/tests/tools/termux_diagnostics.py \
  --model-url http://127.0.0.1:11434 --expect-model default
```

* If it says the id is not advertised, use **the id `/v1/models` reports** — do
  not assume a differently-named build is compatible.
* `finish_reason: length` in a real run means truncation; raise the model's
  context/`max_tokens` (the worker asks for the SFT contract's limits).
* `FAIL` on any line: stop and fix that line. Do not proceed to the worker.

Screen-off check (optional but recommended):

```bash
python pilot/reconstruction/tests/tools/termux_diagnostics.py --screen-off-wait 90
# lock the phone when it says so
```

---

## 4. Start the non-production API + credentials (laptop)

```bash
CANDIDATE_ROOT=$PWD/reconstruction-worktree HARNESS_API_PORT=8099 \
  /tmp/plx-venv/bin/python pilot/reconstruction/tests/tools/android_worker_integration.py \
  --serve --out-dir /tmp/plx-android
```

It prints the API origin, the tenant id and the exact `curl` submit command, and
writes (mode 600):

```
/tmp/plx-android/customer.key    # customer tenant key — laptop only
/tmp/plx-android/worker.key      # worker credential — goes to the phone
/tmp/plx-android/tenant.json
```

Nothing secret is printed to the terminal. Leave it running.

---

## 5. Let the phone reach it without exposing anything (laptop + phone)

The worker **refuses plain HTTP to a non-loopback host** by design (the
credential must not cross the network unencrypted), and this mission forbids a
public tunnel. Use an SSH forward **from the phone**: it is outbound from the
phone, binds nothing publicly, and looks like loopback to the worker.

In a second Termux session:

```bash
ssh -N -T -L 8099:127.0.0.1:8099 <your-user>@<laptop-LAN-IP>
```

Keep it open. From now on the phone's API address is `http://127.0.0.1:8099`.

---

## 6. Install the worker credential on the phone (never in chat)

```bash
mkdir -p ~/.platrixa
# on the laptop:
scp /tmp/plx-android/worker.key <phone>:~/.platrixa/worker.key
# on the phone:
chmod 600 ~/.platrixa/worker.key
```

No SSH server on the phone? Create the file once by hand — the value was shown
only in `/tmp/plx-android/worker.key` on your own laptop:

```bash
cat > ~/.platrixa/worker.key <<'EOF'
<tenant_id>:<secret>
EOF
chmod 600 ~/.platrixa/worker.key
```

Never paste the credential into a chat, a screenshot, or a shell history you
share.

---

## 7. Submit one job (laptop)

Run the `curl` line printed by step 4, or:

```bash
curl -s -X POST http://127.0.0.1:8099/v1/inference-jobs \
  -H 'content-type: application/json' \
  -H "x-platrixa-api-key: $(cat /tmp/plx-android/customer.key)" \
  -H 'Idempotency-Key: owner-android-job-0001' \
  -d '{"raw_input":"purchased furniture from raj for rs.25000"}'
```

Save `job_id` and `result_id` from the response. The job is `QUEUED`.

---

## 8. Run the worker once, on the phone

```bash
python ~/platrixa/platrixa_outbound_inference_worker.py \
  --api-base-url http://127.0.0.1:8099 \
  --api-key-file ~/.platrixa/worker.key \
  --worker-id android-owner-01 \
  --model-url http://127.0.0.1:11434 \
  --model-id default \
  --model-dialect chat \
  --model-timeout 180 \
  --once --verbose
```

Expected: `CLAIMED` → generation → `worker stopped; 1 job(s) submitted and
accepted`, exit `0`.

If the credential is wrong the run **stops** with exit `3`:
`fatal claim error: HTTP 401 UNAUTHORIZED (not retryable; run stopped)` — that
means the credential is not valid for this API (wrong class, revoked, or from a
different tenant). It is not retried by design.

---

## 9. Read the authoritative result (laptop)

```bash
curl -s http://127.0.0.1:8099/v1/jobs/<job_id> \
  -H "x-platrixa-api-key: $(cat /tmp/plx-android/customer.key)"

curl -s http://127.0.0.1:8099/v1/results/<result_id> \
  -H "x-platrixa-api-key: $(cat /tmp/plx-android/customer.key)"
```

The status is the **kernel's** verdict on your phone's actual model output.
Record it, plus the model id from step 3, in your run notes. A `REVIEW_REQUIRED`
here is a legitimate outcome (the model's candidate was insufficient); a
`422`/`GROUNDING_FAILED` means the model produced facts the text does not
support — that is the system working, not a transport failure.

---

## 10. Cleanup

```bash
# phone
rm -f ~/.platrixa/worker.key
# laptop
rm -rf /tmp/plx-android
```

Stop the `--serve` process (Ctrl-C) and the `ssh -L` session. The disposable
database is deleted with the process; the tenant and credential cease to exist.

---

## Troubleshooting

| Symptom | Meaning | Action |
| --- | --- | --- |
| worker exit `2` | configuration error (URL not https/loopback, bad worker id, missing key file) | read the printed reason; fix the flag |
| worker exit `3`, `HTTP 401` | credential rejected | re-issue the credential, check `.key` has no trailing newline |
| `model endpoint unreachable` | llama-server not on `127.0.0.1:11434` | run step 3 |
| `finish_reason: length` / `TRUNCATED` | generation hit the token cap | raise context/`max_tokens`; the server will not verify truncated output |
| heartbeat `409 LEASE_LOST` | the lease lapsed while the phone was slow/suspended | keep `termux-wake-lock`; lower generation time; rerun (job is reclaimable) |
| job stays `QUEUED` after the worker ran | worker claimed nothing (wrong tenant/credential) | check the worker's `NO_WORK`/claim output and the credential's tenant |
| `503 TENANT_QUEUE_FULL` on submit | per-tenant pending bound reached | finish or fail outstanding jobs |

## Safety reminders

* Never point `PLATRIXA_API_BASE_URL` at the Railway production host for this
  test, and never use a production tenant key as `worker.key`.
* No public tunnel, no `ngrok`, no Railway variable change, no deployment.
* The candidate's worker authentication is **not** in production; this test only
  exercises the candidate API you start yourself.
