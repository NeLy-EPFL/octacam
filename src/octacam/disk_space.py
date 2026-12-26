"""The disk a recording goes to: its free space, and whether it answers at all, asked
without ever blocking the caller for long.
"""

import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path


def nearest_existing(path: str | Path) -> Path | None:
    """`path`, or its nearest ancestor that exists: where its folders will be made."""
    path = Path(path)
    return next((p for p in [path, *path.parents] if p.exists()), None)


def free_bytes(path: str | Path) -> int:
    """Free bytes on the disk that holds `path` (it may not exist yet)."""
    folder = nearest_existing(path)
    return shutil.disk_usage(folder).free if folder is not None else 0


def answers(path: str | Path, within_s: float = 3.0) -> bool:
    """Whether the disk that holds `path` answers: every call into a network folder
    whose server is gone can block for good.
    """

    def look() -> None:
        try:
            nearest_existing(path)
        except OSError:
            pass

    probe = threading.Thread(target=look, name="folder-probe", daemon=True)
    probe.start()
    probe.join(within_s)
    return not probe.is_alive()


@dataclass
class _Reading:
    value: int | None = None
    read_at: float | None = None
    reader: threading.Thread | None = None


class FreeSpace:
    """Free space by folder, each read on a thread of its own: a hung mount then leaves
    an old value, or none, instead of a blocked controller.
    """

    MAX_AGE_S = 1.0
    FIRST_WAIT_S = 0.5
    MAX_FOLDERS = 8

    def __init__(self):
        self._lock = threading.Lock()
        self._readings: dict[str, _Reading] = {}

    def get(self, folder: str | Path) -> int | None:
        """The last value read for `folder` (None: not known), refreshed in the
        background once it is over MAX_AGE_S old. Only the first call for a folder
        waits, and briefly.
        """
        folder = str(folder)
        with self._lock:
            new = folder not in self._readings
            reading = self._readings.setdefault(folder, _Reading())
            while len(self._readings) > self.MAX_FOLDERS:
                del self._readings[next(iter(self._readings))]
            stale = (
                reading.read_at is None
                or time.monotonic() - reading.read_at > self.MAX_AGE_S
            )
            if stale and (reading.reader is None or not reading.reader.is_alive()):
                reading.reader = threading.Thread(
                    target=self._read,
                    args=(folder, reading),
                    name="free-space",
                    daemon=True,
                )
                reading.reader.start()
            reader = reading.reader
        if new and reader is not None:
            reader.join(self.FIRST_WAIT_S)
        return reading.value

    def _read(self, folder: str, reading: _Reading) -> None:
        try:
            value = free_bytes(folder)
        except OSError:
            value = None
        reading.value, reading.read_at = value, time.monotonic()
