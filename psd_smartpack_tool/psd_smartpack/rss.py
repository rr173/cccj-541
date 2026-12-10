"""Process-tree total RSS measurement on Linux.

Mirrors the measurement used by the task's memory budget: sum resident pages
from ``/proc/<pid>/statm`` for the current process and every descendant
reachable through ``/proc/<pid>/task/<pid>/children``.  Threads share the
process address space and are not counted twice; child processes are included.
"""

from __future__ import annotations

import os


def tree_rss_kb() -> int:
    """Total RSS in KiB for this process and all of its descendants."""
    page_size = os.sysconf("SC_PAGE_SIZE")
    total_pages = 0
    seen: set[int] = set()
    stack = [os.getpid()]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            with open(f"/proc/{pid}/statm", encoding="ascii") as handle:
                total_pages += int(handle.read().split()[1])
            with open(
                f"/proc/{pid}/task/{pid}/children", encoding="ascii"
            ) as handle:
                stack.extend(int(x) for x in handle.read().split())
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return total_pages * page_size // 1024


class RssPeakSampler:
    """Background daemon thread sampling :func:`tree_rss_kb` every *interval*."""

    def __init__(self, interval: float = 0.005) -> None:
        import threading

        self.interval = interval
        self.peak_kb = tree_rss_kb()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        import time

        while not self._stop.is_set():
            current = tree_rss_kb()
            if current > self.peak_kb:
                self.peak_kb = current
            time.sleep(self.interval)

    def start(self) -> "RssPeakSampler":
        self.peak_kb = tree_rss_kb()
        self._thread.start()
        return self

    def stop(self) -> int:
        self._stop.set()
        self._thread.join(timeout=2.0)
        return self.peak_kb
