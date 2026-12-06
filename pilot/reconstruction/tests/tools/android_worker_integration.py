#!/usr/bin/env python3
"""Android worker ⇄ candidate API integration harness (NO hardware required).

What this proves, and what it does NOT
======================================
It runs the REAL device worker script (``scripts/platrixa_outbound_inference_worker.py``)
as a separate OS process against the REAL candidate API on loopback, with a
disposable PostgreSQL store. The model endpoint is a LOOPBACK MOCK that answers
the same OpenAI-shaped response a llama.cpp server answers — so this proves the
integration contract (authentication, claim, heartbeat, result submission,
authoritative kernel verdict), and proves NOTHING about Android hardware or real
model inference. Those are separate results; see ANDROID_INTEGRATION_RESULTS.md.

    client --HTTP--> candidate API --disposable PG
                          ^
                          | claim / lease / result   (worker credential)
                          |
                    worker process  --HTTP--> 127.0.0.1:11434 mock /v1/chat/completions

Usage:
    CANDIDATE_ROOT=<worktree> python pilot/reconstruction/tests/tools/android_worker_integration.py
    # reusable non-production API + credentials for a real phone (Ctrl-C to stop)
    CANDIDATE_ROOT=<worktree> python pilot/reconstruction/tests/tools/android_worker_integration.py --serve
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
CANDIDATE = Path(os.environ.get("CANDIDATE_ROOT", ROOT / "reconstruction-worktree")).resolve()
if str(CANDIDATE) not in sys.path:
    sys.path.insert(0, str(CANDIDATE))

API_PORT = int(os.environ.get("HARNESS_API_PORT", "8099"))
MODEL_PORT = int(os.environ.get("HARNESS_MODEL_PORT", "11434"))
API_BASE = f"http://127.0.0.1:{API_PORT}"
MODEL_BASE = f"http://127.0.0.1:{MODEL_PORT}"
TEXT = "purchased furniture from raj for rs.25000"

CANDIDATE_BODY = {
    "transaction_type": "PURCHASE",
    "parties": ["raj"],
    "amounts": [{"value": "25000", "currency": "INR", "source": "explicit"}],
    "payment_method": "UNKNOWN",
    "references": [],
    "ambiguities": ["payment method not stated"],
    "grounding": {"all_fields_explicitly_grounded": False, "inferred_fields": []},
    "transaction_type_enum": "PURCHASE",
    "payment_method_enum": "UNKNOWN",
    "ambiguity_flags": ["MISSING_PAYMENT_MODE"],
    "referenced_transaction_index": None,
    "referenced_party": None,
    "referenced_amount": None,
    "field_confidences": [],
    "overall_confidence": "0.50",
    "suggested_status": "REVIEW_REQUIRED",
    "safety_flags": ["NONE"],
    "scope_flags": ["SINGLE_TRANSACTION"],
}

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ---------------------------------------------------------------------------
# Loopback mock model server (llama.cpp-shaped; NOT inference)
# ---------------------------------------------------------------------------


class MockModel(BaseHTTPRequestHandler):
    model_requests = 0

    def log_message(self, *args):  # silence
        pass

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._send(200, {"object": "list", "data": [{"id": "default", "object": "model"}]})
        elif self.path.rstrip("/") in ("/health", ""):
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path.rstrip("/") not in ("/v1/chat/completions", "/v1/completions"):
            self._send(404, {"error": "not found"})
            return
        MockModel.model_requests += 1
        content = json.dumps(CANDIDATE_BODY)
        self._send(
            200,
            {
                "id": "mock-1",
                "object": "chat.completion",
                "model": "default",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "text": content,
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )


def start_mock_model() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", MODEL_PORT), MockModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ---------------------------------------------------------------------------
# Disposable API
# ---------------------------------------------------------------------------


def configure_env() -> None:
    import pgserver

    data_dir = Path(tempfile.mkdtemp(prefix="platrixa-android-harness-pg-"))
    pg = pgserver.get_server(str(data_dir))
    dsn = pg.get_uri()
    if dsn.startswith("postgresql://"):
        dsn = dsn.replace("postgresql://", "postgresql+psycopg2://", 1)
    os.environ["PLATRIXA_METERING_DATABASE_URL"] = dsn
    os.environ["DATABASE_URL"] = dsn
    os.environ["PLATRIXA_KEY_MANAGEMENT_TOKEN"] = "harness-management-token-not-production"
    os.environ["PLATRIXA_KEY_MANAGEMENT_TENANT_ID"] = "owner-tenant"
    os.environ["PLATRIXA_VISITOR_HMAC_SECRET"] = "harness-visitor-secret-not-production"
    os.environ["PLATRIXA_PUBLIC_ORIGIN"] = "https://app.example.test"
    os.environ["PLATRIXA_QUEUE_GLOBAL_LIMIT"] = "50"
    os.environ["PLATRIXA_QUEUE_PER_TENANT_LIMIT"] = "10"
    os.environ["PLATRIXA_TENANT_RATE_LIMIT"] = "0"
    os.environ["PLATRIXA_TENANT_TX_MONTHLY_LIMIT"] = "1000"
    os.environ.pop("PLATRIXA_DEV_API_KEY", None)


def start_api(host: str = "127.0.0.1") -> tuple[threading.Thread, object]:
    import uvicorn
    from api.main import create_app

    config = uvicorn.Config(
        create_app(), host=host, port=API_PORT, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return thread, server


def wait_http(url: str, timeout_s: float = 30.0) -> bool:
    import httpx

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            httpx.get(url, timeout=1.0)
            return True
        except Exception:
            time.sleep(0.2)
    return False


def serve(out_dir: str, host: str) -> int:
    """Start a non-production candidate API with one tenant + worker credential.

    Writes the keys to files (mode 600) and prints NOTHING secret. Intended for
    a real phone to reach over a loopback ssh forward (`ssh -L`), never a public
    tunnel or a deployment.
    """
    configure_env()
    from backend.auth import api_keys, worker_credentials

    tenant_id = "t-" + uuid.uuid4().hex[:10]
    provisioned = api_keys.provision_tenant(
        tenant_id=tenant_id, developer_name="Android owner harness", environment="test",
        monthly_limit=100,
    )
    credential = worker_credentials.issue_credential(tenant_id, label="owner-android-device")

    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / "customer.key").write_text(provisioned["key"])
    (out / "worker.key").write_text(credential["credential"])
    for name in ("customer.key", "worker.key"):
        (out / name).chmod(0o600)
    (out / "tenant.json").write_text(json.dumps({
        "tenant_id": tenant_id,
        "api": f"http://127.0.0.1:{API_PORT}",
        "customer_key_file": str(out / "customer.key"),
        "worker_key_file": str(out / "worker.key"),
        "note": "non-production harness credentials; delete this directory when done",
    }, indent=2))

    thread, server = start_api(host)
    try:
        if not wait_http(f"http://127.0.0.1:{API_PORT}/v1/health"):
            print("RESULT: FAIL (API did not start)")
            return 1
        print(json.dumps({"serve": True, "bind": host, "api": f"http://127.0.0.1:{API_PORT}",
                          "out_dir": str(out), "tenant_id": tenant_id}), flush=True)
        print("submit: curl -s -X POST http://127.0.0.1:%d/v1/inference-jobs "
              "-H 'content-type: application/json' "
              "-H \"x-platrixa-api-key: $(cat %s/customer.key)\" "
              "-H 'Idempotency-Key: owner-android-job-0001' -d '{\"raw_input\":\"%s\"}'"
              % (API_PORT, out, TEXT), flush=True)
        print("Ctrl-C to stop", flush=True)
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def main(argv: list[str] | None = None) -> int:
    import argparse

    import httpx

    parser = argparse.ArgumentParser(description="Platrixa Android worker integration harness")
    parser.add_argument("--serve", action="store_true",
                        help="run a non-production API + credentials for a real phone")
    parser.add_argument("--out-dir",
                        default=str(Path(tempfile.gettempdir()) / "platrixa-android-serve"))
    parser.add_argument("--bind", default="127.0.0.1",
                        help="bind address; keep 127.0.0.1 unless the phone can reach this host")
    args = parser.parse_args(argv)
    if args.serve:
        return serve(args.out_dir, args.bind)

    configure_env()
    from backend.auth import api_keys, worker_credentials

    tenant_id = "t-" + uuid.uuid4().hex[:10]
    provisioned = api_keys.provision_tenant(
        tenant_id=tenant_id, developer_name="Android harness tenant", environment="test", monthly_limit=100
    )
    customer_key = provisioned["key"]
    credential = worker_credentials.issue_credential(tenant_id, label="android-harness-device")

    workdir = Path(tempfile.mkdtemp(prefix="platrixa-android-harness-"))
    key_file = workdir / "worker.key"
    key_file.write_text(credential["credential"])
    key_file.chmod(0o600)

    mock = start_mock_model()
    thread, server = start_api()
    try:
        check("candidate API answers on loopback", wait_http(f"{API_BASE}/v1/health"),
              API_BASE)
        if not wait_http(f"{API_BASE}/v1/health"):
            return 1

        headers = {"x-platrixa-api-key": customer_key}
        submitted = httpx.post(
            f"{API_BASE}/v1/inference-jobs",
            json={"raw_input": TEXT},
            headers={**headers, "Idempotency-Key": "android-harness-" + uuid.uuid4().hex},
            timeout=30,
        )
        check("customer job admitted", submitted.status_code == 202, f"HTTP {submitted.status_code}")
        if submitted.status_code != 202:
            print(submitted.text[:400])
            return 1
        job_id = submitted.json()["job_id"]
        result_id = submitted.json()["result_id"]

        # The candidate's dedicated worker credential — not the customer key.
        worker_headers = {"x-platrixa-api-key": credential["credential"]}
        customer_on_worker = httpx.post(
            f"{API_BASE}/v1/worker/jobs/claim", headers=headers, timeout=10
        )
        check(
            "customer key is rejected on the worker route",
            customer_on_worker.status_code == 401,
            f"HTTP {customer_on_worker.status_code}",
        )
        worker_auth = httpx.post(
            f"{API_BASE}/v1/worker/jobs/claim",
            headers={**worker_headers, "x-platrixa-worker-id": "probe-only"},
            timeout=10,
        )
        check(
            "worker credential authenticates",
            worker_auth.status_code == 200,
            f"HTTP {worker_auth.status_code} {worker_auth.json().get('status') if worker_auth.status_code == 200 else ''}",
        )
        # That probe claimed the job; release it so the real worker run has work.
        claimed_job = (worker_auth.json() or {}).get("job") if worker_auth.status_code == 200 else None
        if claimed_job:
            lease = claimed_job["lease"]
            released = httpx.post(
                f"{API_BASE}/v1/worker/jobs/{claimed_job['job_id']}/release",
                json={"lease": {"owner": lease["owner"], "generation": lease["generation"]},
                      "reason": "SHUTDOWN"},
                headers=worker_headers,
                timeout=10,
            )
            check("probe lease released back to the queue", released.status_code == 200,
                  f"HTTP {released.status_code}")

        env = dict(os.environ)
        env.update({
            "PLATRIXA_API_BASE_URL": API_BASE,
            "PLATRIXA_WORKER_ID": "android-harness-worker",
            "PLATRIXA_WORKER_MODEL_URL": MODEL_BASE,
            "PLATRIXA_WORKER_MODEL_ID": "default",
            "PLATRIXA_WORKER_MODEL_DIALECT": "chat",
            "PLATRIXA_WORKER_MODEL_TIMEOUT_S": "60",
            "PLATRIXA_WORKER_MODEL_PROVIDER": "android-llama-server",
        })
        env.pop("PLATRIXA_API_KEY", None)
        before = MockModel.model_requests
        proc = subprocess.run(
            [
                sys.executable,
                str(CANDIDATE / "scripts" / "platrixa_outbound_inference_worker.py"),
                "--api-base-url", API_BASE,
                "--api-key-file", str(key_file),
                "--worker-id", "android-harness-worker",
                "--model-url", MODEL_BASE,
                "--model-id", "default",
                "--model-dialect", "chat",
                "--once",
                "--verbose",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        check("worker process exits 0", proc.returncode == 0, f"exit {proc.returncode}")
        check("worker called the model endpoint", MockModel.model_requests == before + 1,
              f"requests={MockModel.model_requests - before}")
        check("worker output never contains the credential", credential["credential"] not in out,
              f"{len(out)} bytes")
        if proc.returncode != 0:
            print(out[-1500:])

        deadline = time.time() + 60
        status_body = {}
        while time.time() < deadline:
            got = httpx.get(f"{API_BASE}/v1/jobs/{job_id}", headers=headers, timeout=10)
            if got.status_code == 200:
                status_body = got.json()
                if status_body.get("retryable") is False and status_body.get("status") not in (
                    "QUEUED", "PROCESSING", "RETRY_WAIT"
                ):
                    break
            time.sleep(0.5)

        final = status_body.get("status")
        check("job reached a terminal state", bool(final) and final not in ("QUEUED", "PROCESSING"),
              str(final))
        check("kernel verdict is the authoritative status", final == "VERIFIED", str(final))

        stored = httpx.get(f"{API_BASE}/v1/results/{result_id}", headers=headers, timeout=10)
        check("tenant retrieves its own result", stored.status_code == 200,
              f"HTTP {stored.status_code}")
        if stored.status_code == 200:
            body = stored.json()
            check("stored envelope carries the same engine verdict",
                  body.get("metadata", {}).get("engine_status") == final, str(body.get("status")))
            check("stored envelope records success only for VERIFIED",
                  body.get("success") is (final == "VERIFIED"))

        other = api_keys.provision_tenant(
            tenant_id="t-" + uuid.uuid4().hex[:10], developer_name="Other", environment="test",
            monthly_limit=100,
        )
        foreign = httpx.get(f"{API_BASE}/v1/jobs/{job_id}",
                            headers={"x-platrixa-api-key": other["key"]}, timeout=10)
        check("another tenant cannot retrieve the job", foreign.status_code == 404,
              f"HTTP {foreign.status_code}")
    finally:
        try:
            server.should_exit = True
            thread.join(timeout=5)
        except Exception:
            pass
        mock.shutdown()

    failed = [c for c in CHECKS if not c[1]]
    print(json.dumps({"checks": len(CHECKS), "failed": len(failed),
                      "note": "model endpoint was a LOOPBACK MOCK — no hardware, no inference"}))
    print(f"RESULT: {'PASS' if not failed else 'FAIL'} ({len(CHECKS) - len(failed)}/{len(CHECKS)})")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
