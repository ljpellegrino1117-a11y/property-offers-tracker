#!/usr/bin/env python3
"""Single fast repository verification entrypoint.

Runs static analysis, public-repo hygiene, deploy/doc contracts, and the full
hermetic stdlib test suite (unit, contract, golden, e2e, and property tests).
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_step(name: str, cmd: list[str]) -> bool:
    t0 = time.monotonic()
    print(f"==> {name}")
    proc = subprocess.run(cmd, cwd=REPO_ROOT)
    elapsed = time.monotonic() - t0
    status = "PASS" if proc.returncode == 0 else "FAIL"
    print(f"<== {name}: {status} ({elapsed:.2f}s)\n")
    return proc.returncode == 0


def main() -> int:
    t_start = time.monotonic()
    steps = [
        ("Static analysis, hygiene & contracts", [sys.executable, str(REPO_ROOT / "scripts" / "static_check.py")]),
        ("Test suite (unit, contract, property, golden, e2e)", [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]),
    ]
    all_ok = True
    for name, cmd in steps:
        if not _run_step(name, cmd):
            all_ok = False
    total = time.monotonic() - t_start
    if all_ok:
        print(f"ALL CHECKS PASSED ({total:.2f}s)")
        return 0
    print(f"CHECKS FAILED ({total:.2f}s)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
