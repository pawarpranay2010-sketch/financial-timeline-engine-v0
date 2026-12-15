#!/usr/bin/env python3
"""Termux installer and boot hook behaviour checks (disposable fixtures only).

No device, no Termux, no network, no real credential. Every run uses a
temporary PREFIX, a temporary HOME and stub ``sv``/``runsvdir``/``curl``
programs. The installer and the boot hook are shipped POSIX scripts executed
as they are.

Covered:
  * a fresh install writes run/finish/identity resolver/boot hook and creates
    a mode-600 env file;
  * a second install of identical files is a no-op ("unchanged");
  * a differing installed script or boot hook is NOT overwritten without
    --update (exit 4), and the installed file is left untouched;
  * --update keeps a timestamped backup (<file>.bak.<UTC>) and then replaces;
  * a key file that duplicates another instance's credential is refused
    (exit 3), compared by normalized digest, never printed;
  * the boot hook waits for runsvdir with bounded retries instead of a fixed
    sleep, retries each service, and reports failures (non-zero exit);
  * nothing secret appears in any output.

Run: python3 scripts/platrixa_termux_installer_boot_test.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "device/termux/install-termux-service.sh"
BOOT = ROOT / "device/termux/boot/platrixa-worker-boot.sh"
PYTHON = sys.executable

KEY_DEFAULT = "plx_installer_default_key_value_do_not_print_1111"
KEY_ALICE = "plx_installer_alice_key_value_do_not_print_2222"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


class Fixture:
    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="platrixa-install-"))
        self.home = self.root / "home"
        self.prefix = self.root / "com.termux" / "files" / "usr"
        self.services = self.prefix / "var" / "service"
        self.bin = self.root / "bin"
        self.private = self.home / ".platrixa"
        self.boot_dir = self.home / ".termux" / "boot"
        self.sv_state = self.root / "sv.state"
        self.log_dir = self.private / "logs"

        self.private.mkdir(parents=True)
        self.bin.mkdir(parents=True)
        self._write_stub("runsvdir", "#!/bin/sh\nexit 0\n")
        self._write_stub("curl", "#!/bin/sh\nexit 0\n")
        self._write_stub(
            "sv",
            "#!/bin/sh\n"
            'state="${FAKE_SV_STATE:?}"\n'
            'n=$(cat "$state" 2>/dev/null || echo 0)\n'
            "n=$((n + 1))\n"
            'echo "$n" >"$state"\n'
            'if [ "$n" -le "${FAKE_SV_FAILS:-0}" ]; then\n'
            '    echo "sv: fail: $2: unable to change to service directory" >&2\n'
            "    exit 1\n"
            "fi\n"
            "exit 0\n",
        )
        (self.bin / "python").symlink_to(PYTHON)

    def _write_stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    def env(self, **overrides: str) -> dict:
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PREFIX": str(self.prefix),
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "PLATRIXA_LOG_DIR": str(self.log_dir),
            "FAKE_SV_STATE": str(self.sv_state),
            "FAKE_SV_FAILS": "0",
        }
        env.update(overrides)
        return env

    def install(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", str(INSTALLER), *args],
            env=self.env(**env),
            capture_output=True,
            text=True,
            timeout=90,
        )

    def write_key(self, name: str, value: str) -> Path:
        path = self.private / f"worker{name}.key"
        path.write_text(value + "\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def out(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "") + (result.stderr or "")


# ---------------------------------------------------------------------------


def test_fresh_install() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        result = box.install("--instance", "alice")
        service = box.services / "platrixa-worker-alice"
        check(
            "first install succeeds for a named instance",
            result.returncode == 0,
            f"rc={result.returncode} out={out(result)[:400]}",
        )
        check(
            "it installs run, finish and the identity resolver",
            all((service / name).exists() for name in ("run", "finish", "platrixa_instance_identity.sh")),
            str(sorted(p.name for p in service.iterdir())) if service.exists() else "no service dir",
        )
        check(
            "it installs the shared boot hook",
            (box.boot_dir / "platrixa-worker-boot.sh").exists(),
            "boot hook missing",
        )
        env_file = box.private / "worker-alice.env"
        check(
            "it creates a mode-600 env file from the example",
            env_file.exists() and (env_file.stat().st_mode & 0o777) == 0o600,
            f"exists={env_file.exists()}",
        )
        check(
            "the key value never appears in installer output",
            KEY_DEFAULT not in out(result),
            "the key value leaked",
        )
    finally:
        box.cleanup()


def test_second_install_is_a_noop() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        box.install("--instance", "alice")
        again = box.install("--instance", "alice")
        check(
            "a second identical install reports unchanged files",
            again.returncode == 0 and "unchanged" in out(again),
            f"rc={again.returncode} out={out(again)[:400]}",
        )
    finally:
        box.cleanup()


def test_no_silent_overwrite() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        box.install("--instance", "alice")
        service = box.services / "platrixa-worker-alice"
        installed_run = service / "run"
        installed_run.write_text("#!/bin/sh\n# operator edit\nexit 0\n", encoding="utf-8")
        installed_run.chmod(0o755)
        boot = box.boot_dir / "platrixa-worker-boot.sh"
        boot.write_text("#!/bin/sh\n# operator edit\nexit 0\n", encoding="utf-8")

        refused = box.install("--instance", "alice")
        check(
            "a differing installed script is refused without --update (exit 4)",
            refused.returncode == 4,
            f"rc={refused.returncode} out={out(refused)[:400]}",
        )
        check(
            "the refused file is NOT changed",
            "operator edit" in installed_run.read_text(encoding="utf-8"),
            "the installed run script was overwritten",
        )
        check(
            "the refusal tells the operator about --update",
            "--update" in out(refused),
            out(refused)[:300],
        )

        update = box.install("--instance", "alice", "--update")
        backups = sorted(service.glob("run.bak.*"))
        check(
            "--update succeeds and makes a timestamped backup of run",
            update.returncode == 0 and len(backups) == 1,
            f"rc={update.returncode} backups={[p.name for p in backups]}",
        )
        check(
            "the backup keeps the operator's content",
            bool(backups) and "operator edit" in backups[0].read_text(encoding="utf-8"),
            "backup content wrong",
        )
        check(
            "the run script is replaced by the shipped one",
            (service / "run").read_text(encoding="utf-8") == (ROOT / "device/termux/service/platrixa-worker/run").read_text(encoding="utf-8"),
            "run script was not replaced",
        )
        check(
            "the boot hook is also backed up before it is replaced",
            bool(list(box.boot_dir.glob("platrixa-worker-boot.sh.bak.*"))),
            "no boot hook backup",
        )
    finally:
        box.cleanup()


def test_duplicate_credential_refused() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        box.write_key("-alice", KEY_ALICE)
        first = box.install("--instance", "alice")
        check("distinct credentials are accepted", first.returncode == 0, out(first)[:400])

        box.write_key("-bob", KEY_ALICE)
        duplicate = box.install("--instance", "bob")
        check(
            "an instance whose credential copies another named instance is refused (exit 3)",
            duplicate.returncode == 3 and "same credential" in out(duplicate),
            f"rc={duplicate.returncode} out={out(duplicate)[:400]}",
        )
        check(
            "the refusal names the other key file and not the value",
            "worker-alice.key" in out(duplicate) and KEY_ALICE not in out(duplicate),
            out(duplicate)[:400],
        )

        # Whitespace normalization must match the run script: a trailing newline
        # and extra spaces are not a different credential.
        (box.private / "worker-bob.key").write_text(f"  {KEY_ALICE}  \n\n", encoding="utf-8")
        (box.private / "worker-bob.key").chmod(0o600)
        padded = box.install("--instance", "bob")
        check(
            "a padded copy of the same credential is still refused",
            padded.returncode == 3,
            f"rc={padded.returncode} out={out(padded)[:400]}",
        )
    finally:
        box.cleanup()


def test_installer_keeps_existing_env() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        env_file = box.private / "worker-alice.env"
        env_file.write_text("PLATRIXA_WORKER_ID=operator-owned\n", encoding="utf-8")
        env_file.chmod(0o600)
        result = box.install("--instance", "alice")
        check(
            "an existing env file is kept, not replaced",
            result.returncode == 0 and "operator-owned" in env_file.read_text(encoding="utf-8"),
            out(result)[:300],
        )
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------


def _run_boot(box: Fixture, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(BOOT)],
        env=box.env(**env),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_boot_waits_with_bounded_retries() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        box.install("--instance", "alice")
        box.install("--instance", "bob")
        # A decoy supervisor process whose command line matches the boot hook's
        # own check, so the bounded supervisor wait completes on the first try.
        decoy = subprocess.Popen(
            ["sh", "-c", f"sleep 30; : runsvdir {box.services}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ok = _run_boot(box, FAKE_SV_FAILS="2")
        finally:
            decoy.terminate()
            decoy.wait(timeout=10)
        log = (box.log_dir / "runsvdir.log").read_text(encoding="utf-8")
        check(
            "the boot hook starts every installed service after transient failures",
            ok.returncode == 0 and "boot complete" in log,
            f"rc={ok.returncode} err={out(ok)[:300]} log={log[-300:]}",
        )
        check(
            "the boot hook records which services it started",
            "started: platrixa-worker-alice" in log and "platrixa-worker-bob" in log,
            log[-400:],
        )
        check("the boot hook reports no error on a good boot", "ERROR" not in log, log[-300:])
        check(
            "sv was retried after the transient failures",
            int(box.sv_state.read_text(encoding="utf-8").strip()) > 2,
            box.sv_state.read_text(encoding="utf-8").strip(),
        )
    finally:
        box.cleanup()


def test_boot_reports_supervisor_failure() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        box.install("--instance", "alice")
        failed = _run_boot(
            box,
            PLATRIXA_BOOT_SUPERVISOR_ATTEMPTS="2",
            PLATRIXA_BOOT_SUPERVISOR_INTERVAL_S="0.01",
        )
        log = (box.log_dir / "runsvdir.log").read_text(encoding="utf-8")
        check(
            "a supervisor that never starts gives a clear failure and a non-zero exit",
            failed.returncode == 1 and "runsvdir did not start" in out(failed),
            f"rc={failed.returncode} out={out(failed)[:300]}",
        )
        check(
            "the supervisor failure is written to the log",
            "ERROR: runsvdir did not start" in log,
            log[-300:],
        )
    finally:
        box.cleanup()


def test_boot_reports_service_failure() -> None:
    box = Fixture()
    try:
        box.write_key("", KEY_DEFAULT)
        box.install("--instance", "alice")
        decoy = subprocess.Popen(
            ["sh", "-c", f"sleep 30; : runsvdir {box.services}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            failed = _run_boot(
                box,
                FAKE_SV_FAILS="99",
                PLATRIXA_BOOT_SERVICE_ATTEMPTS="2",
                PLATRIXA_BOOT_SERVICE_INTERVAL_S="0.01",
            )
        finally:
            decoy.terminate()
            decoy.wait(timeout=10)
        log = (box.log_dir / "runsvdir.log").read_text(encoding="utf-8")
        check(
            "a service that never starts gives a clear failure and a non-zero exit",
            failed.returncode == 1 and "could not start" in out(failed),
            f"rc={failed.returncode} out={out(failed)[:300]}",
        )
        check(
            "the service failure names the service in the log",
            "ERROR: could not start: platrixa-worker-alice" in log,
            log[-300:],
        )
    finally:
        box.cleanup()


def test_boot_with_no_services() -> None:
    box = Fixture()
    try:
        decoy = subprocess.Popen(
            ["sh", "-c", f"sleep 30; : runsvdir {box.services}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            result = _run_boot(box)
        finally:
            decoy.terminate()
            decoy.wait(timeout=10)
        check(
            "a device with no installed service says so instead of failing silently",
            result.returncode == 1 and "no platrixa-worker" in out(result),
            f"rc={result.returncode} out={out(result)[:300]}",
        )
    finally:
        box.cleanup()


def main() -> int:
    print("=" * 78)
    print("Platrixa — Termux installer and boot hook behaviour checks")
    print("=" * 78)
    sections = (
        (
            "A. Installer",
            (
                test_fresh_install,
                test_second_install_is_a_noop,
                test_no_silent_overwrite,
                test_duplicate_credential_refused,
                test_installer_keeps_existing_env,
            ),
        ),
        (
            "B. Boot hook",
            (
                test_boot_waits_with_bounded_retries,
                test_boot_reports_supervisor_failure,
                test_boot_reports_service_failure,
                test_boot_with_no_services,
            ),
        ),
    )
    for title, tests in sections:
        print(f"\n{title}")
        for test in tests:
            try:
                test()
            except BaseException as exc:  # noqa: BLE001
                check(test.__name__, False, f"{type(exc).__name__}: {exc}")

    total = len(CHECKS)
    passed = sum(1 for _n, ok, _d in CHECKS if ok)
    print("\n" + "=" * 78)
    print(f"RESULT: {passed}/{total} installer/boot checks passed")
    if passed != total:
        for name, ok, detail in CHECKS:
            if not ok:
                print(f"  FAIL {name} — {detail}")
        print("=" * 78)
        return 1
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
