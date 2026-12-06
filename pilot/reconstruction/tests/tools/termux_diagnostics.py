#!/usr/bin/env python3
"""Platrixa — Termux/Android device diagnostics (read-only, secret-free).

Run this ON THE PHONE, inside Termux, before starting the worker. It answers
only questions the device can answer about itself:

    1. Python version
    2. worker dependencies (requests)
    3. llama.cpp / llama-server health endpoint
    4. GET /v1/models and the EXACT loaded model id(s)
    5. a direct chat-completion request
    6. response parsing (choices[0].message.content) and finish_reason
    7. request timeout behaviour
    8. (optional) model availability after the screen has been off

It never prints, echoes or transmits a worker credential. When --api-key-file
is supplied the file is only checked for existence and permissions; its content
is never read into output.

Exit codes: 0 all checks pass · 1 one or more checks failed · 2 configuration.

Examples (Termux):
    python termux_diagnostics.py
    python termux_diagnostics.py --model-url http://127.0.0.1:11434 --expect-model default
    python termux_diagnostics.py --screen-off-wait 90     # lock the phone now
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def http_json(method: str, url: str, payload: dict | None = None, timeout: float = 10.0):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, json.loads(response.read().decode("utf-8", "replace"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Platrixa Termux device diagnostics")
    parser.add_argument("--model-url", default=os.environ.get("PLATRIXA_WORKER_MODEL_URL", "http://127.0.0.1:11434"))
    parser.add_argument("--expect-model", default=os.environ.get("PLATRIXA_WORKER_MODEL_ID", "default"),
                        help="model id the worker will send (default: env or 'default')")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--api-base-url", default=os.environ.get("PLATRIXA_API_BASE_URL", ""))
    parser.add_argument("--api-key-file", default="")
    parser.add_argument("--screen-off-wait", type=float, default=0.0,
                        help="seconds to wait (lock the screen now) before re-probing the model")
    args = parser.parse_args()

    base = args.model_url.rstrip("/")
    print(f"model endpoint: {base}")
    print(f"worker model id: {args.expect_model}")

    # 1 — Python
    check("python >= 3.9", sys.version_info >= (3, 9), sys.version.split()[0])

    # 2 — dependencies the worker needs
    try:
        import requests  # noqa: F401
        check("worker dependency 'requests' importable", True,
              getattr(requests, "__version__", "unknown"))
    except Exception as exc:  # pragma: no cover - device specific
        check("worker dependency 'requests' importable", False,
              f"{type(exc).__name__}: install with: pkg install python; pip install requests")

    # 8 (pre) — wake lock hint
    print("note: run 'termux-wake-lock' before the worker; Android may suspend "
          "background processes when the screen is off")

    # 3 — health
    health_ok = False
    for path in ("/health", "/v1/health"):
        try:
            status, body = http_json("GET", base + path, timeout=5)
            health_ok = status == 200
            if health_ok:
                check("llama.cpp health endpoint", True, f"{path} -> {json.dumps(body)[:80]}")
                break
        except Exception:
            continue
    if not health_ok:
        check("llama.cpp health endpoint", False, "no /health answered (is llama-server running?)")

    # 4 — models
    model_ids: list[str] = []
    try:
        status, body = http_json("GET", base + "/v1/models", timeout=10)
        data = body.get("data") if isinstance(body, dict) else None
        model_ids = [str(item.get("id")) for item in (data or []) if isinstance(item, dict)]
        check("/v1/models lists at least one model", bool(model_ids), ", ".join(model_ids[:5]) or "none")
        check(f"model id '{args.expect_model}' is advertised", args.expect_model in model_ids,
              "device reports: " + (", ".join(model_ids) or "none"))
    except Exception as exc:
        check("/v1/models reachable", False, f"{type(exc).__name__}: {exc}")

    # 5/6 — direct chat completion + parsing
    load_model = args.expect_model if args.expect_model else (model_ids[0] if model_ids else "default")
    payload = {
        "model": load_model,
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        "stream": False,
        "temperature": 0.0,
        "max_tokens": 8,
    }
    if model_ids and args.expect_model not in model_ids:
        payload["model"] = model_ids[0]  # diagnostic only: do not fail the transport test on the id

    started = time.time()
    try:
        status, body = http_json("POST", base + "/v1/chat/completions", payload, timeout=args.timeout)
        elapsed = time.time() - started
        check("chat-completion request accepted", status == 200, f"HTTP {status} in {elapsed:.1f}s")
        choices = body.get("choices") if isinstance(body, dict) else None
        parsed = isinstance(choices, list) and bool(choices) and isinstance(choices[0], dict)
        check("response parses as OpenAI choices[]", parsed)
        content = ""
        finish = None
        if parsed:
            message = choices[0].get("message") or {}
            content = message.get("content") or choices[0].get("text") or ""
            finish = choices[0].get("finish_reason")
            check("assistant content is a non-empty string",
                  isinstance(content, str) and bool(content.strip()), repr(str(content)[:60]))
        check("finish_reason reported", finish in {"stop", "length", "eos", None}, str(finish))
        if finish == "length":
            print("warning: finish_reason=length — the model hit max_tokens; the worker treats "
                  "this as TRUNCATED and will not submit the candidate")
        check("generation within the worker timeout", elapsed < args.timeout,
              f"{elapsed:.1f}s < {args.timeout:.0f}s")
    except Exception as exc:
        check("direct chat-completion request", False, f"{type(exc).__name__}: {exc}")

    # 7 — timeout behaviour: an unreachable port must FAIL FAST, not hang forever
    try:
        http_json("GET", "http://127.0.0.1:1/v1/models", timeout=2)
        check("unreachable endpoint is bounded by the timeout", False, "unexpectedly connected")
    except Exception as exc:
        check("unreachable endpoint is bounded by the timeout", True, type(exc).__name__)

    # schema sanity on the API side (optional, no key printed)
    if args.api_base_url:
        try:
            status, _ = http_json("GET", args.api_base_url.rstrip("/") + "/v1/health", timeout=10)
            check("candidate API reachable from the device", status == 200, args.api_base_url)
        except Exception as exc:
            check("candidate API reachable from the device", False, f"{type(exc).__name__}: {exc}")
    if args.api_key_file:
        path = os.path.expanduser(args.api_key_file)
        exists = os.path.isfile(path)
        check("worker credential file exists (content NOT read)", exists, path)
        if exists:
            mode = oct(os.stat(path).st_mode & 0o777)
            check("worker credential file is chmod 600", mode == "0o600", mode)

    # 8 — screen-off availability
    if args.screen_off_wait > 0:
        print(f"lock the screen now; re-probing the model in {args.screen_off_wait:.0f}s …")
        time.sleep(args.screen_off_wait)
        try:
            status, body = http_json("GET", base + "/v1/models", timeout=10)
            data = body.get("data") if isinstance(body, dict) else None
            ids = [str(item.get("id")) for item in (data or []) if isinstance(item, dict)]
            check("model still available after screen-off", status == 200 and bool(ids),
                  ", ".join(ids[:3]) or "none")
        except Exception as exc:
            check("model still available after screen-off", False,
                  f"{type(exc).__name__}: {exc} (run termux-wake-lock and retry)")

    failed = [c for c in CHECKS if not c[1]]
    print(json.dumps({"checks": len(CHECKS), "failed": len(failed),
                      "model_ids": model_ids, "note": "read-only diagnostic; credential never printed"}))
    print(f"RESULT: {'PASS' if not failed else 'FAIL'} ({len(CHECKS) - len(failed)}/{len(CHECKS)})")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
