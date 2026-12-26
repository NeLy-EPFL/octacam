"""Work that may hang, kept off the request threads. A stat on a dead network mount
blocks for minutes, and the request it blocks holds one of the browser's few
connections (Stop needs one too), then Shut down and Ctrl-C.
"""

import threading
import time
from collections.abc import Callable, Hashable
from concurrent.futures import Future

from fastapi import HTTPException

# How long a route waits for a folder the operator asked about.
ANSWER_WAIT_S = 5.0


def in_background[T](fn: Callable[[], T]) -> Future[T]:
    """`fn()` on its own daemon thread: a pool's would be waited for at exit."""
    future: Future[T] = Future()

    def run() -> None:
        try:
            future.set_result(fn())
        except Exception as e:
            future.set_exception(e)

    threading.Thread(target=run, name="octacam-background", daemon=True).start()
    return future


def answer_or_504[T](path: str, fn: Callable[[], T]) -> T:
    """`fn()`, which reads `path`, for a route; 504 when it does not return."""
    try:
        return in_background(fn).result(ANSWER_WAIT_S)
    except TimeoutError:
        raise HTTPException(
            504, f"{path or 'The folder'} does not answer: is its disk or share hung?"
        ) from None


class Scan[T]:
    """One background run of a check, and when it began and ended."""

    def __init__(self, fn: Callable[[], T]):
        self.began_at = time.monotonic()
        self.ended_at: float | None = None
        self.future = in_background(fn)
        self.future.add_done_callback(self._ended)

    def _ended(self, _future) -> None:
        self.ended_at = time.monotonic()


class Scans:
    """The newest scan of each key: at most one runs, so a hung mount holds one
    thread however often it is asked about.
    """

    def __init__(self, max_age_s: float):
        self._max_age_s = max_age_s
        self._lock = threading.Lock()
        self._scans: dict[Hashable, Scan] = {}

    def get[T](self, key: Hashable, fn: Callable[[], T], *, fresh=False) -> Scan[T]:
        """`key`'s scan: the running one, else the last while it is recent
        (unless `fresh`), else a new one running `fn`.
        """
        with self._lock:
            scan = self._scans.get(key)
            if scan is not None:
                ended = scan.ended_at
                recent = ended and time.monotonic() - ended < self._max_age_s
                if ended is None or (recent and not fresh):
                    return scan
            scan = self._scans[key] = Scan(fn)
            return scan
