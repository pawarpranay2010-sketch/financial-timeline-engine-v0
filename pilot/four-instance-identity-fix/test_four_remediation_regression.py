#!/usr/bin/env python3
"""C-1, C-2, C-3 and H-1 adversarial regression tests (additive).

Every check drives the REAL additive `service/platrixa-worker/run` and `finish`
shell scripts through subprocess. Python is never used to reimplement the
security logic; it is used only to build synthetic fixtures and to compute the
expected credential digest independently.

Per-check documentation (test name -> invariant -> real code path -> is the
shell script invoked -> synchronisation -> expected result -> cleanup) is in
REMEDIATION_REPORT.md; the section headings below mirror it.

Isolation used by every case:
  * a fresh temporary HOME per case, created under one temp root;
  * synthetic credentials only, never written to output by this file;
  * the child environment is built explicitly, never inherited wholesale;
  * no production hostname (`https://api.example.invalid`), no device, no
    network other than a loopback fake model endpoint.
"""

from __future__ import annotations

import hashlib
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
BASE = ROOT / "pilot" / "four-instance-identity-fix"
RUN = BASE / "service" / "platrixa-worker" / "run"
FINISH = BASE / "service" / "platrixa-worker" / "finish"
IDENTITY_LIB = BASE / "identity" / "platrixa_instance_identity.sh"
PYTHON = sys.executable

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail and not ok else ""))
    return bool(ok)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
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


def _fake_bin(root: Path) -> Path:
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
    return fake_bin


def _env_body(name: str, model_url: str, extra: str = "") -> str:
    body = (
        "PLATRIXA_API_BASE_URL=https://api.example.invalid\n"
        f"PLATRIXA_WORKER_ID=android-worker-{name}\n"
        f"PLATRIXA_WORKER_MODEL_URL={model_url}\n"
        "PLATRIXA_WORKER_MODEL_ID=default\n"
        "PLATRIXA_WORKER_MODEL_DIALECT=chat\n"
        "PLATRIXA_WORKER_MODEL_TIMEOUT_S=120\n"
        "PLATRIXA_SLOT_MAX=1\n"
        'printf sourced > "$HOME/env_sourced_marker"\n'
    )
    if extra:
        body += extra
        if not extra.endswith("\n"):
            body += "\n"
    return body


def _suffix(name: str) -> str:
    return "" if name == "default" else f"-{name}"


def _install_identity_lib(home: Path) -> Path:
    """Install the resolver in the documented additive parent location.

    Discovery looks only under the canonical service directory, so a fixture
    must place the resolver somewhere a real deployment would also place it
    ($SERVICE_DIR/../identity). No resolver override is used by these tests.
    """
    ident = home / "services" / "identity"
    ident.mkdir(parents=True, exist_ok=True)
    target = ident / "platrixa_instance_identity.sh"
    shutil.copy2(IDENTITY_LIB, target)
    target.chmod(0o644)
    return target


def _new_home(root: Path, label: str) -> Path:
    home = root / label
    (home / ".platrixa").mkdir(parents=True, exist_ok=True)
    _install_identity_lib(home)
    return home


def _write_creds(home: Path, name: str, model_url: str, key: str, extra_env: str = "",
                 env_path: Path | None = None, key_path: Path | None = None) -> tuple[Path, Path]:
    env_path = env_path or (home / ".platrixa" / f"worker{_suffix(name)}.env")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(_env_body(name, model_url, extra=extra_env), encoding="utf-8")
    env_path.chmod(0o600)
    key_path = key_path or (home / ".platrixa" / f"worker{_suffix(name)}.key")
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(key, encoding="utf-8")
    key_path.chmod(0o600)
    return env_path, key_path


def _make_instance(home: Path, name: str, model_url: str, *, key: str | None = None,
                   extra_env: str = "") -> tuple[Path, Path, Path]:
    svc_name = "platrixa-worker" if name == "default" else f"platrixa-worker-{name}"
    svc = home / "services" / svc_name
    svc.mkdir(parents=True, exist_ok=True)
    if name != "default":
        (svc / "instance.id").write_text(name + "\n", encoding="utf-8")
    env_path, key_path = _write_creds(
        home, name, model_url,
        key if key is not None else f"plx_c1_{name}_{'q' * (12 + len(name))}",
        extra_env=extra_env,
    )
    return svc, env_path, key_path


BASE_ENV: dict[str, str] = {}


def _child_env(home: Path, extra: dict | None = None) -> dict:
    env = dict(BASE_ENV)
    env["HOME"] = str(home)
    env["FAKE_CURL_STATE"] = str(home / ".platrixa" / "curl.state")
    if extra:
        env.update(extra)
    return env


def _invoke(home: Path, svc: Path, extra: dict | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    """Invoke `run` through the documented isolated-fixture override."""
    env = _child_env(home, {"PLATRIXA_SERVICE_DIR": str(svc),
                            "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1"})
    if extra:
        env.update(extra)
    return subprocess.run(["sh", str(RUN)], env=env, capture_output=True, text=True, timeout=timeout)


def _invoke_script(script: Path, home: Path, extra: dict | None = None, args: list[str] | None = None,
                   timeout: int = 60, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Invoke a service script directly, with no PLATRIXA_SERVICE_DIR supplied."""
    env = _child_env(home)
    if extra:
        env.update(extra)
    return subprocess.run(["sh", str(script), *(args or [])], env=env, capture_output=True,
                          text=True, timeout=timeout, cwd=str(cwd) if cwd else None)


def _text(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "") + (result.stderr or "")


def _registry(home: Path) -> Path:
    return home / ".platrixa" / "credential-registry"


def _registry_files(home: Path) -> list[Path]:
    reg = _registry(home)
    if not reg.is_dir():
        return []
    return sorted(p for p in reg.iterdir() if p.is_file())


def _locks(home: Path) -> Path:
    return home / ".platrixa" / "locks"


def _digest_of(value: str) -> str:
    """The C-1 normalization contract, computed independently of the script."""
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()


def _proc_token(pid: int) -> str:
    data = Path(f"/proc/{pid}/stat").read_bytes()
    rest = data[data.rindex(b")") + 2:].split()
    return rest[19].decode("ascii")


def _write_lock(path: Path, pid: int, token: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = f"pid={pid}\n"
    if token is not None:
        body += f"start={token}\n"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)


class _Sleeper:
    """A real live process used as a lock owner or a competing PID."""

    def __enter__(self):
        self.proc = subprocess.Popen(["sleep", "120"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.05)
        return self.proc

    def __exit__(self, *_exc):
        self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except Exception:
            pass
        return False


def _spawn_barrier(home: Path, svc: Path, gate: Path) -> subprocess.Popen:
    """Start `run` behind an explicit gate file so siblings start together."""
    env = _child_env(home, {"PLATRIXA_SERVICE_DIR": str(svc),
                            "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1"})
    wrapper = 'while [ ! -e "$1" ]; do sleep 0.01; done; exec sh "$2"'
    return subprocess.Popen(["sh", "-c", wrapper, "barrier", str(gate), str(RUN)],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _join(procs: list[subprocess.Popen], timeout: int = 90) -> list[tuple[str, int]]:
    out = []
    for p in procs:
        stdout, stderr = p.communicate(timeout=timeout)
        out.append(((stdout or "") + (stderr or ""), p.returncode))
    return out


# ---------------------------------------------------------------------------
# C-1: one normalization contract for credential digests
# ---------------------------------------------------------------------------
def check_c1(root: Path, model_url: str) -> None:
    print("\n== C-1: credential digest normalization ==")
    base = "plx_c1_synthetic_value_A1"

    # 1. A clean credential registers, and the stored digest is the digest of
    #    the normalized value (independent computation).
    home = _new_home(root, "c1-clean")
    svc, _env, _key = _make_instance(home, "alice", model_url, key=base)
    r = _invoke(home, svc)
    entry = _registry(home) / "alice.hash"
    check("C-1 clean credential: run exits 0", r.returncode == 0, _text(r))
    check("C-1 clean credential: registry digest equals sha256(normalized value)",
          entry.is_file() and entry.read_text(encoding="utf-8").strip() == _digest_of(base),
          entry.read_text(encoding="utf-8") if entry.is_file() else "missing")

    # 2. Same credential with one trailing newline must be a duplicate.
    home = _new_home(root, "c1-newline")
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key=base)
    svc_b, _eb, _kb = _make_instance(home, "bob", model_url, key=base + "\n")
    ra = _invoke(home, svc_a)
    rb = _invoke(home, svc_b)
    check("C-1 trailing newline: first instance accepted", ra.returncode == 0, _text(ra))
    check("C-1 trailing newline: duplicate rejected (78)", rb.returncode == 78, _text(rb))
    check("C-1 trailing newline: diagnostic mentions already registered",
          "already registered" in _text(rb), _text(rb))
    check("C-1 trailing newline: still exactly one registry entry",
          [p.name for p in _registry_files(home)] == ["alice.hash"],
          str([p.name for p in _registry_files(home)]))

    # 3. Same credential with surrounding whitespace the worker strips must be
    #    a duplicate, and the stored digest is the stripped value's digest.
    home = _new_home(root, "c1-whitespace")
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key=base)
    svc_b, _eb, _kb = _make_instance(home, "bob", model_url, key=" \t " + base + "  \n\n")
    ra = _invoke(home, svc_a)
    rb = _invoke(home, svc_b)
    check("C-1 surrounding whitespace: first instance accepted", ra.returncode == 0, _text(ra))
    check("C-1 surrounding whitespace: duplicate rejected (78)", rb.returncode == 78, _text(rb))
    check("C-1 surrounding whitespace: diagnostic mentions already registered",
          "already registered" in _text(rb), _text(rb))

    home = _new_home(root, "c1-padded-entry")
    padded = "   plx_c1_padded_value_B2   \n"
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key=padded)
    ra = _invoke(home, svc_a)
    entry = _registry(home) / "alice.hash"
    check("C-1 padded credential: run exits 0", ra.returncode == 0, _text(ra))
    check("C-1 padded credential: stored digest is the stripped value's digest",
          entry.is_file() and entry.read_text(encoding="utf-8").strip() == _digest_of(padded),
          entry.read_text(encoding="utf-8") if entry.is_file() else "missing")

    # 4. A genuinely different credential is still accepted.
    home = _new_home(root, "c1-distinct")
    svc_a, _ea, _ka = _make_instance(home, "alice", model_url, key=base)
    svc_b, _eb, _kb = _make_instance(home, "bob", model_url, key=base + "_different")
    ra = _invoke(home, svc_a)
    rb = _invoke(home, svc_b)
    check("C-1 different credential: both instances accepted",
          ra.returncode == 0 and rb.returncode == 0,
          f"{ra.returncode}/{rb.returncode} {_text(ra)}{_text(rb)}")
    check("C-1 different credential: two registry entries",
          [p.name for p in _registry_files(home)] == ["alice.hash", "bob.hash"],
          str([p.name for p in _registry_files(home)]))

    # 5. Rejections that normalization must not swallow.
    home = _new_home(root, "c1-empty")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="")
    r = _invoke(home, svc)
    check("C-1 empty credential: rejected (78)", r.returncode == 78, _text(r))
    check("C-1 empty credential: diagnostic mentions empty or multi-line",
          "empty or multi-line" in _text(r), _text(r))

    home = _new_home(root, "c1-whitespace-only")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="  \n\t\n")
    r = _invoke(home, svc)
    check("C-1 whitespace-only credential: rejected (78)", r.returncode == 78, _text(r))

    home = _new_home(root, "c1-multiline")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_line_one\nplx_line_two\n")
    r = _invoke(home, svc)
    check("C-1 multi-line credential: rejected (78)", r.returncode == 78, _text(r))
    check("C-1 multi-line credential: diagnostic mentions empty or multi-line",
          "empty or multi-line" in _text(r), _text(r))

    home = _new_home(root, "c1-interior-newline")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_one\n plx_two ")
    r = _invoke(home, svc)
    check("C-1 interior newline after stripping the ends: rejected (78)",
          r.returncode == 78, _text(r))

    # 6. No plaintext credential anywhere: registry, generated files, output,
    #    or the worker argument vector.
    home = _new_home(root, "c1-leak")
    secret = "plx_c1_leak_canary_C3"
    svc, env_path, key_path = _make_instance(home, "alice", model_url, key=secret + "\n")
    r = _invoke(home, svc)
    text = _text(r)
    check("C-1 leak canary: run exits 0", r.returncode == 0, text)
    check("C-1 leak canary: worker argv carries the key path only",
          "--api-key-file" in text and str(key_path) in text, text)
    check("C-1 leak canary: value absent from stdout/stderr", secret not in text, text)
    check("C-1 leak canary: value absent from the worker argument vector",
          secret not in text.split("--api-key-file")[0] + text.split("--worker-id")[0], text)
    offenders = []
    for path in [p for p in home.rglob("*") if p.is_file()]:
        if path == key_path:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if secret in content:
            offenders.append(str(path))
    check("C-1 leak canary: value absent from every non-key generated file", not offenders, str(offenders))
    check("C-1 leak canary: registry stores a digest, not the value",
          all(secret not in p.read_text(encoding="utf-8", errors="ignore")
              for p in _registry_files(home)))

    # 7. Two files holding the same effective credential cannot both register
    #    even when the whitespace differs on both sides.
    home = _new_home(root, "c1-four-way")
    same = "plx_c1_four_way_value"
    variants = {"alice": same, "bob": same + "\n", "carol": "  " + same, "dave": "\t" + same + " \n"}
    results = {}
    for name, value in variants.items():
        svc, _e, _k = _make_instance(home, name, model_url, key=value)
        results[name] = _invoke(home, svc)
    accepted = [n for n, res in results.items() if res.returncode == 0]
    rejected = [n for n, res in results.items() if res.returncode == 78]
    check("C-1 four spellings of one credential: exactly one accepted",
          len(accepted) == 1, str({n: r.returncode for n, r in results.items()}))
    check("C-1 four spellings of one credential: the other three rejected",
          len(rejected) == 3, str({n: r.returncode for n, r in results.items()}))
    check("C-1 four spellings of one credential: exactly one registry entry",
          len(_registry_files(home)) == 1, str([p.name for p in _registry_files(home)]))


# ---------------------------------------------------------------------------
# C-2: resolved identity is immutable across configuration loading
# ---------------------------------------------------------------------------
def check_c2(root: Path, model_url: str) -> None:
    print("\n== C-2: identity immutable across env-file loading ==")

    def _attempt(label: str, name: str, extra: str, key: str = "plx_c2_value") -> subprocess.CompletedProcess:
        home = _new_home(root, label)
        svc, _env, _key = _make_instance(home, name, model_url, key=key, extra_env=extra)
        return _invoke(home, svc)

    # 1. Named instance reassigning itself to `default` must fail closed and
    #    must never take the best-effort default path.
    r = _attempt("c2-instance-default", "alice", "INSTANCE=default")
    check("C-2 env INSTANCE=default: fails closed (78)", r.returncode == 78, _text(r))
    check("C-2 env INSTANCE=default: diagnostic names the protected variable",
          "protected variable INSTANCE" in _text(r), _text(r))
    home = root / "c2-instance-default"
    check("C-2 env INSTANCE=default: no default.hash written",
          not (_registry(home) / "default.hash").exists(),
          str([p.name for p in _registry_files(home)]))
    check("C-2 env INSTANCE=default: never reaches the default best-effort path",
          "best-effort" not in _text(r), _text(r))

    # 2. Named instance reassigning itself to another name must fail closed.
    r = _attempt("c2-instance-bob", "alice", "INSTANCE=bob")
    check("C-2 env INSTANCE=bob: fails closed (78)", r.returncode == 78, _text(r))
    check("C-2 env INSTANCE=bob: diagnostic names the protected variable",
          "protected variable INSTANCE" in _text(r), _text(r))

    # 3. The suffix derived from the identity is protected too.
    r = _attempt("c2-suffix", "alice", "SUFFIX=-bob")
    check("C-2 env SUFFIX change: fails closed (78)", r.returncode == 78, _text(r))
    check("C-2 env SUFFIX change: diagnostic names the protected variable",
          "protected variable SUFFIX" in _text(r), _text(r))

    # 4. The registry namespace cannot be redirected (no duplicate-policy bypass).
    home = _new_home(root, "c2-registry")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c2_registry",
                                     extra_env=f"PLATRIXA_CREDENTIAL_REGISTRY_DIR={home}/evil-registry")
    r = _invoke(home, svc)
    check("C-2 env registry redirect: fails closed (78)", r.returncode == 78, _text(r))
    check("C-2 env registry redirect: diagnostic names the protected variable",
          "protected variable PLATRIXA_CREDENTIAL_REGISTRY_DIR" in _text(r), _text(r))
    check("C-2 env registry redirect: the redirected registry was never created",
          not (home / "evil-registry").exists())
    check("C-2 env registry redirect: the real registry stayed empty",
          _registry_files(home) == [], str([p.name for p in _registry_files(home)]))

    # 5. The service directory (and therefore the identity source) is protected.
    home = _new_home(root, "c2-service-dir")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c2_service",
                                     extra_env=f"PLATRIXA_SERVICE_DIR={home}/services/platrixa-worker-bob")
    r = _invoke(home, svc)
    check("C-2 env service-dir redirect: fails closed (78)", r.returncode == 78, _text(r))
    check("C-2 env service-dir redirect: diagnostic names the protected variable",
          "protected variable PLATRIXA_SERVICE_DIR" in _text(r), _text(r))

    # 6. Security-critical executables are protected.
    r = _attempt("c2-python", "alice", "PYTHON=/bin/false", key="plx_c2_python")
    check("C-2 env PYTHON change: fails closed (78)", r.returncode == 78, _text(r))
    check("C-2 env PYTHON change: diagnostic names the protected variable",
          "protected variable PYTHON" in _text(r), _text(r))

    r = _attempt("c2-path", "alice", "PATH=/tmp/nowhere", key="plx_c2_path")
    check("C-2 env PATH change: fails closed (78)", r.returncode == 78, _text(r))
    check("C-2 env PATH change: diagnostic names the protected variable",
          "protected variable PATH" in _text(r), _text(r))

    # 7. A configuration file that defines the registration functions or base
    #    commands cannot defeat duplicate detection.
    home = _new_home(root, "c2-fn-override")
    shared = "plx_c2_fn_override_value"
    svc_a, _ea, _ka = _make_instance(
        home, "alice", model_url, key=shared,
        extra_env="mkdir() { return 0; }\nmv() { return 0; }\n"
                  "_credential_is_duplicate() { return 0; }\n_platrixa_lock_try() { return 0; }\n")
    ra = _invoke(home, svc_a)
    check("C-2 function overrides in env file: first registration still succeeds",
          ra.returncode == 0, _text(ra))
    check("C-2 function overrides in env file: registry entry still written",
          [p.name for p in _registry_files(home)] == ["alice.hash"],
          str([p.name for p in _registry_files(home)]))
    svc_b, _eb, _kb = _make_instance(
        home, "bob", model_url, key=shared,
        extra_env="mkdir() { return 0; }\nmv() { return 0; }\n"
                  "_credential_is_duplicate() { return 0; }\n_platrixa_lock_try() { return 0; }\n")
    rb = _invoke(home, svc_b)
    check("C-2 function overrides in env file: duplicate still rejected (78)",
          rb.returncode == 78, _text(rb))
    check("C-2 function overrides in env file: diagnosis is a real duplicate",
          "already registered" in _text(rb), _text(rb))

    # 8. Legitimate configuration is still accepted.
    home = _new_home(root, "c2-legit")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c2_legit",
                                     extra_env="PLATRIXA_WORKER_MODEL_TIMEOUT_S=45\n"
                                               "PLATRIXA_WORKER_MODEL_DIALECT=chat\n"
                                               "PLATRIXA_WORKER_DRY_RUN=0\n")
    r = _invoke(home, svc)
    check("C-2 legitimate configuration: accepted (exit 0)", r.returncode == 0, _text(r))
    check("C-2 legitimate configuration: worker options are still honoured",
          "--model-timeout 45" in _text(r), _text(r))

    # 9. Re-stating the correct identity is not a spurious failure.
    home = _new_home(root, "c2-same-value")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c2_same",
                                     extra_env="INSTANCE=alice\n")
    r = _invoke(home, svc)
    check("C-2 env INSTANCE=<same name>: accepted (exit 0)", r.returncode == 0, _text(r))

    # 10. Default-instance compatibility is preserved.
    home = _new_home(root, "c2-default")
    svc, _env, _key = _make_instance(home, "default", model_url, key="plx_c2_default",
                                     extra_env="INSTANCE=default\n")
    r = _invoke(home, svc)
    check("C-2 default instance: still starts (exit 0)", r.returncode == 0, _text(r))
    check("C-2 default instance: registers under default.hash",
          [p.name for p in _registry_files(home)] == ["default.hash"],
          str([p.name for p in _registry_files(home)]))
    check("C-2 default instance: unsuffixed paths preserved",
          "worker.key" in _text(r) and "status/worker.json" in _text(r), _text(r))

    # 11. No identity or registry collision after all of the above.
    home = _new_home(root, "c2-collision")
    a = _make_instance(home, "alice", model_url, key="plx_c2_coll_a",
                       extra_env="INSTANCE=default\n")
    r = _invoke(home, a[0])
    check("C-2 collision attempt leaves the registry untouched",
          r.returncode == 78 and _registry_files(home) == [],
          f"{r.returncode} {[p.name for p in _registry_files(home)]}")


# ---------------------------------------------------------------------------
# C-3: atomic lock acquisition and safe recovery
# ---------------------------------------------------------------------------
def check_c3(root: Path, model_url: str) -> None:
    print("\n== C-3: atomic locks, stale recovery, bounded waiting ==")

    # 1. A live owner's lock is never deleted or modified.
    home = _new_home(root, "c3-live")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_live")
    with _Sleeper() as sleeper:
        lock = _locks(home) / "worker-alice.lock"
        _write_lock(lock, sleeper.pid, _proc_token(sleeper.pid))
        before = lock.read_bytes()
        r = _invoke(home, svc)
        after = lock.read_bytes() if lock.exists() else b"<deleted>"
        check("C-3 live lock: duplicate start is refused (exit 0)", r.returncode == 0, _text(r))
        check("C-3 live lock: diagnostic mentions another instance holds it",
              "already holds" in _text(r), _text(r))
        check("C-3 live lock: the live owner's lock was not deleted", lock.exists())
        check("C-3 live lock: the owner record was not modified", before == after,
              f"{before!r} != {after!r}")
        check("C-3 live lock: no worker command was started", "--worker-id" not in _text(r), _text(r))

    # 2. A gap in the owner record (the exact window the previous mkdir+write
    #    pattern exposed) is never treated as stale and never deleted.
    home = _new_home(root, "c3-empty-record")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_empty")
    lock = _locks(home) / "worker-alice.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_bytes(b"")
    r = _invoke(home, svc)
    check("C-3 empty owner record: fails closed (78)", r.returncode == 78, _text(r))
    check("C-3 empty owner record: diagnostic mentions it is not verifiable",
          "not verifiable" in _text(r), _text(r))
    check("C-3 empty owner record: the lock was NOT deleted", lock.exists())
    check("C-3 empty owner record: content is unchanged", lock.read_bytes() == b"")

    # 3. A malformed owner record is never deleted.
    home = _new_home(root, "c3-malformed")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_malformed")
    lock = _locks(home) / "worker-alice.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("this is not an owner record\n", encoding="utf-8")
    r = _invoke(home, svc)
    check("C-3 malformed owner record: fails closed (78)", r.returncode == 78, _text(r))
    check("C-3 malformed owner record: the lock was NOT deleted", lock.exists())

    # 4. An owner record without a verifiable start time is never deleted.
    home = _new_home(root, "c3-no-token")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_no_token")
    with _Sleeper() as sleeper:
        lock = _locks(home) / "worker-alice.lock"
        _write_lock(lock, sleeper.pid, None)
        r = _invoke(home, svc)
        check("C-3 record without start token: fails closed (78)", r.returncode == 78, _text(r))
        check("C-3 record without start token: the lock was NOT deleted", lock.exists())

    # 5. The previous on-disk format (directory lock, pid written afterwards) is
    #    never reclaimed blindly.
    home = _new_home(root, "c3-old-format")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_old")
    old = _locks(home) / "worker-alice.lock"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.mkdir()
    r = _invoke(home, svc)
    check("C-3 legacy directory lock: fails closed (78)", r.returncode == 78, _text(r))
    check("C-3 legacy directory lock: the directory was NOT deleted", old.is_dir())

    # 6. An unreadable owner record is never deleted.
    if os.geteuid() != 0:
        home = _new_home(root, "c3-unreadable")
        svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_unreadable")
        lock = _locks(home) / "worker-alice.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("pid=1\nstart=1\n", encoding="utf-8")
        lock.chmod(0o000)
        r = _invoke(home, svc)
        check("C-3 unreadable owner record: fails closed (78)", r.returncode == 78, _text(r))
        check("C-3 unreadable owner record: the lock was NOT deleted", lock.exists())
        lock.chmod(0o600)
    else:
        print("  [SKIP] C-3 unreadable owner record (running as root)")

    # 7. A lock whose owner is provably gone is recovered.
    home = _new_home(root, "c3-stale")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_stale")
    lock = _locks(home) / "worker-alice.lock"
    _write_lock(lock, 999999999, "1")
    r = _invoke(home, svc)
    check("C-3 dead owner: stale lock recovered and the run proceeds (exit 0)",
          r.returncode == 0, _text(r))
    check("C-3 dead owner: the worker command was produced", "--worker-id android-worker-alice" in _text(r),
          _text(r))
    check("C-3 dead owner: the reclaimed lock is cleaned up on exit", not lock.exists())

    # 8. PID reuse: the recorded PID is alive but is a different process.
    home = _new_home(root, "c3-pid-reuse")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_reuse")
    with _Sleeper() as sleeper:
        lock = _locks(home) / "worker-alice.lock"
        _write_lock(lock, sleeper.pid, "1")
        r = _invoke(home, svc)
        check("C-3 PID reuse (alive PID, different start time): recovered (exit 0)",
              r.returncode == 0, _text(r))
        check("C-3 PID reuse: the worker command was produced",
              "--worker-id android-worker-alice" in _text(r), _text(r))

    # 9. Bounded waiting when the registry lock is held by a live process.
    home = _new_home(root, "c3-registry-held")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_registry_held")
    with _Sleeper() as sleeper:
        reg_lock = home / ".platrixa" / "credential-registry.lock"
        _write_lock(reg_lock, sleeper.pid, _proc_token(sleeper.pid))
        before = reg_lock.read_bytes()
        started = time.monotonic()
        r = _invoke(home, svc, {"PLATRIXA_REGISTRY_LOCK_RETRIES": "3", "PLATRIXA_REGISTRY_LOCK_SLEEP": "0.1"})
        elapsed = time.monotonic() - started
        check("C-3 held registry lock: named instance fails closed (78)", r.returncode == 78, _text(r))
        check("C-3 held registry lock: waiting is bounded under 20s", elapsed < 20, f"{elapsed:.1f}s")
        check("C-3 held registry lock: the live holder's lock was NOT deleted", reg_lock.exists())
        check("C-3 held registry lock: the holder record was not modified",
              reg_lock.read_bytes() == before)
        check("C-3 held registry lock: no registry entry was written", _registry_files(home) == [],
              str([p.name for p in _registry_files(home)]))

    # 10. Concurrent registration of one credential: exactly one winner.
    #     Deterministic start via an explicit gate file.
    home = _new_home(root, "c3-concurrent-same")
    shared = "plx_c3_concurrent_same_value"
    svcs = []
    for name in ("alice", "bob", "carol", "dave"):
        svc, _e, _k = _make_instance(home, name, model_url, key=shared)
        svcs.append(svc)
    gate = home / "gate"
    procs = [_spawn_barrier(home, svc, gate) for svc in svcs]
    time.sleep(0.4)
    gate.write_text("go", encoding="utf-8")
    outs = _join(procs)
    winners = [rc for _t, rc in outs if rc == 0]
    losers = [rc for _t, rc in outs if rc == 78]
    check("C-3 concurrent same credential: exactly one process accepted",
          len(winners) == 1, str([rc for _t, rc in outs]))
    check("C-3 concurrent same credential: the other three rejected with 78",
          len(losers) == 3, str([rc for _t, rc in outs]))
    check("C-3 concurrent same credential: exactly one registry entry",
          len(_registry_files(home)) == 1, str([p.name for p in _registry_files(home)]))
    check("C-3 concurrent same credential: no lock or temp leftovers",
          not list((home / ".platrixa").rglob("*.lock*")) and
          not list((home / ".platrixa").rglob("*reclaim*")),
          str([str(p) for p in (home / ".platrixa").rglob("*.lock*")]))

    # 11. Concurrent registration of different credentials: no lost update.
    home = _new_home(root, "c3-concurrent-distinct")
    svcs = []
    for name in ("alice", "bob", "carol", "dave"):
        svc, _e, _k = _make_instance(home, name, model_url, key=f"plx_c3_distinct_{name}_value")
        svcs.append(svc)
    gate = home / "gate"
    procs = [_spawn_barrier(home, svc, gate) for svc in svcs]
    time.sleep(0.4)
    gate.write_text("go", encoding="utf-8")
    outs = _join(procs)
    check("C-3 concurrent distinct credentials: all four accepted",
          all(rc == 0 for _t, rc in outs), str([rc for _t, rc in outs]))
    check("C-3 concurrent distinct credentials: four registry entries",
          sorted(p.name for p in _registry_files(home)) ==
          ["alice.hash", "bob.hash", "carol.hash", "dave.hash"],
          str([p.name for p in _registry_files(home)]))
    check("C-3 concurrent distinct credentials: every entry is a 64-hex digest",
          all(len(p.read_text(encoding="utf-8").strip()) == 64 for p in _registry_files(home)))
    check("C-3 concurrent distinct credentials: no lock or temp leftovers",
          not list((home / ".platrixa").rglob("*.lock*")),
          str([str(p) for p in (home / ".platrixa").rglob("*.lock*")]))

    # 12. The instance lock is released on every normal exit path.
    home = _new_home(root, "c3-release")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_release")
    r = _invoke(home, svc)
    check("C-3 normal exit: lock released", r.returncode == 0 and not (_locks(home) / "worker-alice.lock").exists(),
          _text(r))
    r = _invoke(home, svc)
    check("C-3 restart after release: accepted", r.returncode == 0, _text(r))

    # 13. A lock that cannot be published atomically fails closed instead of
    #     degrading to the old pattern.
    if os.geteuid() != 0:
        home = _new_home(root, "c3-unpublishable")
        svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_c3_unpublishable")
        locks_dir = _locks(home)
        locks_dir.mkdir(parents=True, exist_ok=True)
        locks_dir.chmod(0o500)
        try:
            r = _invoke(home, svc)
        finally:
            locks_dir.chmod(0o700)
        check("C-3 unpublishable lock directory: fails closed (78)", r.returncode == 78, _text(r))
        check("C-3 unpublishable lock directory: no worker command was produced",
              "--worker-id" not in _text(r), _text(r))
    else:
        print("  [SKIP] C-3 unpublishable lock directory (running as root)")


# ---------------------------------------------------------------------------
# F-1: a lock that vanishes during acquisition is retried, not fatal
# ---------------------------------------------------------------------------
ADMISSION_INSTANCES = ("alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi")


def _race_bin(root: Path, real_ln: str) -> Path:
    """A PATH `ln` that emulates a peer removing the name during publication.

    `FAKE_LN_MODE=once` : the first call fails like EEXIST and leaves nothing
                          behind (the exact F-1 window), later calls are real.
    `FAKE_LN_MODE=always`: every call fails and leaves nothing behind (a
                          genuine, persistent publication error).
    """
    bin_dir = root / "race-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "ln"
    stub.write_text(
        "#!/bin/sh\n"
        'mode="${FAKE_LN_MODE:?}"\n'
        'state="${FAKE_LN_STATE:?}"\n'
        'n=$(cat "$state" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        'echo "$n" >"$state"\n'
        'if [ "$mode" = "always" ]; then\n'
        '    : > "$3" 2>/dev/null; rm -f "$3" 2>/dev/null; exit 1\n'
        "fi\n"
        'if [ "$n" = "1" ]; then\n'
        '    : > "$3" 2>/dev/null; rm -f "$3" 2>/dev/null; exit 1\n'
        "fi\n"
        f'exec {real_ln} "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bin_dir


def _lock_leftovers(home: Path) -> list[str]:
    return [str(p) for p in (home / ".platrixa").rglob("*.lock*")] + \
           [str(p) for p in (home / ".platrixa").rglob("*.tmp*")]


def check_f1_lock_retry(root: Path, model_url: str) -> None:
    print("\n== F-1: lock vanished during acquisition is retried ==")
    real_ln = shutil.which("ln") or "/bin/ln"
    race_bin = _race_bin(root, real_ln)

    # 1. A peer publishes the instance lock and removes it between our failed
    #    `ln` and the existence re-check. The contender must retry and start.
    home = _new_home(root, "f1-vanishing")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_f1_vanishing_lock")
    state = home / "ln.state"
    r = _invoke(home, svc, {"PATH": f"{race_bin}:{BASE_ENV['PATH']}",
                            "FAKE_LN_MODE": "once", "FAKE_LN_STATE": str(state)})
    attempts = 0
    if state.is_file():
        try:
            attempts = int(state.read_text(encoding="utf-8").strip() or 0)
        except ValueError:
            attempts = 0
    check("F-1 vanishing lock: the contender still starts (exit 0)", r.returncode == 0, _text(r))
    check("F-1 vanishing lock: the contender retried publication (>= 2 attempts)",
          attempts >= 2, f"attempts={attempts}")
    check("F-1 vanishing lock: identity resolved normally",
          "--worker-id android-worker-alice" in _text(r), _text(r))
    check("F-1 vanishing lock: registration completed",
          (_registry(home) / "alice.hash").is_file(),
          str([p.name for p in _registry_files(home)]))
    check("F-1 vanishing lock: no lock or temp leftovers", not _lock_leftovers(home),
          str(_lock_leftovers(home)))

    # 2. The retry budget is bounded: a genuine, persistent publication error
    #    still fails closed, quickly, and never becomes an endless loop.
    home = _new_home(root, "f1-persistent-failure")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_f1_persistent")
    state = home / "ln.state"
    started = time.monotonic()
    r = _invoke(home, svc, {"PATH": f"{race_bin}:{BASE_ENV['PATH']}",
                            "FAKE_LN_MODE": "always", "FAKE_LN_STATE": str(state)})
    elapsed = time.monotonic() - started
    attempts = 0
    if state.is_file():
        try:
            attempts = int(state.read_text(encoding="utf-8").strip() or 0)
        except ValueError:
            attempts = 0
    check("F-1 persistent publication error: fails closed (78)", r.returncode == 78, _text(r))
    check("F-1 persistent publication error: retries are bounded (<= 150 attempts)",
          attempts <= 150, f"attempts={attempts}")
    check("F-1 persistent publication error: returns quickly (< 20s)", elapsed < 20, f"{elapsed:.1f}s")
    check("F-1 persistent publication error: no worker command was produced",
          "--worker-id" not in _text(r), _text(r))
    check("F-1 persistent publication error: no registry entry written",
          _registry_files(home) == [], str([p.name for p in _registry_files(home)]))

    # 3. An ambiguous lock that is still present is rejected, never retried
    #    into a false success.
    home = _new_home(root, "f1-ambiguous-present")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_f1_ambiguous")
    lock = _locks(home) / "worker-alice.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("pid=not-a-number\nstart=1\n", encoding="utf-8")
    r = _invoke(home, svc)
    check("F-1 ambiguous lock still present: fails closed (78)", r.returncode == 78, _text(r))
    check("F-1 ambiguous lock still present: the record was not deleted",
          lock.exists() and "pid=not-a-number" in lock.read_text(encoding="utf-8"))

    # 4. A live owner is never stolen while the vanished-lock retry is active.
    home = _new_home(root, "f1-live-owner")
    svc, _env, _key = _make_instance(home, "alice", model_url, key="plx_f1_live_owner")
    with _Sleeper() as sleeper:
        lock = _locks(home) / "worker-alice.lock"
        _write_lock(lock, sleeper.pid, _proc_token(sleeper.pid))
        before = lock.read_bytes()
        r = _invoke(home, svc)
        check("F-1 live owner: duplicate start refused without stealing (exit 0)",
              r.returncode == 0, _text(r))
        check("F-1 live owner: lock and record unchanged",
              lock.exists() and lock.read_bytes() == before)
        check("F-1 live owner: no worker command was produced",
              "--worker-id" not in _text(r), _text(r))


# ---------------------------------------------------------------------------
# F-1: synchronized eight-worker admission (distinct and same credentials)
# ---------------------------------------------------------------------------
def _admission_trial(home: Path, model_url: str, keys: dict[str, str]) -> dict[str, tuple[str, int]]:
    svcs = {}
    for name in ADMISSION_INSTANCES:
        svc, _e, _k = _make_instance(home, name, model_url, key=keys[name])
        svcs[name] = svc
    gate = home / "gate"
    procs = {name: _spawn_barrier(home, svc, gate) for name, svc in svcs.items()}
    time.sleep(0.4)
    gate.write_text("go", encoding="utf-8")
    outs = {}
    for name, proc in procs.items():
        out, err = proc.communicate(timeout=120)
        outs[name] = ((out or "") + (err or ""), proc.returncode)
    return outs


def check_f1_admission(root: Path, model_url: str, trials: int = 10) -> None:
    print("\n== F-1: synchronized eight-worker admission ==")

    distinct_ok = 0
    for trial in range(trials):
        home = _new_home(root, f"adm-distinct-{trial}")
        keys = {n: f"plx_adm_distinct_{n}_{trial}_value" for n in ADMISSION_INSTANCES}
        outs = _admission_trial(home, model_url, keys)
        rcs = {n: rc for n, (_t, rc) in outs.items()}
        entries = sorted(p.name for p in _registry_files(home))
        expected = sorted(f"{n}.hash" for n in ADMISSION_INSTANCES)
        ok = all(rc == 0 for rc in rcs.values()) and entries == expected and not _lock_leftovers(home)
        distinct_ok += 1 if ok else 0
        rejected = {n: t.strip().splitlines()[-1] for n, (t, rc) in outs.items() if rc != 0}
        print(f"  distinct trial {trial}: rcs={list(rcs.values())} entries={len(entries)} ok={ok}")
        check(f"F-1 admission distinct trial {trial}: all eight registered",
              ok, f"rcs={rcs} entries={entries} rejected={rejected} leftovers={_lock_leftovers(home)}")

    same_ok = 0
    for trial in range(trials):
        home = _new_home(root, f"adm-same-{trial}")
        shared = f"plx_adm_same_{trial}_value"
        keys = {n: shared for n in ADMISSION_INSTANCES}
        outs = _admission_trial(home, model_url, keys)
        rcs = {n: rc for n, (_t, rc) in outs.items()}
        accepted = [n for n, (_t, rc) in outs.items() if rc == 0]
        duplicates = [n for n, (t, rc) in outs.items() if rc == 78 and "already registered" in t]
        entries = sorted(p.name for p in _registry_files(home))
        ok = len(accepted) == 1 and len(duplicates) == 7 and len(entries) == 1 and not _lock_leftovers(home)
        same_ok += 1 if ok else 0
        unexpected = {n: t.strip().splitlines()[-1] for n, (t, rc) in outs.items()
                      if rc != 0 and "already registered" not in t}
        print(f"  same trial {trial}: rcs={list(rcs.values())} accepted={accepted} entries={entries} ok={ok}")
        check(f"F-1 admission same-credential trial {trial}: exactly one registered",
              ok, f"rcs={rcs} accepted={accepted} entries={entries} unexpected={unexpected}")

    print(f"  admission summary: distinct {distinct_ok}/{trials}, same-credential {same_ok}/{trials}")


# ---------------------------------------------------------------------------
# H-1: service identity bound to the real service directory
# ---------------------------------------------------------------------------
def _install_service(home: Path, name: str, model_url: str, key: str) -> Path:
    """A runit-shaped service directory that really contains the scripts."""
    svc_name = "platrixa-worker" if name == "default" else f"platrixa-worker-{name}"
    svc = home / "services" / svc_name
    (svc / "identity").mkdir(parents=True, exist_ok=True)
    shutil.copy2(RUN, svc / "run")
    (svc / "run").chmod(0o755)
    shutil.copy2(FINISH, svc / "finish")
    (svc / "finish").chmod(0o755)
    shutil.copy2(IDENTITY_LIB, svc / "identity" / "platrixa_instance_identity.sh")
    if name != "default":
        (svc / "instance.id").write_text(name + "\n", encoding="utf-8")
    _write_creds(home, name, model_url, key)
    return svc


def check_h1(root: Path, model_url: str) -> None:
    print("\n== H-1: service directory binding ==")

    # 1. Normal runit-style invocation, no override anywhere: the service
    #    directory and the identity come from $0.
    home = _new_home(root, "h1-runit")
    alice = _install_service(home, "alice", model_url, "plx_h1_alice")
    r = _invoke_script(alice / "run", home)
    check("H-1 runit-style invocation: exits 0", r.returncode == 0, _text(r))
    check("H-1 runit-style invocation: identity from the service directory",
          "--worker-id android-worker-alice" in _text(r), _text(r))
    check("H-1 runit-style invocation: per-instance key/status paths",
          "worker-alice.key" in _text(r) and "worker-alice.json" in _text(r)
          and (home / ".platrixa" / "worker-alice.env").is_file(), _text(r))
    check("H-1 runit-style invocation: registry entry written",
          (_registry(home) / "alice.hash").is_file(),
          str([p.name for p in _registry_files(home)]))

    # 2. Relative invocation from inside the service directory resolves the
    #    same identity (runit chdir behaviour).
    home = _new_home(root, "h1-relative")
    bob = _install_service(home, "bob", model_url, "plx_h1_bob")
    r = _invoke_script(Path("run"), home, cwd=bob)
    check("H-1 relative invocation from the service directory: exits 0",
          r.returncode == 0, _text(r))
    check("H-1 relative invocation: identity from the service directory",
          "--worker-id android-worker-bob" in _text(r), _text(r))

    # 3. An equivalent canonical spelling of the script's own directory is
    #    accepted (same directory, different spelling).
    home = _new_home(root, "h1-equivalent")
    carol = _install_service(home, "carol", model_url, "plx_h1_carol")
    r = _invoke_script(carol / "run", home,
                       extra={"PLATRIXA_SERVICE_DIR": str(carol) + "/./",
                              "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1"})
    check("H-1 equivalent override spelling of the same directory: accepted",
          r.returncode == 0, _text(r))
    check("H-1 equivalent override spelling: same identity",
          "--worker-id android-worker-carol" in _text(r), _text(r))

    # 4. Alice's service script pointed at Bob's service directory by
    #    configuration alone is refused.
    home = _new_home(root, "h1-cross")
    alice = _install_service(home, "alice", model_url, "plx_h1_alice_cross")
    bob = _install_service(home, "bob", model_url, "plx_h1_bob_cross")
    r = _invoke_script(alice / "run", home, extra={"PLATRIXA_SERVICE_DIR": str(bob)})
    text = _text(r)
    check("H-1 override to another service: refused (78)", r.returncode == 78, text)
    check("H-1 override to another service: diagnostic refuses the override",
          "refusing PLATRIXA_SERVICE_DIR" in text, text)
    check("H-1 override to another service: Bob's identity was never resolved",
          "android-worker-bob" not in text, text)
    check("H-1 override to another service: no env file was sourced",
          not (home / "env_sourced_marker").exists())
    check("H-1 override to another service: no worker command was produced",
          "--worker-id" not in text, text)

    # 5. A symlinked override is refused even with the test opt-in.
    home = _new_home(root, "h1-symlink")
    alice = _install_service(home, "alice", model_url, "plx_h1_alice_sym")
    bob = _install_service(home, "bob", model_url, "plx_h1_bob_sym")
    link = home / "bob-link"
    os.symlink(bob, link)
    r = _invoke_script(alice / "run", home,
                       extra={"PLATRIXA_SERVICE_DIR": str(link),
                              "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1"})
    check("H-1 symlinked override: refused (78)", r.returncode == 78, _text(r))
    check("H-1 symlinked override: diagnostic mentions symlink",
          "must not be a symlink" in _text(r), _text(r))

    # 6. A traversal spelling is refused.
    home = _new_home(root, "h1-traversal")
    alice = _install_service(home, "alice", model_url, "plx_h1_alice_trav")
    bob = _install_service(home, "bob", model_url, "plx_h1_bob_trav")
    r = _invoke_script(alice / "run", home,
                       extra={"PLATRIXA_SERVICE_DIR": str(alice) + "/../platrixa-worker-bob",
                              "PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE": "1"})
    check("H-1 traversal override: refused (78)", r.returncode == 78, _text(r))
    check("H-1 traversal override: diagnostic mentions escape",
          "escapes its parent" in _text(r), _text(r))

    # 7. finish cannot rotate or touch another instance's log.
    home = _new_home(root, "h1-finish-cross")
    alice = _install_service(home, "alice", model_url, "plx_h1_alice_fin")
    bob = _install_service(home, "bob", model_url, "plx_h1_bob_fin")
    logs = home / ".platrixa" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    bob_log = logs / "worker-bob.log"
    bob_log.write_text("b" * 4096, encoding="utf-8")
    r = _invoke_script(alice / "finish", home,
                       extra={"PLATRIXA_SERVICE_DIR": str(bob),
                              "PLATRIXA_LOG_MAX_BYTES": "1024",
                              "PLATRIXA_CONFIG_BACKOFF_S": "0"},
                       args=["78"])
    check("H-1 finish with a foreign service directory: refuses (78)",
          r.returncode == 78, _text(r))
    check("H-1 finish with a foreign service directory: Bob's log was not rotated",
          not (logs / "worker-bob.log.1").exists())
    check("H-1 finish with a foreign service directory: Bob's log is unchanged",
          bob_log.read_text(encoding="utf-8") == "b" * 4096)

    # 8. finish still rotates its own log through the normal path.
    home = _new_home(root, "h1-finish-own")
    alice = _install_service(home, "alice", model_url, "plx_h1_alice_own")
    logs = home / ".platrixa" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    alice_log = logs / "worker-alice.log"
    alice_log.write_text("a" * 4096, encoding="utf-8")
    r = _invoke_script(alice / "finish", home,
                       extra={"PLATRIXA_LOG_MAX_BYTES": "1024", "PLATRIXA_CONFIG_BACKOFF_S": "0"},
                       args=["78"])
    check("H-1 finish in its own service directory: exits 0", r.returncode == 0, _text(r))
    check("H-1 finish in its own service directory: rotates its own log",
          (logs / "worker-alice.log.1").exists())

    # 9. An isolated fixture can still override, but only with the explicit
    #    opt-in; the opt-in is the documented narrow exception.
    home = _new_home(root, "h1-fixture")
    fixture = home / "services" / "platrixa-worker-dave"
    fixture.mkdir(parents=True, exist_ok=True)
    (fixture / "instance.id").write_text("dave\n", encoding="utf-8")
    _write_creds(home, "dave", model_url, "plx_h1_dave")
    r = _invoke(home, fixture)
    check("H-1 explicit fixture opt-in: accepted", r.returncode == 0, _text(r))
    check("H-1 explicit fixture opt-in: identity follows the fixture service directory",
          "--worker-id android-worker-dave" in _text(r), _text(r))
    r = _invoke_script(RUN, home, extra={"PLATRIXA_SERVICE_DIR": str(fixture)})
    check("H-1 same override without the opt-in: refused (78)", r.returncode == 78, _text(r))


BASE_ENV_CLEAN: dict[str, str] = {}


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="platrixa-remediation-"))
    port = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port), _Models)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    model_url = f"http://127.0.0.1:{port}"
    fake_bin = _fake_bin(root)

    global BASE_ENV
    # Built explicitly rather than inherited so an ambient PLATRIXA_* variable
    # in the caller's shell cannot influence a case.
    BASE_ENV = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(root),
        "PREFIX": "/data/data/com.termux/files/usr",
        "PLATRIXA_REPO_DIR": str(ROOT),
        "PLATRIXA_PYTHON": PYTHON,
        "PLATRIXA_MODEL_HEALTH_URL": f"{model_url}/v1/models",
        "PLATRIXA_READINESS_ATTEMPTS": "2",
        "PLATRIXA_READINESS_INTERVAL": "0.1",
        "PLATRIXA_WORKER_PRINT_COMMAND": "1",
        "FAKE_CURL_FAILS": "0",
        "LC_ALL": "C",
    }

    try:
        check_c1(root, model_url)
        check_c2(root, model_url)
        check_c3(root, model_url)
        check_f1_lock_retry(root, model_url)
        check_f1_admission(root, model_url)
        check_h1(root, model_url)
    finally:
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
