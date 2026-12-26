"""Precise periodic callback timer."""

import threading
import time

# A wait longer than this is an event's, which stop() and a new rate end. Its last
# part, and any shorter wait, is a plain sleep: that wakes more precisely.
SLEEP_S = 0.02


class PreciseTimer:
    """Calls `callback` at a fixed frequency on a dedicated thread.

    Late ticks are caught up by firing at once, so the average rate (and so the
    total trigger count) stays on target. A new rate and `stop` take effect at once,
    however slow the old rate was.
    """

    def __init__(self, callback):
        self._callback = callback
        self._interval = 0.01  # seconds
        self._running = False
        self._changed = threading.Event()  # a new rate, or stop()
        self._thread: threading.Thread | None = None

    def set_frequency(self, hz: float) -> None:
        if hz <= 0.0:
            return
        self._interval = 1.0 / hz
        self._changed.set()

    def start(self, duration: float | None = None) -> None:
        """Start firing; if `duration` (seconds) is given, stop after it."""
        if self._running:
            return
        self._running = True
        self._changed.clear()
        self._thread = threading.Thread(target=self._run, args=(duration,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._changed.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join()
        self._thread = None

    @property
    def running(self) -> bool:
        return self._running

    def _run(self, duration: float | None) -> None:
        next_time = time.monotonic()
        end_time = None if duration is None else next_time + duration
        while self._running and (end_time is None or next_time < end_time):
            next_time += self._interval
            self._callback()
            next_time = self._wait_until(next_time)
        self._running = False

    def _wait_until(self, due: float) -> float:
        """Wait for the tick due at `due`, or sooner by a new rate; when it was due."""
        while self._running:
            delay = due - time.monotonic()
            if delay <= SLEEP_S:
                time.sleep(max(0.0, delay))
                break
            if self._changed.wait(delay - SLEEP_S):
                self._changed.clear()
                due = min(due, time.monotonic() + self._interval)
        return due
