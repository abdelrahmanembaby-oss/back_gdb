"""Safe progress bridging for GDAL native callbacks.

GDAL progress callbacks may be invoked from native code at high frequency. The
callback itself should stay trivial and avoid SDK event emission, logging, or
other heavy work. This module stores progress in-memory and reports it from a
lightweight Python thread outside the GDAL callback boundary.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import copy_context
from typing import Callable, Iterator, Optional


ProgressReporter = Callable[[str, Optional[float]], None]


class GdalProgressBridge:
    """Bridge a GDAL callback to throttled app progress updates."""

    def __init__(
        self,
        *,
        message: str,
        start_pct: float,
        end_pct: float,
        report_progress: Optional[ProgressReporter],
        min_delta: float = 1.0,
        emit_interval_s: float = 0.25,
    ) -> None:
        self.message = message
        self.start_pct = float(start_pct)
        self.end_pct = float(end_pct)
        self.report_progress = report_progress
        self.min_delta = float(min_delta)
        self.emit_interval_s = float(emit_interval_s)

        self._lock = threading.Lock()
        self._latest_complete = 0.0
        self._latest_message = ""
        self._last_emitted_pct: Optional[float] = None
        self._started = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def callback(self, complete, message, _callback_data):
        """GDAL-compatible callback: store latest progress only."""
        with self._lock:
            self._started = True
            self._latest_complete = min(1.0, max(0.0, float(complete or 0.0)))
            self._latest_message = str(message or "")
        return 1

    def start(self) -> None:
        if not self.report_progress or self.end_pct <= self.start_pct or self._thread is not None:
            return

        ctx = copy_context()
        self._thread = threading.Thread(
            target=lambda: ctx.run(self._run_loop),
            name="gdal-progress-bridge",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        if not self.report_progress or self.end_pct <= self.start_pct:
            return

        self._emit(force=True)
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.wait(self.emit_interval_s):
            self._emit(force=False)

    def _emit(self, *, force: bool) -> None:
        if not self.report_progress:
            return

        with self._lock:
            if not self._started:
                return
            complete = self._latest_complete
            latest_message = self._latest_message

        pct = round(self.start_pct + ((self.end_pct - self.start_pct) * complete), 1)
        last = self._last_emitted_pct
        if not force and last is not None and pct < self.end_pct and (pct - last) < self.min_delta:
            return

        self.report_progress(self.message or latest_message or "Working...", pct)
        self._last_emitted_pct = pct


@contextmanager
def gdal_progress_bridge(
    *,
    message: str,
    start_pct: float,
    end_pct: float,
    report_progress: Optional[ProgressReporter],
    min_delta: float = 1.0,
    emit_interval_s: float = 0.25,
) -> Iterator[Callable]:
    """Yield a GDAL callback while reporting progress safely outside native code."""
    bridge = GdalProgressBridge(
        message=message,
        start_pct=start_pct,
        end_pct=end_pct,
        report_progress=report_progress,
        min_delta=min_delta,
        emit_interval_s=emit_interval_s,
    )
    bridge.start()
    try:
        yield bridge.callback
    finally:
        bridge.close()
