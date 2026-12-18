"""Record what each tool call costs in memory.

A copy has 1 GiB. When it runs out, the platform kills it in the middle of a call, and a call that
never finishes is otherwise written nowhere. So every call logs a line when it starts and one when
it ends, and another as soon as memory gets high. After a crash, the calls that started and never
ended are the suspects:

    ContainerAppConsoleLogs_CL | where Log_s startswith "memory:"

Only the tool name and sizes are logged, never an account, project or file name.
"""

from __future__ import annotations

import itertools
import logging
import re
import sys
import threading
import time
from pathlib import Path

from fastmcp.server.middleware import Middleware

HIGH_MB = 700             # say so at once: the process may be gone before the call ends
STEP_MB = 100             # and again for every further step this high
SAMPLE_SECONDS = 0.2
_CGROUP = Path("/sys/fs/cgroup")

log = logging.getLogger("milatexai.memory")
if not log.handlers:      # nothing else configures this logger, and INFO would be dropped
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("memory: %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def in_use_mb(root: Path = _CGROUP) -> int | None:
    """Memory held by every process in the container, compiles included. File cache is left out,
    because the system drops it when something needs the room. None where there is no cgroup."""
    for stat, key in ((root / "memory" / "memory.stat", "total_rss"), (root / "memory.stat", "anon")):
        try:
            for line in stat.read_text().splitlines():
                name, _, value = line.partition(" ")
                if name == key:
                    return int(value) // 1048576
        except (OSError, ValueError):
            continue
    return None


class MemoryLog(Middleware):
    """Log memory around each tool call, sampling while calls run to catch the peak."""

    def __init__(self, read=in_use_mb, interval: float = SAMPLE_SECONDS) -> None:
        self.read = read
        self.interval = interval
        self._running: dict[int, dict] = {}
        self._numbers = itertools.count(1)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._mark = HIGH_MB

    def sample(self) -> None:
        mb = self.read()
        if mb is None:
            return
        with self._lock:
            for call in self._running.values():
                call["peak"] = max(call["peak"], mb)
            if mb >= self._mark:
                self._mark = mb + STEP_MB
                now = time.monotonic()
                running = ", ".join(f"call {n} {c['tool']} ({now - c['began']:.0f} s)"
                                    for n, c in self._running.items()) or "no calls"
                log.info("HIGH %d MB while running %s", mb, running)
            elif mb < HIGH_MB - STEP_MB:
                self._mark = HIGH_MB

    def _watch(self) -> None:
        while True:
            with self._lock:
                if not self._running:
                    self._thread = None
                    return
            self.sample()
            time.sleep(self.interval)

    async def on_call_tool(self, context, call_next):
        before = self.read()
        if before is None:
            return await call_next(context)
        # The name comes from the client, so keep it from writing anything odd into the log.
        tool = re.sub(r"[^A-Za-z0-9_-]", "", getattr(context.message, "name", "") or "")[:40] or "unknown"
        number = next(self._numbers)
        began = time.monotonic()
        log.info("call %d start %s, %d MB in use", number, tool, before)
        with self._lock:
            self._running[number] = {"tool": tool, "began": began, "peak": before}
            if self._thread is None:
                thread = threading.Thread(target=self._watch, name="memory-watch", daemon=True)
                try:
                    thread.start()
                    self._thread = thread
                except RuntimeError:      # no room for a thread: the start and end lines still help
                    pass
        try:
            return await call_next(context)
        finally:
            self.sample()
            with self._lock:
                call = self._running.pop(number)
            log.info("call %d end %s, peak %d MB, %.1f s", number, tool, call["peak"], time.monotonic() - began)
