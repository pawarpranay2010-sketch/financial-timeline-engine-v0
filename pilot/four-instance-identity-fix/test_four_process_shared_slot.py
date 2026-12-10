#!/usr/bin/env python3
"""Four independent processes against one shared slot directory (additive).

Proves the device-wide limiter contract for four Termux workers on one phone:
at most one slot, shared slot directory, slot-max=1, FIFO ordering, dead-waiter
pruning, stopped-worker recovery, foreign-release refusal, and independent
slot directories.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from platrixa_slot_limiter import SlotLimiter  # noqa: E402

PYTHON = sys.executable
CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


WORKER_CODE = r'''
import os, sys, time
sys.path.insert(0, {scripts})
from platrixa_slot_limiter import SlotLimiter
name = sys.argv[1]
slots = sys.argv[2]
hold = float(sys.argv[3])
gate = sys.argv[4]
reg_delay = float(sys.argv[5])
while not os.path.exists(gate):
    time.sleep(0.05)
time.sleep(reg_delay)
lim = SlotLimiter(slots, 1)
print("LIMITER", os.path.realpath(lim.slots_dir), lim.max_slots, flush=True)
token = lim.acquire(10.0, tenant=name, fair=True)
print("ACQUIRED", name, token, flush=True)
time.sleep(hold)
lim.release(token)
print("RELEASED", name, flush=True)
'''.format(scripts=repr(str(SCRIPTS)))


def _run_workers(slots: str, gate: str, specs: list[tuple[str, float, float]]) -> tuple[list[subprocess.Popen], float]:
    """specs: (name, hold_seconds, registration_delay_seconds)."""
    procs = []
    for name, hold, delay in specs:
        p = subprocess.Popen(
            [PYTHON, "-c", WORKER_CODE, name, slots, str(hold), gate, str(delay)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        procs.append(p)
    time.sleep(0.3)
    Path(gate).write_text("go", encoding="utf-8")
    return procs, time.monotonic()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="platrixa-4slot-"))
    slots = tmp / "slots"
    slots.mkdir()

    # 1. Four processes, one shared slot directory, max concurrency 1.
    gate = tmp / "gate"
    specs = [
        ("alice", 0.7, 0.0),
        ("bob", 0.7, 0.15),
        ("carol", 0.7, 0.30),
        ("dave", 0.7, 0.45),
    ]
    procs, started = _run_workers(str(slots), str(gate), specs)

    max_in_use = 0
    deadline = time.monotonic() + 10.0
    while any(p.poll() is None for p in procs) and time.monotonic() < deadline:
        try:
            status = SlotLimiter(str(slots), 1).status()
            max_in_use = max(max_in_use, int(status["in_use"]))
        except Exception:
            pass
        time.sleep(0.1)

    outputs = []
    for p in procs:
        out, err = p.communicate(timeout=30)
        outputs.append((out, err))

    acquired_order = []
    for out, err in outputs:
        for line in out.splitlines():
            if line.startswith("ACQUIRED"):
                acquired_order.append(line.split()[1])

    # Registration delay order is the expected FIFO order.
    expected_order = [name for name, _h, _d in sorted(specs, key=lambda x: x[2])]
    check("all four worker processes exited cleanly", all(p.returncode == 0 for p in procs), str([p.returncode for p in procs]))
    check("max concurrency never exceeded 1", max_in_use <= 1, f"max_in_use={max_in_use}")
    check("all four processes acquired the shared slot", len(acquired_order) == 4, str(acquired_order))
    check("FIFO acquisition order matches arrival order", acquired_order == expected_order, f"actual={acquired_order} expected={expected_order}")

    # Replaced (Phase 3): the previous two checks were tautologies
    # (`all(True for _ in specs)` and `True`). These now use what each real
    # worker process reported about the limiter it actually built.
    limiter_info = []
    for out, _err in outputs:
        for line in out.splitlines():
            if line.startswith("LIMITER"):
                parts = line.split()
                limiter_info.append((parts[1], parts[2]))
    check("every worker process reported its limiter", len(limiter_info) == 4, str(limiter_info))
    check("all four workers used the same real slot directory",
          len({path for path, _max in limiter_info}) == 1
          and all(path == os.path.realpath(str(slots)) for path, _max in limiter_info),
          str(limiter_info))
    check("all four workers used slot-max=1",
          len(limiter_info) == 4 and all(maximum == "1" for _path, maximum in limiter_info),
          str(limiter_info))

    # 2. Dead waiter does not permanently block the queue.
    slots2 = tmp / "slots2"
    slots2.mkdir()
    waiting = slots2 / "waiting"
    waiting.mkdir()
    dead_pid = 999999999
    stale_ticket = waiting / f"{time.time_ns():020d}-{dead_pid:08d}"
    stale_ticket.write_text("dead-waiter", encoding="utf-8")
    lim2 = SlotLimiter(str(slots2), 1)
    live = lim2._prune_waiters()
    check("dead waiter ticket is pruned", stale_ticket not in live and not stale_ticket.exists(), str(live))

    # 3. A stopped worker does not leave a permanently occupied slot.
    slots3 = tmp / "slots3"
    slots3.mkdir()
    gate3 = tmp / "gate3"
    gate3.write_text("go", encoding="utf-8")
    p3 = subprocess.Popen(
        [PYTHON, "-c", WORKER_CODE, "holder", str(slots3), "60", str(gate3), "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # Wait for acquisition (the worker first reports its limiter, then ACQUIRED).
    line = ""
    deadline_line = time.monotonic() + 20.0
    while time.monotonic() < deadline_line:
        line = (p3.stdout.readline() or "").strip()
        if line.startswith("ACQUIRED") or not line:
            break
    check("stopped-worker test acquired the slot", line.startswith("ACQUIRED"), line)
    p3.kill()
    p3.wait(timeout=10)
    recovered = SlotLimiter(str(slots3), 1).acquire(3.0, tenant="recovery", fair=True)
    check("slot is reclaimed after a stopped worker", recovered is not None, str(recovered))
    if recovered:
        SlotLimiter(str(slots3), 1).release(recovered)

    # 4. A worker cannot release another worker's slot.
    slots4 = tmp / "slots4"
    slots4.mkdir()
    lim4 = SlotLimiter(str(slots4), 1)
    token4 = lim4.acquire(1.0, tenant="owner", fair=False)
    foreign = f"0:{os.getpid() + 1}"
    check("foreign release is refused", lim4.release(foreign) is False)
    check("slot remains held after foreign release attempt", lim4.status()["in_use"] == 1)
    lim4.release(token4)
    check("owner release succeeds", lim4.status()["in_use"] == 0)

    # 5. Independent slot directories do not interfere.
    slots5a = tmp / "slots5a"
    slots5b = tmp / "slots5b"
    slots5a.mkdir()
    slots5b.mkdir()
    lim5a = SlotLimiter(str(slots5a), 1)
    lim5b = SlotLimiter(str(slots5b), 1)
    t5a = lim5a.acquire(1.0, fair=False)
    t5b = lim5b.acquire(1.0, fair=False)
    check("independent slot directories both acquire", t5a is not None and t5b is not None)
    lim5a.release(t5a)
    lim5b.release(t5b)

    # 6. FIFO with two explicit waiters after a holder.
    slots6 = tmp / "slots6"
    slots6.mkdir()
    gate6 = tmp / "gate6"
    gate6.write_text("go", encoding="utf-8")
    holder = subprocess.Popen(
        [PYTHON, "-c", WORKER_CODE, "holder", str(slots6), "0.8", str(gate6), "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.2)
    w1 = subprocess.Popen(
        [PYTHON, "-c", WORKER_CODE, "waiter-1", str(slots6), "0.2", str(gate6), "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.1)
    w2 = subprocess.Popen(
        [PYTHON, "-c", WORKER_CODE, "waiter-2", str(slots6), "0.2", str(gate6), "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    order = []
    for p in (holder, w1, w2):
        out, err = p.communicate(timeout=30)
        for line in out.splitlines():
            if line.startswith("ACQUIRED"):
                order.append(line.split()[1])
    check("explicit two-waiter FIFO order is preserved", order == ["holder", "waiter-1", "waiter-2"], str(order))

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
