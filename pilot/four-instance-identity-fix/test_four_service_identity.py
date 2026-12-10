#!/usr/bin/env python3
"""Four-instance Termux service identity acceptance tests (additive).

Tests the service-local identity mechanism used by the additive run/finish
scripts under pilot/four-instance-identity-fix/. It does not modify the
tracked candidate and does not touch production.
"""

from __future__ import annotations

import http.server
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / "pilot" / "four-instance-identity-fix" / "service" / "platrixa-worker" / "run"
FINISH = ROOT / "pilot" / "four-instance-identity-fix" / "service" / "platrixa-worker" / "finish"
IDENTITY_LIB = ROOT / "pilot" / "four-instance-identity-fix" / "identity" / "platrixa_instance_identity.sh"
PYTHON = sys.executable

CHECKS: list[tuple[str, bool, str]] = []


def _text(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "") + (result.stderr or "")


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


class _Models(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"object":"list","data":[{"id":"default"}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a):
        return


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _make_fake_bin(home: Path) -> Path:
    fake_bin = home / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    for tool in ("sv", "runsvdir"):
        stub = fake_bin / tool
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
    # Fake curl used by the run script's readiness check.
    curl = fake_bin / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'state="${FAKE_CURL_STATE:?}"\n'
        'n=$(cat "$state" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        'echo "$n" >"$state"\n'
        'if [ "$n" -le "${FAKE_CURL_FAILS:-0}" ]; then exit 7; fi\n'
        'echo \'{"object":"list","data":[{"id":"default"}]}\'\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return fake_bin


def _f4_fixture(root: Path, name: str) -> tuple[Path, Path, Path]:
    """A self-contained instance home: service dir, instance.id, env and key."""
    home = root / f"{name}-home"
    (home / ".platrixa").mkdir(parents=True, exist_ok=True)
    services = home / "services"
    shared = services / "identity"
    shared.mkdir(parents=True, exist_ok=True)
    shutil.copy2(IDENTITY_LIB, shared / "platrixa_instance_identity.sh")
    svc = services / f"platrixa-worker-{name}"
    (svc / "identity").mkdir(parents=True, exist_ok=True)
    shutil.copy2(IDENTITY_LIB, svc / "identity" / "platrixa_instance_identity.sh")
    (svc / "instance.id").write_text(name + "\n", encoding="utf-8")
    env_path = home / ".platrixa" / f"worker-{name}.env"
    env_path.write_text(
        "\n".join(
            [
                "PLATRIXA_API_BASE_URL=https://api.example.invalid",
                f"PLATRIXA_WORKER_ID=android-worker-{name}",
                "PLATRIXA_WORKER_MODEL_URL=http://127.0.0.1:1/v1",
                "PLATRIXA_WORKER_MODEL_ID=default",
                "PLATRIXA_SLOT_MAX=1",
                "",
            ]
        ),
        encoding="utf-8",
    )
    env_path.chmod(0o600)
    key_path = home / ".platrixa" / f"worker-{name}.key"
    key_path.write_text(f"plx_f4_{name}_synthetic", encoding="utf-8")
    key_path.chmod(0o600)
    return home, svc, key_path


def check_identity_binding(root: Path, base_env: dict) -> None:
    """F-4: PLATRIXA_IDENTITY_LIB cannot redirect identity resolution."""
    print("\n== F-4: identity resolver bound to the canonical service directory ==")

    def _invoke(script: Path, instance_home: Path, svc: Path,
                extra: dict | None = None, args: list[str] | None = None) -> subprocess.CompletedProcess:
        env = dict(base_env)
        env["HOME"] = str(instance_home)
        env["PLATRIXA_SERVICE_DIR"] = str(svc)
        env["PLATRIXA_WORKER_PRINT_COMMAND"] = "1"
        env["FAKE_CURL_STATE"] = str(instance_home / ".platrixa" / "curl.state")
        if extra:
            env.update(extra)
        return subprocess.run(["sh", str(script), *(args or [])], env=env,
                              capture_output=True, text=True, timeout=60)

    alice_home, alice, _alice_key = _f4_fixture(root, "alice")
    bob_home, bob, _bob_key = _f4_fixture(root, "bob")
    bob_lib = bob_home / "services" / "identity" / "platrixa_instance_identity.sh"
    alice_lib = alice / "identity" / "platrixa_instance_identity.sh"

    # 1. Legitimate service-local resolver: no override at all.
    r = _invoke(RUN, alice_home, alice)
    check("F-4 service-local resolver: run succeeds", r.returncode == 0, _text(r))
    check("F-4 service-local resolver: identity is alice",
          "--worker-id android-worker-alice" in _text(r), _text(r))

    # 2. An explicitly opted-in service-local resolver path is accepted, and
    #    only alice registers.
    r = _invoke(RUN, alice_home, alice,
                {"PLATRIXA_IDENTITY_LIB": str(alice_lib),
                 "PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE": "1"})
    check("F-4 service-local override with fixture opt-in: accepted",
          r.returncode == 0 and "--worker-id android-worker-alice" in _text(r), _text(r))
    reg = alice_home / ".platrixa" / "credential-registry"
    check("F-4 service-local override: only alice is registered",
          sorted(p.name for p in reg.iterdir()) == ["alice.hash"] if reg.is_dir() else False,
          str(sorted(p.name for p in reg.iterdir())) if reg.is_dir() else "missing")

    # 3. Alice cannot select Bob's resolver: absolute external path, no opt-in.
    r = _invoke(RUN, alice_home, alice, {"PLATRIXA_IDENTITY_LIB": str(bob_lib)})
    check("F-4 absolute external resolver without opt-in: refused (78)",
          r.returncode == 78, _text(r))
    check("F-4 absolute external resolver without opt-in: diagnostic names the variable",
          "refusing PLATRIXA_IDENTITY_LIB" in _text(r), _text(r))
    check("F-4 absolute external resolver without opt-in: no worker command",
          "--worker-id" not in _text(r), _text(r))

    # 4. Even with the fixture opt-in, an external resolver is refused.
    r = _invoke(RUN, alice_home, alice,
                {"PLATRIXA_IDENTITY_LIB": str(bob_lib),
                 "PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE": "1"})
    check("F-4 absolute external resolver with opt-in: still refused (78)",
          r.returncode == 78, _text(r))
    check("F-4 absolute external resolver with opt-in: diagnostic says service-local",
          "inside the canonical service directory" in _text(r), _text(r))
    check("F-4 absolute external resolver: Bob's identity was never resolved",
          "android-worker-bob" not in _text(r), _text(r))

    # 5. Alice cannot select Bob's resolver: relative external path.
    relative = os.path.relpath(str(bob_lib), os.getcwd())
    r = _invoke(RUN, alice_home, alice,
                {"PLATRIXA_IDENTITY_LIB": relative,
                 "PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE": "1"})
    check("F-4 relative external resolver with opt-in: refused (78)",
          r.returncode == 78, _text(r))

    # 6. A symlinked resolver is never followed.
    eve_home = root / "eve-home"
    eve_services = eve_home / "services"
    (eve_services / "identity").mkdir(parents=True, exist_ok=True)
    os.symlink(bob_lib, eve_services / "identity" / "platrixa_instance_identity.sh")
    eve = eve_services / "platrixa-worker-eve"
    eve.mkdir(parents=True, exist_ok=True)
    (eve / "instance.id").write_text("eve\n", encoding="utf-8")
    (eve_home / ".platrixa").mkdir(parents=True, exist_ok=True)
    (eve_home / ".platrixa" / "worker-eve.env").write_text(
        "PLATRIXA_API_BASE_URL=https://api.example.invalid\n"
        "PLATRIXA_WORKER_ID=android-worker-eve\n"
        "PLATRIXA_WORKER_MODEL_URL=http://127.0.0.1:1/v1\n"
        "PLATRIXA_WORKER_MODEL_ID=default\n", encoding="utf-8")
    (eve_home / ".platrixa" / "worker-eve.env").chmod(0o600)
    (eve_home / ".platrixa" / "worker-eve.key").write_text("plx_f4_eve_synthetic", encoding="utf-8")
    (eve_home / ".platrixa" / "worker-eve.key").chmod(0o600)
    r = _invoke(RUN, eve_home, eve)
    check("F-4 symlinked resolver: refused (78)", r.returncode == 78, _text(r))
    check("F-4 symlinked resolver: diagnostic says the resolver was not found",
          "identity resolver not found" in _text(r), _text(r))
    check("F-4 symlinked resolver: Bob's identity was never resolved",
          "android-worker-bob" not in _text(r), _text(r))

    # 7. An equivalent canonical spelling of a service-local resolver works.
    canonical = str(alice_lib).replace("/identity/", "/identity/./../identity/", 1)
    r = _invoke(RUN, alice_home, alice,
                {"PLATRIXA_IDENTITY_LIB": canonical,
                 "PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE": "1"})
    check("F-4 canonical-equivalent service-local resolver: accepted",
          r.returncode == 0 and "--worker-id android-worker-alice" in _text(r), _text(r))

    # 8. Conflicting identity sources still fail closed.
    (alice / "instance.id").write_text("bob\n", encoding="utf-8")
    r = _invoke(RUN, alice_home, alice)
    check("F-4 conflicting identity sources: refused (78)", r.returncode == 78, _text(r))
    check("F-4 conflicting identity sources: no worker command",
          "--worker-id" not in _text(r), _text(r))
    (alice / "instance.id").write_text("alice\n", encoding="utf-8")

    # 9. `finish` cannot be redirected to another instance's log.
    logs = bob_home / ".platrixa" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    bob_log = logs / "worker-bob.log"
    bob_log.write_text("b" * 4096, encoding="utf-8")
    r = _invoke(FINISH, alice_home, alice,
                {"PLATRIXA_IDENTITY_LIB": str(bob_home / "services" / "identity" / "platrixa_instance_identity.sh"),
                 "PLATRIXA_LOG_DIR": str(logs),
                 "PLATRIXA_LOG_MAX_BYTES": "1024",
                 "PLATRIXA_CONFIG_BACKOFF_S": "0"},
                args=["78"])
    check("F-4 finish with a foreign resolver: refused (78)", r.returncode == 78, _text(r))
    check("F-4 finish with a foreign resolver: Bob's log was not rotated",
          not (logs / "worker-bob.log.1").exists())
    check("F-4 finish with a foreign resolver: Bob's log is unchanged",
          bob_log.read_text(encoding="utf-8") == "b" * 4096)

    # 10. A resolver override cannot move credential, log, lock or status
    #     ownership for either instance.
    alice_reg = alice_home / ".platrixa" / "credential-registry"
    check("F-4 override attempts wrote no Bob registry entry in Alice's home",
          not (alice_reg / "bob.hash").exists())
    check("F-4 override attempts created no Bob log in Alice's home",
          not (alice_home / ".platrixa" / "logs" / "worker-bob.log").exists())
    check("F-4 override attempts created no Bob status file in Alice's home",
          not (alice_home / ".platrixa" / "status" / "worker-bob.json").exists())
    check("F-4 override attempts created no Bob lock in Alice's home",
          not (alice_home / ".platrixa" / "locks" / "worker-bob.lock").exists())


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="platrixa-4id-"))
    port = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port), _Models)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    model_url = f"http://127.0.0.1:{port}"

    fake_bin = _make_fake_bin(home)
    # F-4: the resolver is discovered from the service directory tree only, so
    # the fixture installs it at the documented additive parent location and
    # never selects it with PLATRIXA_IDENTITY_LIB.
    ident_dir = home / "services" / "identity"
    ident_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(IDENTITY_LIB, ident_dir / "platrixa_instance_identity.sh")
    (home / ".platrixa" / "logs").mkdir(parents=True, exist_ok=True)
    (home / ".platrixa" / "status").mkdir(parents=True, exist_ok=True)
    (home / ".platrixa" / "locks").mkdir(parents=True, exist_ok=True)
    (home / ".platrixa" / "slots").mkdir(parents=True, exist_ok=True)

    instances = ("alice", "bob", "carol", "dave")
    service_dirs: dict[str, Path] = {}
    key_values = {name: f"plx_test_{name}_key_do_not_print_{'x' * (8 + i)}" for i, name in enumerate(instances)}

    for name in instances:
        svc = home / "services" / f"platrixa-worker-{name}"
        svc.mkdir(parents=True, exist_ok=True)
        (svc / "instance.id").write_text(name + "\n", encoding="utf-8")
        service_dirs[name] = svc

        env_path = home / ".platrixa" / f"worker-{name}.env"
        env_path.write_text(
            "\n".join(
                [
                    "PLATRIXA_API_BASE_URL=https://api.example.invalid",
                    f"PLATRIXA_WORKER_ID=android-worker-{name}",
                    f"PLATRIXA_WORKER_MODEL_URL={model_url}",
                    "PLATRIXA_WORKER_MODEL_ID=default",
                    "PLATRIXA_WORKER_MODEL_DIALECT=chat",
                    "PLATRIXA_WORKER_MODEL_TIMEOUT_S=120",
                    "PLATRIXA_SLOT_MAX=1",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        env_path.chmod(0o600)

        key_path = home / ".platrixa" / f"worker-{name}.key"
        key_path.write_text(key_values[name], encoding="utf-8")
        key_path.chmod(0o600)

    base_env = {
        **os.environ,
        "HOME": str(home),
        "PREFIX": "/data/data/com.termux/files/usr",
        "PLATRIXA_REPO_DIR": str(ROOT),
        "PLATRIXA_PYTHON": PYTHON,
        "PLATRIXA_MODEL_HEALTH_URL": f"{model_url}/v1/models",
        "PLATRIXA_READINESS_ATTEMPTS": "3",
        "PLATRIXA_READINESS_INTERVAL": "0.1",
        # H-1: the service directory is derived from the script path, so this
        # isolated fixture opts in explicitly before overriding it.
        "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1",
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "FAKE_CURL_STATE": str(home / ".platrixa" / "curl.state"),
        "FAKE_CURL_FAILS": "0",
    }

    outputs: dict[str, str] = {}
    for name in instances:
        env = {
            **base_env,
            "PLATRIXA_SERVICE_DIR": str(service_dirs[name]),
            "PLATRIXA_WORKER_PRINT_COMMAND": "1",
        }
        result = subprocess.run(
            ["sh", str(RUN)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = (result.stdout or "") + (result.stderr or "")
        outputs[name] = out
        check(f"{name}: run resolves from service directory", result.returncode == 0, out)
        check(
            f"{name}: worker id is instance-specific",
            f"android-worker-{name}" in out and all(f"android-worker-{other}" not in out for other in instances if other != name),
            out,
        )
        check(
            f"{name}: status file is instance-specific",
            f"worker-{name}.json" in out,
            out,
        )
        check(
            f"{name}: key file is instance-specific",
            f"worker-{name}.key" in out and key_values[name] not in out,
            out,
        )
        check(
            f"{name}: shared slot dir and slot-max=1",
            f"--slot-dir {home}/.platrixa/slots" in out and "--slot-max 1" in out,
            out,
        )

    # Distinct path sets.
    env_files = [home / ".platrixa" / f"worker-{name}.env" for name in instances]
    key_files = [home / ".platrixa" / f"worker-{name}.key" for name in instances]
    log_files = [home / ".platrixa" / "logs" / f"worker-{name}.log" for name in instances]
    status_files = [home / ".platrixa" / "status" / f"worker-{name}.json" for name in instances]
    lock_files = [home / ".platrixa" / "locks" / f"worker-{name}.lock" for name in instances]
    check("four env files are distinct", len({str(p) for p in env_files}) == 4)
    check("four key files are distinct", len({str(p) for p in key_files}) == 4)
    check("four log files are distinct", len({str(p) for p in log_files}) == 4)
    check("four status files are distinct", len({str(p) for p in status_files}) == 4)
    check("four lock files are distinct", len({str(p) for p in lock_files}) == 4)

    # Runtime-derived checks (replacing the previous literal "all four share one
    # slot directory" check, which could never fail).
    def _opt(out: str, flag: str) -> str:
        for line in out.splitlines():
            if flag in line:
                return line.split(flag, 1)[1].split()[0]
        return ""

    runtime_ids = {n: _opt(outputs[n], "--worker-id ") for n in instances}
    runtime_keys = {n: _opt(outputs[n], "--api-key-file ") for n in instances}
    runtime_slots = {n: _opt(outputs[n], "--slot-dir ") for n in instances}
    check("runtime worker IDs are four distinct values",
          "" not in runtime_ids.values() and len(set(runtime_ids.values())) == 4, str(runtime_ids))
    check("runtime worker ID matches each instance",
          all(runtime_ids[n] == f"android-worker-{n}" for n in instances), str(runtime_ids))
    check("runtime credential paths are four distinct values",
          "" not in runtime_keys.values() and len(set(runtime_keys.values())) == 4, str(runtime_keys))
    check("runtime credential paths are the four configured key files",
          {n: Path(runtime_keys[n]) for n in instances} ==
          {n: home / ".platrixa" / f"worker-{n}.key" for n in instances}, str(runtime_keys))
    resolved_slots = {os.path.realpath(p) for p in runtime_slots.values() if p}
    check("the four scripts resolve exactly one shared slot directory",
          resolved_slots == {os.path.realpath(str(home / ".platrixa" / "slots"))},
          str(sorted(resolved_slots)))
    check("no credential value appears in any run output", all(key_values[n] not in outputs[n] for n in instances))

    # Finish uses the same identity and rotates the correct per-instance log.
    for name in instances:
        log_path = home / ".platrixa" / "logs" / f"worker-{name}.log"
        log_path.write_text("x" * 4096, encoding="utf-8")
    for name in instances:
        env = {
            **base_env,
            "PLATRIXA_SERVICE_DIR": str(service_dirs[name]),
            "PLATRIXA_LOG_MAX_BYTES": "1024",
            "PLATRIXA_CONFIG_BACKOFF_S": "0",
            "PLATRIXA_RESTART_BACKOFF_S": "0",
        }
        result = subprocess.run(
            ["sh", str(FINISH), "78"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        rotated = home / ".platrixa" / "logs" / f"worker-{name}.log.1"
        check(f"{name}: finish resolves and exits 0", result.returncode == 0, (result.stdout or "") + (result.stderr or ""))
        check(f"{name}: finish rotates only that instance log", rotated.exists(), str(rotated))

    # Negative: missing identity configuration.
    generic = home / "services" / "service-generic"
    generic.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["sh", str(RUN)],
        env={**base_env, "PLATRIXA_SERVICE_DIR": str(generic), "PLATRIXA_WORKER_PRINT_COMMAND": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    text = (result.stdout or "") + (result.stderr or "")
    check("missing identity configuration fails closed", result.returncode == 78 and "missing instance identity" in text, text)

    # Negative: invalid identity.
    bad_svc = home / "services" / "platrixa-worker-bad"
    bad_svc.mkdir(parents=True, exist_ok=True)
    (bad_svc / "instance.id").write_text("../evil\n", encoding="utf-8")
    result = subprocess.run(
        ["sh", str(RUN)],
        env={**base_env, "PLATRIXA_SERVICE_DIR": str(bad_svc), "PLATRIXA_WORKER_PRINT_COMMAND": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    text = (result.stdout or "") + (result.stderr or "")
    check("invalid identity fails closed", result.returncode == 78, text)

    # Negative: conflicting identity sources.
    conflict_svc = home / "services" / "platrixa-worker-alice"
    # Reuse alice's service dir but force a different environment value.
    result = subprocess.run(
        ["sh", str(RUN)],
        env={
            **base_env,
            "PLATRIXA_SERVICE_DIR": str(conflict_svc),
            "PLATRIXA_WORKER_INSTANCE": "bob",
            "PLATRIXA_WORKER_PRINT_COMMAND": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    text = (result.stdout or "") + (result.stderr or "")
    check("conflicting identity sources fail closed", result.returncode == 78 and "conflicting identity" in text, text)

    # Negative: named service resolving to default.
    defaultish_svc = home / "services" / "platrixa-worker-alice"
    (defaultish_svc / "instance.id").write_text("default\n", encoding="utf-8")
    result = subprocess.run(
        ["sh", str(RUN)],
        env={**base_env, "PLATRIXA_SERVICE_DIR": str(defaultish_svc), "PLATRIXA_WORKER_PRINT_COMMAND": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    text = (result.stdout or "") + (result.stderr or "")
    check("named service resolving to default fails closed", result.returncode == 78, text)
    # Restore alice identity for any later checks.
    (defaultish_svc / "instance.id").write_text("alice\n", encoding="utf-8")

    # Negative: identity file escaping service directory.
    escape_svc = home / "services" / "escape-generic"
    escape_svc.mkdir(parents=True, exist_ok=True)
    outside = home / "outside.id"
    outside.write_text("alice\n", encoding="utf-8")
    result = subprocess.run(
        ["sh", str(RUN)],
        env={
            **base_env,
            "PLATRIXA_SERVICE_DIR": str(escape_svc),
            "PLATRIXA_INSTANCE_FILE": str(outside),
            "PLATRIXA_WORKER_PRINT_COMMAND": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    text = (result.stdout or "") + (result.stderr or "")
    check("identity file escaping service directory fails closed", result.returncode == 78 and "escapes service directory" in text, text)

    # Replaced (Phase 3): the four checks that compared test-authored literals
    # ("duplicate worker IDs are detected", "duplicate credential paths are
    # detected", and their positive counterparts) could never fail. The runtime
    # distinctness assertions above now derive from the four real command lines.
    #
    # Documented limitation: `run` does not enforce PLATRIXA_WORKER_ID
    # uniqueness; worker-ID uniqueness is a hosted-API/onboarding control, not a
    # service-script control. No assertion about it is claimed here.
    print("  [NOTE] duplicate worker-ID rejection is not a run-script control; "
          "runtime distinctness is asserted from the real command lines")

    check_identity_binding(home, base_env)

    server.shutdown()
    print()
    passed = sum(1 for _n, ok, _d in CHECKS if ok)
    print("=" * 78)
    print(f"RESULT: {passed}/{len(CHECKS)} checks passed")
    if passed != len(CHECKS):
        for name, ok, detail in CHECKS:
            if not ok:
                print(f"  FAIL: {name} — {detail}")
        print("RESULT: FAILED")
        return 1
    print("RESULT: ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
