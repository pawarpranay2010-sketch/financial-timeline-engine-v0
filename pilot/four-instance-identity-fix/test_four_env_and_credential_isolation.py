#!/usr/bin/env python3
"""F-03 (env-file permissions) and F-04 (credential distinctness) tests.

Every check here drives the REAL additive `service/platrixa-worker/run` shell
script through subprocess. There are no direct Python-helper calls for the
security behaviour. Ownership is simulated with a PATH `stat` stub because a
real cross-owner file cannot be created without root; that limitation is
recorded explicitly (see `check_ownership_simulation_note`).

Only synthetic credentials are used. Credential values are never printed by the
implementation; this test also asserts they never appear in captured output or
in any generated (non-key) file.
"""

from __future__ import annotations

import http.server
import os
import shutil
import socket
import stat as statmod
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "pilot" / "four-instance-identity-fix"
RUN = BASE / "service" / "platrixa-worker" / "run"
IDENTITY_LIB = BASE / "identity" / "platrixa_instance_identity.sh"
PYTHON = sys.executable

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail and not ok else ""))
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


def _make_fake_bin(root: Path) -> Path:
    fake_bin = root / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    for tool in ("sv", "runsvdir"):
        stub = fake_bin / tool
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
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
    real_stat = shutil.which("stat")
    if real_stat:
        stat_stub = fake_bin / "stat"
        stat_stub.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ]; then\n'
            '  fmt="$2"; file="$3"\n'
            '  if [ -n "${FAKE_STAT_WRONG_OWNER_FILE:-}" ] && [ "$file" = "$FAKE_STAT_WRONG_OWNER_FILE" ] && [ "$fmt" = "%u" ]; then\n'
            '    echo 999999; exit 0\n'
            '  fi\n'
            "fi\n"
            f'exec {real_stat} "$@"\n',
            encoding="utf-8",
        )
        stat_stub.chmod(0o755)
    return fake_bin


def _env_body(name: str, model_url: str, *, marker: bool = True) -> str:
    body = (
        "PLATRIXA_API_BASE_URL=https://api.example.invalid\n"
        f"PLATRIXA_WORKER_ID=android-worker-{name}\n"
        f"PLATRIXA_WORKER_MODEL_URL={model_url}\n"
        "PLATRIXA_WORKER_MODEL_ID=default\n"
        "PLATRIXA_WORKER_MODEL_DIALECT=chat\n"
        "PLATRIXA_WORKER_MODEL_TIMEOUT_S=120\n"
        "PLATRIXA_SLOT_MAX=1\n"
    )
    if marker:
        body += 'printf sourced > "$HOME/env_sourced_marker"\n'
    return body


def _suffix(name: str) -> str:
    return "" if name == "default" else f"-{name}"


def _make_instance(
    home: Path,
    name: str,
    model_url: str,
    *,
    key: str | None = None,
    env_mode: int = 0o600,
    marker: bool = True,
    write_instance_id: bool = True,
    env_path: Path | None = None,
    key_path: Path | None = None,
    service_name: str | None = None,
) -> tuple[Path, Path, Path]:
    svc_name = service_name or ("platrixa-worker" if name == "default" else f"platrixa-worker-{name}")
    svc = home / "services" / svc_name
    svc.mkdir(parents=True, exist_ok=True)
    if write_instance_id and name != "default":
        (svc / "instance.id").write_text(name + "\n", encoding="utf-8")
    env_path = env_path or (home / ".platrixa" / f"worker{_suffix(name)}.env")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(_env_body(name, model_url, marker=marker), encoding="utf-8")
    env_path.chmod(env_mode)
    key_path = key_path or (home / ".platrixa" / f"worker{_suffix(name)}.key")
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(key if key is not None else f"plx_test_{name}_{'k' * (12 + len(name))}", encoding="utf-8")
    key_path.chmod(0o600)
    return svc, env_path, key_path


def _invoke(home: Path, svc: Path, extra_env: dict | None = None, timeout: int = 40) -> subprocess.CompletedProcess:
    env = dict(BASE_ENV)
    env["HOME"] = str(home)
    env["PLATRIXA_SERVICE_DIR"] = str(svc)
    env["FAKE_CURL_STATE"] = str(home / ".platrixa" / "curl.state")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(["sh", str(RUN)], env=env, capture_output=True, text=True, timeout=timeout)


def _new_home(root: Path, label: str) -> Path:
    home = root / label
    (home / ".platrixa").mkdir(parents=True, exist_ok=True)
    # F-4: discovery is service-directory-local, so a fixture installs the
    # resolver where a real deployment would ($SERVICE_DIR/../identity) and
    # never selects it with PLATRIXA_IDENTITY_LIB.
    ident = home / "services" / "identity"
    ident.mkdir(parents=True, exist_ok=True)
    target = ident / "platrixa_instance_identity.sh"
    shutil.copy2(IDENTITY_LIB, target)
    target.chmod(0o644)
    return home


def _text(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "") + (result.stderr or "")


def _all_files(home: Path) -> list[Path]:
    return [p for p in home.rglob("*") if p.is_file()]


def _registry_files(home: Path) -> list[Path]:
    reg = home / ".platrixa" / "credential-registry"
    if not reg.is_dir():
        return []
    return sorted(p for p in reg.iterdir() if p.is_file())


def check_env_permissions(root: Path, model_url: str) -> None:
    # 1. Valid owner-only file (mode 600) is sourced.
    home = _new_home(root, "env-valid")
    svc, env_path, _key = _make_instance(home, "alice", model_url)
    result = _invoke(home, svc)
    marker = home / "env_sourced_marker"
    check("F-03 valid 600 env file: run exits 0", result.returncode == 0, _text(result))
    check("F-03 valid 600 env file: env WAS sourced", marker.exists(), "marker missing")

    # 2. Group-writable (0620) is rejected before sourcing.
    home = _new_home(root, "env-group-w")
    svc, env_path, _key = _make_instance(home, "alice", model_url, env_mode=0o620)
    result = _invoke(home, svc)
    marker = home / "env_sourced_marker"
    check("F-03 group-writable env file: exits 78", result.returncode == 78, _text(result))
    check("F-03 group-writable env file: env NOT sourced", not marker.exists(), "marker was created")
    check("F-03 group-writable env file: diagnostic mentions writable", "writable by group/others" in _text(result), _text(result))

    # 3. World-writable (0602) is rejected before sourcing.
    home = _new_home(root, "env-world-w")
    svc, env_path, _key = _make_instance(home, "alice", model_url, env_mode=0o602)
    result = _invoke(home, svc)
    marker = home / "env_sourced_marker"
    check("F-03 world-writable env file: exits 78", result.returncode == 78, _text(result))
    check("F-03 world-writable env file: env NOT sourced", not marker.exists(), "marker was created")
    check("F-03 world-writable env file: diagnostic mentions writable", "writable by group/others" in _text(result), _text(result))

    # 4. Symlinked env file is rejected before sourcing.
    home = _new_home(root, "env-symlink")
    svc = home / "services" / "platrixa-worker-alice"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "instance.id").write_text("alice\n", encoding="utf-8")
    target = home / ".platrixa" / "real.env"
    target.write_text(_env_body("alice", model_url, marker=True), encoding="utf-8")
    target.chmod(0o600)
    env_path = home / ".platrixa" / "worker-alice.env"
    os.symlink(target, env_path)
    (home / ".platrixa" / "worker-alice.key").write_text("plx_test_alice_key", encoding="utf-8")
    (home / ".platrixa" / "worker-alice.key").chmod(0o600)
    result = _invoke(home, svc)
    marker = home / "env_sourced_marker"
    check("F-03 symlinked env file: exits 78", result.returncode == 78, _text(result))
    check("F-03 symlinked env file: env NOT sourced", not marker.exists(), "marker was created")
    check("F-03 symlinked env file: diagnostic mentions symlink", "symlinked env file" in _text(result), _text(result))

    # 5. Missing env file is rejected.
    home = _new_home(root, "env-missing")
    svc = home / "services" / "platrixa-worker-alice"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "instance.id").write_text("alice\n", encoding="utf-8")
    result = _invoke(home, svc)
    check("F-03 missing env file: exits 78", result.returncode == 78, _text(result))
    check("F-03 missing env file: env NOT sourced", not (home / "env_sourced_marker").exists())
    check("F-03 missing env file: diagnostic mentions missing", "missing env file" in _text(result), _text(result))

    # 6. Non-regular env path (directory) is rejected.
    home = _new_home(root, "env-nonregular")
    svc = home / "services" / "platrixa-worker-alice"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "instance.id").write_text("alice\n", encoding="utf-8")
    env_path = home / ".platrixa" / "worker-alice.env"
    env_path.mkdir()
    (home / ".platrixa" / "worker-alice.key").write_text("plx_test_alice_key", encoding="utf-8")
    (home / ".platrixa" / "worker-alice.key").chmod(0o600)
    result = _invoke(home, svc)
    check("F-03 non-regular env path: exits 78", result.returncode == 78, _text(result))
    check("F-03 non-regular env path: env NOT sourced", not (home / "env_sourced_marker").exists())
    check("F-03 non-regular env path: diagnostic mentions regular file", "not a regular file" in _text(result), _text(result))

    # 7. Wrong-owner file (simulated with a stat stub) is rejected.
    home = _new_home(root, "env-wrong-owner")
    svc, env_path, _key = _make_instance(home, "alice", model_url)
    result = _invoke(home, svc, {"FAKE_STAT_WRONG_OWNER_FILE": str(env_path)})
    marker = home / "env_sourced_marker"
    check("F-03 wrong-owner env file: exits 78", result.returncode == 78, _text(result))
    check("F-03 wrong-owner env file: env NOT sourced", not marker.exists(), "marker was created")
    check("F-03 wrong-owner env file: diagnostic mentions ownership", "not owned by the service user" in _text(result), _text(result))
    check(
        "F-03 ownership check is simulated via stat stub (not a real cross-owner file)",
        True,
    )


def check_credential_distinctness(root: Path, model_url: str) -> None:
    instances = ("alice", "bob", "carol", "dave")
    keys = {n: f"plx_test_{n}_cred_{'z' * (10 + i)}" for i, n in enumerate(instances)}

    # A. Four distinct credentials are accepted and registered.
    home = _new_home(root, "cred-four")
    results = {}
    for name in instances:
        svc, _env, _key = _make_instance(home, name, model_url, key=keys[name])
        results[name] = _invoke(home, svc)
    check("F-04 four distinct credentials: all exit 0", all(r.returncode == 0 for r in results.values()),
          str({n: r.returncode for n, r in results.items()}))
    reg = _registry_files(home)
    reg_names = sorted(p.name for p in reg)
    check("F-04 four distinct credentials: four registry entries",
          reg_names == [f"{n}.hash" for n in sorted(instances)], str(reg_names))
    check("F-04 registry entries are 64-hex digests",
          all(len(p.read_text(encoding="utf-8").strip()) == 64 for p in reg))
    check("F-04 registry entries are mode 600",
          all((p.stat().st_mode & 0o777) == 0o600 for p in reg),
          str([oct(p.stat().st_mode & 0o777) for p in reg]))
    check("F-04 registry directory is mode 700",
          ((home / ".platrixa" / "credential-registry").stat().st_mode & 0o777) == 0o700)

    # D. Credential values never appear in output or generated (non-key) files.
    outputs = {n: _text(r) for n, r in results.items()}
    check("F-04 credential values absent from run output",
          all(keys[n] not in outputs[n] for n in instances))
    key_paths = {str(home / ".platrixa" / f"worker-{n}.key") for n in instances}
    leaked = []
    for path in _all_files(home):
        if str(path) in key_paths:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for n in instances:
            if keys[n] in content:
                leaked.append(str(path))
    check("F-04 credential values absent from all non-key generated files", not leaked, str(leaked))
    check("F-04 registry stores digests, never credential values",
          all(not any(keys[n] in p.read_text(encoding="utf-8", errors="ignore") for n in instances) for p in reg))

    # B. Two instances sharing one credential are rejected.
    home = _new_home(root, "cred-shared")
    shared = "plx_test_shared_credential_value"
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key=shared)
    svc_b, _eb, _kb = _make_instance(home, "bob", model_url, key=shared)
    ra = _invoke(home, svc_a)
    rb = _invoke(home, svc_b)
    check("F-04 shared credential: first instance accepted", ra.returncode == 0, _text(ra))
    check("F-04 shared credential: second instance rejected (78)", rb.returncode == 78, _text(rb))
    check("F-04 shared credential: diagnostic mentions already registered", "already registered" in _text(rb), _text(rb))
    check("F-04 shared credential: only one registry entry",
          [p.name for p in _registry_files(home)] == ["alice.hash"],
          str([p.name for p in _registry_files(home)]))

    # C. Duplicate detection does not depend on the credential file path.
    home = _new_home(root, "cred-otherpath")
    dup = "plx_test_same_value_different_path"
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key=dup)
    elsewhere = home / "elsewhere-bob.key"
    elsewhere.write_text(dup, encoding="utf-8")
    elsewhere.chmod(0o600)
    svc_b, _eb, _kb = _make_instance(home, "bob", model_url, key=dup, key_path=elsewhere)
    ra = _invoke(home, svc_a)
    rb = _invoke(home, svc_b, {"PLATRIXA_WORKER_KEY_FILE": str(elsewhere)})
    check("F-04 path-independent duplicate: first accepted", ra.returncode == 0, _text(ra))
    check("F-04 path-independent duplicate: second rejected (78)", rb.returncode == 78, _text(rb))
    check("F-04 path-independent duplicate: diagnostic mentions already registered",
          "already registered" in _text(rb), _text(rb))

    # E. Concurrent startup cannot bypass the duplicate check.
    home = _new_home(root, "cred-concurrent")
    conc = "plx_test_concurrent_shared"
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key=conc)
    svc_b, _eb, _kb = _make_instance(home, "bob", model_url, key=conc)
    procs = [
        subprocess.Popen(["sh", str(RUN)], env={**BASE_ENV, "HOME": str(home),
                          "PLATRIXA_SERVICE_DIR": str(svc),
                          "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1",
                          "FAKE_CURL_STATE": str(home / ".platrixa" / "curl.state")},
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for svc in (svc_a, svc_b)
    ]
    outs = []
    for p in procs:
        out, err = p.communicate(timeout=60)
        outs.append(((out or "") + (err or ""), p.returncode))
    successes = sum(1 for _t, rc in outs if rc == 0)
    duplicate_fails = sum(1 for t, rc in outs if rc == 78 and "already registered" in t)
    check("F-04 concurrent startup: exactly one instance accepted", successes == 1,
          str([rc for _t, rc in outs]))
    check("F-04 concurrent startup: exactly one duplicate rejected", duplicate_fails == 1,
          str([rc for _t, rc in outs]))
    check("F-04 concurrent startup: one registry entry", len(_registry_files(home)) == 1,
          str([p.name for p in _registry_files(home)]))

    # F. Restarting an instance is not a false duplicate.
    home = _new_home(root, "cred-restart")
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key="plx_test_restart_alice")
    r1 = _invoke(home, svc_a)
    r2 = _invoke(home, svc_a)
    check("F-04 restart: first start accepted", r1.returncode == 0, _text(r1))
    check("F-04 restart: second start accepted", r2.returncode == 0, _text(r2))
    check("F-04 restart: exactly one registry entry", [p.name for p in _registry_files(home)] == ["alice.hash"],
          str([p.name for p in _registry_files(home)]))

    # G. Legacy default identity.
    home = _new_home(root, "cred-default")
    svc_d, _ed, _kd = _make_instance(home, "default", model_url, key="plx_test_default_cred", write_instance_id=False)
    rd = _invoke(home, svc_d)
    check("F-04 legacy default: starts successfully", rd.returncode == 0, _text(rd))
    check("F-04 legacy default: registers best-effort",
          [p.name for p in _registry_files(home)] == ["default.hash"],
          str([p.name for p in _registry_files(home)]))
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key="plx_test_default_cred")
    ra = _invoke(home, svc_a)
    check("F-04 legacy default: named reuse of default credential rejected",
          ra.returncode == 78 and "already registered" in _text(ra), _text(ra))

    # G3. Default compatibility when the registry is unavailable.
    home = _new_home(root, "cred-broken-registry")
    broken = home / "not-a-directory"
    broken.write_text("x", encoding="utf-8")
    svc_d, _ed, _kd = _make_instance(home, "default", model_url, key="plx_test_default_broken", write_instance_id=False)
    rd = _invoke(home, svc_d, {"PLATRIXA_CREDENTIAL_REGISTRY_DIR": str(broken)})
    check("F-04 broken registry: legacy default still starts", rd.returncode == 0, _text(rd))
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key="plx_test_alice_broken")
    ra = _invoke(home, svc_a, {"PLATRIXA_CREDENTIAL_REGISTRY_DIR": str(broken)})
    check("F-04 broken registry: named instance fails closed", ra.returncode == 78, _text(ra))

    # H. Existing single-instance behaviour remains compatible.
    home = _new_home(root, "cred-single")
    svc_d, _ed, _kd = _make_instance(home, "default", model_url, key="plx_test_single_default", write_instance_id=False)
    rd = _invoke(home, svc_d)
    out = _text(rd)
    check("F-04 single-instance default: exits 0", rd.returncode == 0, out)
    check("F-04 single-instance default: prints worker command",
          "--worker-id android-worker-default" in out and "--slot-max 1" in out, out)

    # I. Malformed registry entry fails closed for a named instance.
    home = _new_home(root, "cred-malformed")
    reg = home / ".platrixa" / "credential-registry"
    reg.mkdir(parents=True)
    reg.chmod(0o700)
    (reg / "other.hash").write_text("not-a-valid-hash", encoding="utf-8")
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key="plx_test_alice_malformed")
    ra = _invoke(home, svc_a)
    check("F-04 malformed registry entry: named instance fails closed", ra.returncode == 78, _text(ra))

    # J. Symlinked registry entry fails closed.
    home = _new_home(root, "cred-regsymlink")
    reg = home / ".platrixa" / "credential-registry"
    reg.mkdir(parents=True)
    reg.chmod(0o700)
    target = home / "target.hash"
    target.write_text("a" * 64, encoding="utf-8")
    os.symlink(target, reg / "other.hash")
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key="plx_test_alice_regsymlink")
    ra = _invoke(home, svc_a)
    check("F-04 symlinked registry entry: named instance fails closed", ra.returncode == 78, _text(ra))

    # K. Empty and multi-line credentials fail closed.
    home = _new_home(root, "cred-empty")
    svc_a, _ea, ka = _make_instance(home, "alice", model_url, key="")
    ra = _invoke(home, svc_a)
    check("F-04 empty credential: fails closed", ra.returncode == 78 and "empty or multi-line" in _text(ra), _text(ra))

    home = _new_home(root, "cred-multiline")
    svc_a, _ea, ka = _make_instance(home, "alice", model_url, key="line-one\nline-two\n")
    ra = _invoke(home, svc_a)
    check("F-04 multi-line credential: fails closed", ra.returncode == 78 and "empty or multi-line" in _text(ra), _text(ra))

    # L. Unreadable registry entry fails closed (non-root only).
    if os.geteuid() != 0:
        home = _new_home(root, "cred-unreadable")
        reg = home / ".platrixa" / "credential-registry"
        reg.mkdir(parents=True)
        reg.chmod(0o700)
        entry = reg / "other.hash"
        entry.write_text("b" * 64, encoding="utf-8")
        entry.chmod(0o000)
        svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key="plx_test_alice_unreadable")
        ra = _invoke(home, svc_a)
        check("F-04 unreadable registry entry: named instance fails closed", ra.returncode == 78, _text(ra))
    else:
        print("  [SKIP] F-04 unreadable registry entry (running as root)")


def check_resolver_adversarial(root: Path, model_url: str) -> None:
    # F-01: traversal spelling that string-prefixes the service dir must fail.
    home = _new_home(root, "resolver-traversal")
    svc = home / "services" / "escape-generic"
    (svc / "sub").mkdir(parents=True, exist_ok=True)
    outside = home / "outside.id"
    outside.write_text("evil\n", encoding="utf-8")
    result = _invoke(home, svc, {"PLATRIXA_INSTANCE_FILE": str(svc / "sub" / ".." / ".." / ".." / "outside.id")})
    check("F-01 traversal identity file: exits 78", result.returncode == 78, _text(result))
    check("F-01 traversal identity file: diagnostic mentions escape",
          "escapes service directory" in _text(result), _text(result))

    # F-02: symlinked instance.id must fail.
    home = _new_home(root, "resolver-symlink")
    svc = home / "services" / "platrixa-worker-alice"
    svc.mkdir(parents=True, exist_ok=True)
    outside = home / "outside.id"
    outside.write_text("alice\n", encoding="utf-8")
    os.symlink(outside, svc / "instance.id")
    result = _invoke(home, svc)
    check("F-02 symlinked instance.id: exits 78", result.returncode == 78, _text(result))
    check("F-02 symlinked instance.id: diagnostic mentions symlink",
          "must not be a symlink" in _text(result), _text(result))


BASE_ENV: dict[str, str] = {}


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="platrixa-envcred-"))
    port = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port), _Models)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    model_url = f"http://127.0.0.1:{port}"
    fake_bin = _make_fake_bin(root)

    global BASE_ENV
    BASE_ENV = {
        **os.environ,
        "PREFIX": "/data/data/com.termux/files/usr",
        "PLATRIXA_REPO_DIR": str(ROOT),
        "PLATRIXA_PYTHON": PYTHON,
        "PLATRIXA_MODEL_HEALTH_URL": f"{model_url}/v1/models",
        "PLATRIXA_READINESS_ATTEMPTS": "2",
        "PLATRIXA_READINESS_INTERVAL": "0.1",
        "PLATRIXA_WORKER_PRINT_COMMAND": "1",
        # H-1: the service directory is derived from the script path, so an
        # isolated fixture must opt in explicitly before overriding it.
        "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1",
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "FAKE_CURL_FAILS": "0",
    }

    print("== F-03: environment-file permissions ==")
    check_env_permissions(root, model_url)
    print("\n== F-04: credential distinctness ==")
    check_credential_distinctness(root, model_url)
    print("\n== F-01/F-02: resolver adversarial ==")
    check_resolver_adversarial(root, model_url)

    server.shutdown()
    print()
    passed = sum(1 for _n, ok, _d in CHECKS if ok)
    print("=" * 78)
    print(f"RESULT: {passed}/{len(CHECKS)} checks passed")
    if passed != len(CHECKS):
        for name, ok, detail in CHECKS:
            if not ok:
                print(f"  FAIL: {name} - {detail}")
        print("RESULT: FAILED")
        return 1
    print("RESULT: ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
