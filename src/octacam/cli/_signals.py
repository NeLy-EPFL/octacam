"""What Ctrl-C, `kill` and a closed terminal do to a running octacam: end it through its
teardown, once. On the spot, the take would keep its start-time summary, and the
cameras and the trigger board would be left running.
"""

import itertools
import logging
import os
import signal
import threading
import time
from collections.abc import Callable

log = logging.getLogger("octacam")

# This many signals during a teardown quit at once: the way out of one that hangs.
GIVE_UP_AFTER = 5


def stop_on_signals() -> None:
    """The first Ctrl-C or `kill` raises KeyboardInterrupt, so that the `finally` blocks
    run; see `hold_signals` for the next ones. Call it before `uvicorn.run`, which
    raises the signal again, for this handler, once it stopped.
    """
    for number in (signal.SIGINT, signal.SIGTERM):
        if signal.getsignal(number) is not signal.SIG_IGN:
            signal.signal(number, _stop)


def _stop(_number, _frame) -> None:
    hold_signals()
    raise KeyboardInterrupt


def hold_signals() -> None:
    """From here on a signal only says that octacam is stopping: a second interrupt
    would skip the rest of the teardown, and leave the trigger board armed. Call it
    first in the teardown, which also begins without a signal.
    """
    received = itertools.count(1)

    def already_stopping(number, _frame) -> None:
        left = GIVE_UP_AFTER - next(received)
        if left <= 0:
            os._exit(128 + number)
        log.warning(
            "Already stopping: finishing the take and releasing the cameras and the "
            "trigger board (%d more to quit at once and leave them as they are)",
            left,
        )

    for number in (signal.SIGINT, signal.SIGTERM):
        if signal.getsignal(number) is not signal.SIG_IGN:
            signal.signal(number, already_stopping)


def stop_after_hangup(busy: Callable[[], bool]) -> None:
    """Once the terminal is closed or the ssh connection lost, stop as `kill` does, but
    only when `busy()` is over, so that a running take is recorded to its end. Under
    `nohup` octacam goes on.
    """
    if signal.getsignal(signal.SIGHUP) is signal.SIG_IGN:
        return
    hung_up = threading.Event()
    signal.signal(signal.SIGHUP, lambda *_: hung_up.set())

    def stop() -> None:
        hung_up.wait()
        log.warning("The terminal was closed: octacam stops after the current take")
        while busy():
            time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=stop, name="octacam-hangup", daemon=True).start()
