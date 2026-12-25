"""Free space where a recording will go, read without ever blocking the caller."""

import shutil
import threading
import time
from pathlib import Path


def nearest_existing(path: str | Path) -> Path | None:
    """`path`, or its nearest ancestor that exists: where its folders will be made."""
    path = Path(path)
    return next((p for p in [path, *path.parents] if p.exists()), None)


def free_bytes(path: str | Path) -> int:
    """Free bytes on the disk that holds `path` (it may not exist yet)."""
    folder = nearest_existing(path)
    return shutil.disk_usage(folder).free if folder is not None else 0


class FreeSpace:
    """The free space of one folder at a time, read on its own thread: a hung mount
    then leaves an old value instead of a blocked controller.
    """

    MAX_AGE_S = 1.0
    FIRST_WAIT_S = 0.5

    def __init__(self):
        self._lock = threading.Lock()
        self._folder: str | None = None
        self._value: int | None = None
        self._read_at = 0.0
        self._reader: threading.Thread | None = None

    def get(self, folder: str | Path) -> int | None:
        """The last value read for `folder` (None: not known yet), refreshed in the
        background once it is over MAX_AGE_S old.
        """
        folder = str(folder)
        with self._lock:
            if folder != self._folder:
                self._folder, self._value, self._read_at = folder, None, 0.0
            stale = time.monotonic() - self._read_at > self.MAX_AGE_S
            if stale and (self._reader is None or not self._reader.is_alive()):
                self._reader = threading.Thread(
                    target=self._read, args=(folder,), name="free-space", daemon=True
                )
                self._reader.start()
            reader, value = self._reader, self._value
        if value is None and reader is not None:
            reader.join(self.FIRST_WAIT_S)
            with self._lock:
                value = self._value if self._folder == folder else None
        return value

    def _read(self, folder: str) -> None:
        try:
            value = free_bytes(folder)
        except OSError:
            value = 0
        with self._lock:
            if folder == self._folder:
                self._value, self._read_at = value, time.monotonic()
