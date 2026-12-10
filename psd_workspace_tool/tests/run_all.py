"""Run every workspace test suite in sequence.

Usage: python tests/run_all.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

SUITES = [
    "test_workspace.py",
    "test_server.py",
    "test_review.py",
    "test_gc.py",
    "test_crash.py",
]


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    failed = []
    for suite in SUITES:
        print("=" * 68)
        print("running %s" % suite)
        print("=" * 68)
        started = time.time()
        proc = subprocess.run(
            [sys.executable, os.path.join(here, suite)],
            cwd=os.path.dirname(here),
        )
        elapsed = time.time() - started
        if proc.returncode != 0:
            failed.append(suite)
        print("--- %s: %s (%.1fs)"
              % (suite, "FAILED" if proc.returncode else "passed", elapsed))
    print()
    if failed:
        print("FAILED: %s" % ", ".join(failed))
        return 1
    print("all suites passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
