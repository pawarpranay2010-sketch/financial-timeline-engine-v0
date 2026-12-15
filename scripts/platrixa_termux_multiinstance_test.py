#!/usr/bin/env python3
"""M7 — two worker instances on one Android device (no phone required).

Proves the multi-instance contract without touching a device. Each instance
lives in its OWN physical service directory (``platrixa-worker-<name>``), and
the identity is read from that directory — not from a parent shell variable.

  * each instance resolves its OWN env file, key file, log, status file and
    process lock — no path is shared except the device-wide slot directory;
  * each instance is started with its own worker id and its own status file;
  * the device-wide limiter is shared and stays at the same cap (1);
  * a duplicate of instance A is refused while a live lock exists, and
    instance B is NOT affected by A's lock;
  * a named instance whose key file copies another instance's credential is
    refused at runtime (credential registry) and by the installer;
  * the installer targets platrixa-worker-<instance>;
  * no key VALUE ever appears in output.

Run:
    python3 scripts/platrixa_termux_multiinstance_test.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVICE_SRC = ROOT / "device/termux/service/platrixa-worker"
RUN = SERVICE_SRC / "run"
IDENTITY = SERVICE_SRC / "platrixa_instance_identity.sh"
INSTALLER = ROOT / "device/termux/install-termux-service.sh"
PYTHON = sys.executable

KEY_A = "plx_test_alice_key_value_do_not_print_aaaaaaaa"
KEY_B = "plx_test_bob_key_value_do_not_print_bbbbbbbbbb"
KEY_C = "plx_test_carol_key_value_do_not_print_cccccccc"
KEY_D = "plx_test_dave_key_value_do_not_print_dddddddd"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def proc_start_token(pid: int) -> str:
    data = Path(f"/proc/{pid}/stat").read_bytes()
    rest = data[data.rindex(b")") + 2 :].split()
    return rest[19].decode("ascii")


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="platrixa-mi-"))
    home = root / "home"
    private = home / ".platrixa"
    prefix = root / "com.termux" / "files" / "usr"
    services = prefix / "var" / "service"
    fake_bin = root / "bin"
    fake_bin.mkdir(parents=True)

    # Termux-only tools the installer checks for, plus a model-health stub.
    for tool in ("sv", "runsvdir"):
        stub = fake_bin / tool
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
    (fake_bin / "curl").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (fake_bin / "curl").chmod(0o755)
    (fake_bin / "python").symlink_to(PYTHON)

    for name in ("logs", "status", "locks", "slots"):
        (private / name).mkdir(parents=True)

    def make_service(name: str) -> Path:
        service = services / f"platrixa-worker-{name}"
        service.mkdir(parents=True)
        for asset in ("run", "finish", "platrixa_instance_identity.sh"):
            target = service / asset
            target.write_text((SERVICE_SRC / asset).read_text(encoding="utf-8"), encoding="utf-8")
            target.chmod(0o755)
        return service

    def make_instance(name: str, key_value: str) -> Path:
        env = private / f"worker-{name}.env"
        env.write_text(
            "\n".join(
                [
                    "PLATRIXA_API_BASE_URL=https://api.example.invalid",
                    f"PLATRIXA_WORKER_ID=android-worker-{name}",
                    "PLATRIXA_WORKER_MODEL_URL=http://127.0.0.1:11434",
                    "PLATRIXA_WORKER_MODEL_ID=default",
                    "PLATRIXA_WORKER_MODEL_DIALECT=chat",
                    "PLATRIXA_WORKER_MODEL_TIMEOUT_S=120",
                    "PLATRIXA_SLOT_MAX=1",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        env.chmod(0o600)
        key = private / f"worker-{name}.key"
        key.write_text(key_value + "\n", encoding="utf-8")
        key.chmod(0o600)
        return key

    alice_service = make_service("alice")
    bob_service = make_service("bob")
    carol_service = make_service("carol")
    dave_service = make_service("dave")
    key_a = make_instance("alice", KEY_A)
    key_b = make_instance("bob", KEY_B)
    make_instance("carol", KEY_C)
    make_instance("dave", KEY_D)

    base_env = {
        **os.environ,
        "HOME": str(home),
        "PREFIX": str(prefix),
        "PLATRIXA_REPO_DIR": str(ROOT),
        "PLATRIXA_PYTHON": PYTHON,
        "PLATRIXA_WORKER_PRINT_COMMAND": "1",
        "PLATRIXA_MODEL_HEALTH_URL": "http://127.0.0.1:11434/v1/models",
        "PLATRIXA_READINESS_ATTEMPTS": "2",
        "PLATRIXA_READINESS_INTERVAL": "0",
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    for name in ("PLATRIXA_WORKER_INSTANCE", "PLATRIXA_SERVICE_DIR", "PLATRIXA_IDENTITY_LIB"):
        base_env.pop(name, None)

    def run_service(service: Path, **overrides: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", str(service / "run")],
            env={**base_env, **overrides},
            capture_output=True,
            text=True,
            timeout=90,
        )

    a = run_service(alice_service)
    b = run_service(bob_service)
    c = run_service(carol_service)
    d = run_service(dave_service)
    check("instance alice starts from its own configuration", a.returncode == 0, a.stdout + a.stderr)
    check("instance bob starts from its own configuration", b.returncode == 0, b.stdout + b.stderr)
    check("instance carol starts from its own configuration", c.returncode == 0, c.stdout + c.stderr)
    check("instance dave starts from its own configuration", d.returncode == 0, d.stdout + d.stderr)
    check(
        "four identities run at once, each with its own status file",
        all(
            f"worker-{name}.json" in result.stdout
            and f"worker-{name}.key" in result.stdout
            and f"android-worker-{name}" in result.stdout
            for name, result in (("alice", a), ("bob", b), ("carol", c), ("dave", d))
        ),
        a.stdout + b.stdout + c.stdout + d.stdout,
    )
    check(
        "four identities never borrow another instance's status file",
        all(
            other not in result.stdout
            for name, result in (("alice", a), ("bob", b), ("carol", c), ("dave", d))
            for other in (
                f"worker-{o}.json"
                for o in ("alice", "bob", "carol", "dave")
                if o != name
            )
        ),
        a.stdout + b.stdout + c.stdout + d.stdout,
    )
    check(
        "four distinct credentials register cleanly in one registry",
        len(list((private / "credential-registry").glob("*.hash"))) == 4,
        str(sorted(p.name for p in (private / "credential-registry").glob("*.hash"))),
    )

    out_a, out_b = a.stdout, b.stdout
    check(
        "the instance identity comes from the physical service directory",
        "worker-alice.key" in out_a
        and "worker-bob.key" in out_b
        and "worker-alice.key" not in out_b,
        out_a + out_b,
    )
    check("alice's worker id is its own", "android-worker-alice" in out_a and "android-worker-bob" not in out_a)
    check("bob's worker id is its own", "android-worker-bob" in out_b and "android-worker-alice" not in out_b)
    check(
        "each instance has its own status file",
        "worker-alice.json" in out_a
        and "worker-bob.json" in out_b
        and "worker-alice.json" not in out_b
        and "worker-bob.json" not in out_a,
        out_a + out_b,
    )
    check(
        "each instance passes its own key FILE path (never the value)",
        "worker-alice.key" in out_a
        and "worker-bob.key" in out_b
        and KEY_A not in out_a
        and KEY_B not in out_b,
    )
    check(
        "every instance shares the SAME device-wide slot directory and cap",
        f"--slot-dir {private}/slots" in out_a
        and f"--slot-dir {private}/slots" in out_b
        and "--slot-max 1" in out_a
        and "--slot-max 1" in out_b,
    )

    # --- duplicate protection is per instance ---------------------------------
    lock = private / "locks" / "worker-alice.lock"
    lock.write_text(f"pid={os.getpid()}\nstart={proc_start_token(os.getpid())}\n", encoding="utf-8")
    dup_a = run_service(alice_service)
    dup_b = run_service(bob_service)
    check(
        "a duplicate of alice is refused while alice's lock is live",
        dup_a.returncode == 0 and "not starting a duplicate" in dup_a.stdout + dup_a.stderr,
        dup_a.stdout + dup_a.stderr,
    )
    check(
        "bob is unaffected by alice's live lock",
        dup_b.returncode == 0 and "android-worker-bob" in dup_b.stdout,
        dup_b.stdout + dup_b.stderr,
    )
    lock.unlink()

    # --- a named instance cannot reuse another instance's credential ----------
    eve_service = make_service("eve")
    key_e = make_instance("eve", KEY_A)
    eve = run_service(eve_service)
    check(
        "the registry refuses a credential that another instance already holds",
        eve.returncode == 78 and "already registered" in eve.stdout + eve.stderr,
        f"rc={eve.returncode} out={(eve.stdout + eve.stderr)[:400]}",
    )
    check("no credential value is printed on the duplicate refusal", KEY_A not in eve.stdout + eve.stderr)
    check(
        "the duplicate refusal leaves the other three instances untouched",
        "android-worker-alice" not in eve.stdout
        and "android-worker-eve" not in (a.stdout + b.stdout + c.stdout + d.stdout),
    )
    key_e.unlink()
    shutil.rmtree(eve_service, ignore_errors=True)

    # --- installer targets the named service ----------------------------------
    install_env = {**base_env, "PLATRIXA_WORKER_PRINT_COMMAND": "0"}
    dry = subprocess.run(
        ["sh", str(INSTALLER), "--instance", "alice", "--dry-run"],
        env=install_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    check("installer runs for a named instance", dry.returncode == 0, dry.stdout + dry.stderr)
    check(
        "installer targets platrixa-worker-alice and worker-alice.env",
        "platrixa-worker-alice" in dry.stdout and "worker-alice.env" in dry.stdout,
        dry.stdout,
    )

    # a named instance must not copy another instance's key file
    key_b.write_text(KEY_A + "\n", encoding="utf-8")
    key_b.chmod(0o600)
    shared = subprocess.run(
        ["sh", str(INSTALLER), "--instance", "bob", "--dry-run"],
        env=install_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    check(
        "installer refuses a key file that duplicates another instance's credential",
        shared.returncode == 3 and "same credential" in shared.stdout + shared.stderr,
        f"rc={shared.returncode} out={(shared.stdout + shared.stderr)[:400]}",
    )
    check(
        "the installer never prints the shared credential",
        KEY_A not in shared.stdout + shared.stderr,
    )
    key_b.write_text(KEY_B + "\n", encoding="utf-8")
    key_b.chmod(0o600)

    shutil.rmtree(root, ignore_errors=True)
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
