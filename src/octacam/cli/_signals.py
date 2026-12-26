"""What a `kill` and a closed terminal do to a running octacam: end it as Ctrl-C does,
never on the spot. By default both signals would skip the teardown: the take would keep
its start-time summary, and the cameras and the trigger board would be left running.
"""

import logging
import os
import signal
import threading
import time
from collections.abc import Callable

log = logging.getLogger("octacam")


def stop_on_terminate() -> None:
    """Treat SIGTERM (`kill`, a system shutdown) as Ctrl-C. Call it before
    `uvicorn.run`, which raises the signal again, for this handler, once it stopped.
    """
    signal.signal(signal.SIGTERM, signal.default_int_handler)


def survive_hangup() -> None:
    """Ignore a closed terminal or a lost ssh connection: a headless take ends by
    itself.
    """
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


def stop_after_hangup(busy: Callable[[], bool]) -> None:
    """Once the terminal is closed or the ssh connection lost, stop as `kill` does, but
    only when `busy()` is over, so that a running take is recorded to its end.
    """
    hung_up = threading.Event()
    signal.signal(signal.SIGHUP, lambda *_: hung_up.set())

    def stop() -> None:
        hung_up.wait()
        log.warning("The terminal was closed: octacam stops after the current take")
        while busy():
            time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=stop, name="octacam-hangup", daemon=True).start()
