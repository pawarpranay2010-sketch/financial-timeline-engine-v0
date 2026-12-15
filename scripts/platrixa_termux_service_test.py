#!/usr/bin/env python3
"""Platrixa S2 — Termux service definition checks (no device required).

Validates the runit/boot assets in ``device/termux/`` by executing the POSIX
shell scripts against a disposable fixture: fake HOME, fake repo, fake
``curl`` and a copied service directory. Nothing here touches Android, Termux,
Railway, a model server, or a real credential.

Covered:
  * POSIX syntax of every shipped script (run, finish, identity resolver, boot,
    installer);
  * the instance identity comes from the PHYSICAL service directory name;
  * a conflicting ``instance.id`` or ``PLATRIXA_WORKER_INSTANCE`` fails closed;
  * ``PLATRIXA_SERVICE_DIR`` / ``PLATRIXA_IDENTITY_LIB`` overrides are refused;
  * the env template has the required keys (and no secret literals);
  * missing env file / missing key file / insecure key permissions refuse;
  * a missing required variable refuses;
  * the model-readiness wait exits 75 (EX_TEMPFAIL) when the model never comes up;
  * it starts after the model becomes reachable, in dry-run mode;
  * the exact worker argv is correct and never contains the key value;
  * a live duplicate is refused, and a STALE lock is reclaimed;
  * `finish` applies bounded backoff and rotates an oversized log;
  * the installer refuses a non-Termux PREFIX.

Run: python scripts/platrixa_termux_service_test.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TERMUX_DIR = REPO_ROOT / "device" / "termux"
SERVICE_SRC = TERMUX_DIR / "service" / "platrixa-worker"
RUN_SCRIPT = SERVICE_SRC / "run"
FINISH_SCRIPT = SERVICE_SRC / "finish"
IDENTITY_SCRIPT = SERVICE_SRC / "platrixa_instance_identity.sh"
BOOT_SCRIPT = TERMUX_DIR / "boot" / "platrixa-worker-boot.sh"
INSTALL_SCRIPT = TERMUX_DIR / "install-termux-service.sh"
ENV_EXAMPLE = TERMUX_DIR / "worker.env.example"

KEY_VALUE = "plx_test_key_value_do_not_leak"

PASSED = 0
FAILED: list = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED
    if ok:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name} — {detail}")


def write(path: Path, text: str, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def proc_start_token(pid: int) -> str:
    """Field 22 of /proc/<pid>/stat: the process start time."""
    data = Path(f"/proc/{pid}/stat").read_bytes()
    rest = data[data.rindex(b")") + 2 :].split()
    return rest[19].decode("ascii")


def write_lock(path: Path, pid: int, start: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    token = proc_start_token(pid) if start is None else str(start)
    path.write_text(f"pid={pid}\nstart={token}\n", encoding="utf-8")


class Sandbox:
    """A fake device filesystem: HOME, repo, PREFIX and a service tree."""

    def __init__(self, service_name: str = "platrixa-worker", instance: str | None = None):
        self.root = Path(tempfile.mkdtemp(prefix="platrixa_s2_"))
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.bin = self.root / "bin"
        self.prefix = self.root / "com.termux" / "files" / "usr"
        self.service_name = service_name
        self.instance = instance
        if instance in (None, "default"):
            self.suffix = ""
        else:
            self.suffix = f"-{instance}"
        self.service_dir = self.prefix / "var" / "service" / service_name
        self.run_script = self.service_dir / "run"
        self.finish_script = self.service_dir / "finish"
        self.env_file = self.home / ".platrixa" / f"worker{self.suffix}.env"
        self.key_file = self.home / ".platrixa" / f"worker{self.suffix}.key"
        self.log_dir = self.home / ".platrixa" / "logs"
        self.lock_path = self.home / ".platrixa" / "locks" / f"worker{self.suffix}.lock"
        self.curl_state = self.root / "curl.state"

        for name in ("run", "finish", "platrixa_instance_identity.sh"):
            write(self.service_dir / name, (SERVICE_SRC / name).read_text(encoding="utf-8"), 0o755)
        write(
            self.repo / "scripts" / "platrixa_outbound_inference_worker.py",
            "# stub worker for the service test\n",
            0o644,
        )
        # Fake curl: fails FAKE_CURL_FAILS times, then reports a model list.
        write(
            self.bin / "curl",
            "#!/bin/sh\n"
            'state="${FAKE_CURL_STATE:?}"\n'
            'n=$(cat "$state" 2>/dev/null || echo 0)\n'
            "n=$((n + 1))\n"
            'echo "$n" >"$state"\n'
            'if [ "$n" -le "${FAKE_CURL_FAILS:-0}" ]; then exit 7; fi\n'
            'echo \'{"object":"list","data":[{"id":"default"}]}\'\n',
        )
        self.write_env()
        write(self.key_file, KEY_VALUE + "\n", 0o600)
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def write_env(self, **overrides: str) -> None:
        values = {
            "PLATRIXA_API_BASE_URL": "https://api.example.test",
            "PLATRIXA_WORKER_ID": f"android-test-worker{self.suffix}",
            "PLATRIXA_WORKER_MODEL_URL": "http://127.0.0.1:11434",
            "PLATRIXA_WORKER_MODEL_ID": "default",
        }
        values.update(overrides)
        body = "# test env\n" + "".join(f"{k}={v}\n" for k, v in values.items() if v)
        self.env_file.parent.mkdir(parents=True, exist_ok=True)
        write(self.env_file, body, 0o600)

    def write_instance_id(self, value: str) -> Path:
        return write(self.service_dir / "instance.id", value + "\n", 0o644)

    def env(self, **overrides: str) -> dict:
        env = dict(os.environ)
        env.pop("PLATRIXA_WORKER_INSTANCE", None)
        env.pop("PLATRIXA_SERVICE_DIR", None)
        env.pop("PLATRIXA_IDENTITY_LIB", None)
        env["PATH"] = f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}"
        env.update(
            {
                "HOME": str(self.home),
                "PREFIX": str(self.prefix),
                "PLATRIXA_REPO_DIR": str(self.repo),
                "PLATRIXA_PYTHON": sys.executable,
                "PLATRIXA_LOG_DIR": str(self.log_dir),
                "PLATRIXA_WORKER_ENV_FILE": str(self.env_file),
                "PLATRIXA_WORKER_KEY_FILE": str(self.key_file),
                "PLATRIXA_MODEL_HEALTH_URL": "http://127.0.0.1:11434/v1/models",
                "PLATRIXA_READINESS_ATTEMPTS": "2",
                "PLATRIXA_READINESS_INTERVAL": "0",
                "FAKE_CURL_STATE": str(self.curl_state),
                "FAKE_CURL_FAILS": "0",
            }
        )
        env.update(overrides)
        return env

    def run(self, **overrides: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", str(self.run_script)],
            env=self.env(**overrides),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def finish(self, code: str = "0", **overrides: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", str(self.finish_script), code],
            env=self.env(**overrides),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def output_of(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "") + (result.stderr or "")


# ---------------------------------------------------------------------------
# 1. Syntax + template
# ---------------------------------------------------------------------------


def test_shell_syntax() -> None:
    for script in (RUN_SCRIPT, FINISH_SCRIPT, IDENTITY_SCRIPT, BOOT_SCRIPT, INSTALL_SCRIPT):
        result = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, timeout=20)
        check(
            f"{script.name} is valid POSIX shell",
            result.returncode == 0,
            (result.stderr or "").strip(),
        )


def test_env_template() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    required = (
        "PLATRIXA_API_BASE_URL",
        "PLATRIXA_WORKER_ID",
        "PLATRIXA_WORKER_MODEL_URL",
        "PLATRIXA_WORKER_MODEL_ID",
        "PLATRIXA_SLOT_MAX=1",
    )
    check(
        "env template declares every required setting",
        all(name in text for name in required),
        f"missing {[n for n in required if n not in text]}",
    )
    check(
        "env template points at the loopback model endpoint",
        "PLATRIXA_WORKER_MODEL_URL=http://127.0.0.1:11434" in text,
        "loopback default missing",
    )
    check(
        "env template contains no secret-looking literal",
        "plx_" not in text and "sk-" not in text.lower(),
        "a secret literal appears in the template",
    )


# ---------------------------------------------------------------------------
# 2. Physical service-directory identity
# ---------------------------------------------------------------------------


def test_default_service_directory_resolves() -> None:
    box = Sandbox()
    try:
        result = box.run(PLATRIXA_WORKER_PRINT_COMMAND="1")
        text = output_of(result)
        check(
            "the legacy platrixa-worker directory resolves to the default instance",
            result.returncode == 0 and f"worker{box.suffix}.key" in text,
            f"rc={result.returncode} out={text[:300]}",
        )
    finally:
        box.cleanup()


def test_named_service_directory_resolves() -> None:
    box = Sandbox(service_name="platrixa-worker-alice", instance="alice")
    try:
        result = box.run(PLATRIXA_WORKER_PRINT_COMMAND="1")
        text = output_of(result)
        check(
            "a named directory resolves from the directory name alone (no env var)",
            result.returncode == 0
            and "worker-alice.key" in text
            and "worker-alice.json" in text
            and "android-test-worker-alice" in text,
            f"rc={result.returncode} out={text[:400]}",
        )
        check(
            "the key value never appears in the output",
            KEY_VALUE not in text,
            "the key value leaked",
        )
    finally:
        box.cleanup()


def test_instance_file_must_agree() -> None:
    box = Sandbox(service_name="platrixa-worker-alice", instance="alice")
    try:
        box.write_instance_id("alice")
        agreeing = box.run(PLATRIXA_WORKER_PRINT_COMMAND="1")
        check(
            "an agreeing instance.id is accepted",
            agreeing.returncode == 0,
            f"rc={agreeing.returncode} out={output_of(agreeing)[:300]}",
        )
        box.write_instance_id("bob")
        conflicting = box.run(PLATRIXA_WORKER_PRINT_COMMAND="1")
        check(
            "a conflicting instance.id fails closed (78)",
            conflicting.returncode == 78 and "conflicting identity sources" in output_of(conflicting),
            f"rc={conflicting.returncode} out={output_of(conflicting)[:300]}",
        )
    finally:
        box.cleanup()


def test_environment_identity_must_agree() -> None:
    box = Sandbox(service_name="platrixa-worker-alice", instance="alice")
    try:
        agreeing = box.run(PLATRIXA_WORKER_INSTANCE="alice", PLATRIXA_WORKER_PRINT_COMMAND="1")
        check(
            "an agreeing PLATRIXA_WORKER_INSTANCE is accepted",
            agreeing.returncode == 0,
            f"rc={agreeing.returncode} out={output_of(agreeing)[:300]}",
        )
        conflicting = box.run(PLATRIXA_WORKER_INSTANCE="bob", PLATRIXA_WORKER_PRINT_COMMAND="1")
        check(
            "a conflicting PLATRIXA_WORKER_INSTANCE fails closed (78)",
            conflicting.returncode == 78
            and "conflicting identity sources" in output_of(conflicting),
            f"rc={conflicting.returncode} out={output_of(conflicting)[:300]}",
        )
    finally:
        box.cleanup()


def test_unknown_service_directory_refused() -> None:
    box = Sandbox(service_name="platrixa-service", instance=None)
    try:
        result = box.run(PLATRIXA_WORKER_PRINT_COMMAND="1")
        check(
            "a directory that is not platrixa-worker[-name] fails closed (78)",
            result.returncode == 78 and "identity" in output_of(result).lower(),
            f"rc={result.returncode} out={output_of(result)[:300]}",
        )
    finally:
        box.cleanup()


def test_identity_overrides_refused() -> None:
    box = Sandbox()
    try:
        service_override = box.run(
            PLATRIXA_SERVICE_DIR=str(box.service_dir), PLATRIXA_WORKER_PRINT_COMMAND="1"
        )
        check(
            "PLATRIXA_SERVICE_DIR is refused without the fixture opt-in (78)",
            service_override.returncode == 78
            and "PLATRIXA_SERVICE_DIR" in output_of(service_override),
            f"rc={service_override.returncode} out={output_of(service_override)[:300]}",
        )
        lib_override = box.run(
            PLATRIXA_IDENTITY_LIB=str(box.service_dir / "platrixa_instance_identity.sh"),
            PLATRIXA_WORKER_PRINT_COMMAND="1",
        )
        check(
            "PLATRIXA_IDENTITY_LIB is refused without the fixture opt-in (78)",
            lib_override.returncode == 78 and "PLATRIXA_IDENTITY_LIB" in output_of(lib_override),
            f"rc={lib_override.returncode} out={output_of(lib_override)[:300]}",
        )
        foreign_lib = box.run(
            PLATRIXA_IDENTITY_LIB=str(box.root / "elsewhere" / "platrixa_instance_identity.sh"),
            PLATRIXA_ALLOW_IDENTITY_LIB_OVERRIDE="1",
            PLATRIXA_WORKER_PRINT_COMMAND="1",
        )
        check(
            "an opted-in resolver outside the service directory is refused (78)",
            foreign_lib.returncode == 78,
            f"rc={foreign_lib.returncode} out={output_of(foreign_lib)[:300]}",
        )
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------
# 3. Refusals (exit 78 = EX_CONFIG)
# ---------------------------------------------------------------------------


def test_missing_env_file_refused() -> None:
    box = Sandbox()
    try:
        result = box.run(PLATRIXA_WORKER_ENV_FILE=str(box.root / "absent.env"))
        check(
            "missing env file exits 78",
            result.returncode == 78,
            f"rc={result.returncode} out={output_of(result)[:200]}",
        )
    finally:
        box.cleanup()


def test_missing_key_file_refused() -> None:
    box = Sandbox()
    try:
        box.key_file.unlink()
        result = box.run()
        check(
            "missing key file exits 78",
            result.returncode == 78,
            f"rc={result.returncode} out={output_of(result)[:200]}",
        )
    finally:
        box.cleanup()


def test_insecure_key_permissions_refused() -> None:
    box = Sandbox()
    try:
        box.key_file.chmod(0o644)
        result = box.run()
        text = output_of(result)
        check(
            "world-readable key file exits 78",
            result.returncode == 78,
            f"rc={result.returncode} out={text[:200]}",
        )
        check(
            "permission refusal names the chmod fix and not the key",
            "chmod 600" in text and KEY_VALUE not in text,
            text[:200],
        )
    finally:
        box.cleanup()


def test_missing_required_variable_refused() -> None:
    box = Sandbox()
    try:
        box.write_env(PLATRIXA_WORKER_ID="")
        result = box.run()
        check(
            "missing PLATRIXA_WORKER_ID exits 78",
            result.returncode == 78 and "PLATRIXA_WORKER_ID" in output_of(result),
            f"rc={result.returncode} out={output_of(result)[:200]}",
        )
    finally:
        box.cleanup()


def test_env_file_cannot_change_identity() -> None:
    box = Sandbox(service_name="platrixa-worker-alice", instance="alice")
    try:
        box.write_env(INSTANCE="bob")
        result = box.run(PLATRIXA_WORKER_PRINT_COMMAND="1")
        check(
            "an env file that changes INSTANCE fails closed (78)",
            result.returncode == 78 and "protected variable" in output_of(result),
            f"rc={result.returncode} out={output_of(result)[:300]}",
        )
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------
# 4. Readiness behaviour
# ---------------------------------------------------------------------------


def test_model_never_ready_exits_tempfail() -> None:
    box = Sandbox()
    try:
        result = box.run(FAKE_CURL_FAILS="99", PLATRIXA_READINESS_ATTEMPTS="2")
        text = output_of(result)
        check(
            "a model that never answers exits 75 (EX_TEMPFAIL)",
            result.returncode == 75,
            f"rc={result.returncode} out={text[:300]}",
        )
        check(
            "the wait is logged with bounded attempts",
            "attempt 1/2" in text and "attempt 2/2" in text,
            text[:300],
        )
        check(
            "no job is started while the model is down",
            "starting worker" not in text,
            text[:300],
        )
    finally:
        box.cleanup()


def test_model_recovery_allows_start_dry_run() -> None:
    box = Sandbox()
    try:
        result = box.run(
            FAKE_CURL_FAILS="1", PLATRIXA_READINESS_ATTEMPTS="4", PLATRIXA_WORKER_DRY_RUN="1"
        )
        text = output_of(result)
        check(
            "a late model is waited for, then validated",
            result.returncode == 0 and "dry run OK" in text,
            f"rc={result.returncode} out={text[:300]}",
        )
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------
# 5. Exact worker argv, no secrets
# ---------------------------------------------------------------------------


def test_worker_command_contract() -> None:
    box = Sandbox()
    try:
        result = box.run(PLATRIXA_WORKER_PRINT_COMMAND="1")
        text = output_of(result)
        expected = (
            "--api-base-url https://api.example.test",
            f"--api-key-file {box.key_file}",
            "--worker-id android-test-worker",
            "--model-url http://127.0.0.1:11434",
            "--model-id default",
            "--model-dialect chat",
            "--verbose",
        )
        check(
            "the worker is started with the configured loopback model and ids",
            result.returncode == 0 and all(piece in text for piece in expected),
            f"rc={result.returncode} out={text[:400]}",
        )
        check(
            "the printed command never contains the key value",
            KEY_VALUE not in text,
            "the key value leaked into the command output",
        )
        check(
            "the key is passed by file path, not value",
            "--api-key " not in text,
            text[:300],
        )
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------
# 6. Duplicate protection (atomic lock)
# ---------------------------------------------------------------------------


def test_live_duplicate_refused() -> None:
    box = Sandbox()
    try:
        write_lock(box.lock_path, os.getpid())
        result = box.run(PLATRIXA_WORKER_DRY_RUN="1")
        text = output_of(result)
        check(
            "a live duplicate is refused without starting a second worker",
            result.returncode == 0 and "not starting a duplicate" in text,
            f"rc={result.returncode} out={text[:300]}",
        )
    finally:
        box.cleanup()


def test_stale_lock_is_reclaimed() -> None:
    box = Sandbox()
    try:
        write_lock(box.lock_path, 999999, start=12345)
        result = box.run(PLATRIXA_WORKER_DRY_RUN="1")
        text = output_of(result)
        check(
            "a stale lock from a dead worker is reclaimed",
            result.returncode == 0 and "dry run OK" in text,
            f"rc={result.returncode} out={text[:300]}",
        )
    finally:
        box.cleanup()


def test_malformed_lock_fails_closed() -> None:
    box = Sandbox()
    try:
        box.lock_path.parent.mkdir(parents=True, exist_ok=True)
        box.lock_path.write_text("", encoding="utf-8")
        result = box.run(PLATRIXA_WORKER_DRY_RUN="1")
        check(
            "an empty owner record fails closed instead of being treated as stale",
            result.returncode == 78 and "lock" in output_of(result),
            f"rc={result.returncode} out={output_of(result)[:300]}",
        )
        check(
            "the malformed lock is not deleted",
            box.lock_path.exists(),
            "the lock file was removed",
        )
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------
# 7. finish: backoff + rotation
# ---------------------------------------------------------------------------


def test_finish_backoff_and_rotation() -> None:
    box = Sandbox()
    try:
        log_file = box.log_dir / "worker.log"
        log_file.write_text("x" * 4096, encoding="utf-8")
        overrides = dict(
            PLATRIXA_LOG_MAX_BYTES="1024",
            PLATRIXA_CONFIG_BACKOFF_S="0",
            PLATRIXA_RESTART_BACKOFF_S="0",
        )
        result = box.finish("78", **overrides)
        check(
            "finish exits 0 (runit keeps supervising)",
            result.returncode == 0,
            f"rc={result.returncode} err={result.stderr[:200]}",
        )
        check(
            "finish rotates an oversized log",
            (box.log_dir / "worker.log.1").exists(),
            "worker.log.1 was not created",
        )
        clean = box.finish("0", **overrides)
        check("finish treats a clean exit as immediate", clean.returncode == 0, clean.stderr[:200])
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------
# 8. installer refuses a non-Termux environment
# ---------------------------------------------------------------------------


def test_installer_requires_termux() -> None:
    result = subprocess.run(
        ["sh", str(INSTALL_SCRIPT)],
        env={**os.environ, "PREFIX": "/usr", "HOME": tempfile.gettempdir()},
        capture_output=True,
        text=True,
        timeout=20,
    )
    check(
        "installer refuses a non-Termux PREFIX",
        result.returncode == 2 and "must run inside Termux" in (result.stderr + result.stdout),
        f"rc={result.returncode} out={(result.stdout + result.stderr)[:200]}",
    )


def main() -> int:
    print("=" * 78)
    print("Platrixa S2 — Termux worker service definition checks")
    print("=" * 78)
    sections = (
        ("A. Scripts and env template", (test_shell_syntax, test_env_template)),
        (
            "B. Physical service-directory identity",
            (
                test_default_service_directory_resolves,
                test_named_service_directory_resolves,
                test_instance_file_must_agree,
                test_environment_identity_must_agree,
                test_unknown_service_directory_refused,
                test_identity_overrides_refused,
            ),
        ),
        (
            "C. Configuration refusals",
            (
                test_missing_env_file_refused,
                test_missing_key_file_refused,
                test_insecure_key_permissions_refused,
                test_missing_required_variable_refused,
                test_env_file_cannot_change_identity,
            ),
        ),
        (
            "D. Model readiness wait",
            (test_model_never_ready_exits_tempfail, test_model_recovery_allows_start_dry_run),
        ),
        ("E. Worker command contract", (test_worker_command_contract,)),
        (
            "F. Duplicate protection",
            (
                test_live_duplicate_refused,
                test_stale_lock_is_reclaimed,
                test_malformed_lock_fails_closed,
            ),
        ),
        ("G. Supervisor finish", (test_finish_backoff_and_rotation,)),
        ("H. Installer", (test_installer_requires_termux,)),
    )
    for title, tests in sections:
        print(f"\n{title}")
        for test in tests:
            try:
                test()
            except BaseException as exc:  # noqa: BLE001
                check(test.__name__, False, f"{type(exc).__name__}: {exc}")

    total = PASSED + len(FAILED)
    print("\n" + "=" * 78)
    print(f"RESULT: {PASSED}/{total} Termux service checks passed")
    for name, detail in FAILED:
        print(f"  FAIL {name} — {detail}")
    print("=" * 78)
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
