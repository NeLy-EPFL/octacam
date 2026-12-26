"""Detached `octacam process` jobs: spawn, track, attach, pause, cancel; and
the run side every process run uses (its reporter and the pause gate).

`--detach` re-execs `octacam process` in its own session, so it survives a
dropped `ssh`, with its output in a per-job `log.txt`. The worker keeps a
`status.json` current and holds `job.lock` (an flock) for its lifetime: a
lock that can be taken means a dead worker. `octacam jobs` only reads and
tails those files; there is no daemon.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from octacam import session_cache
from octacam.files import atomic_write_text, flock_held

if TYPE_CHECKING:
    from rich.console import Console

    from octacam.transcode import ProgressCallback, TranscodeProgress
    from octacam.transfer import TransferCallback, TransferProgress

log = logging.getLogger("octacam")

# Job states.
STARTING = "starting"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
_TERMINAL = frozenset({DONE, FAILED, CANCELLED})

JOBS_DIR_NAME = "jobs"
STATUS_FILENAME = "status.json"
LOG_FILENAME = "log.txt"
LOCK_FILENAME = "job.lock"
PAUSE_FILENAME = "pause.flag"
STATUS_SCHEMA = 1
RETENTION_DAYS = 30
# An unlocked, unfinished job has crashed, except a "starting" one this young
# (its re-exec'd child has not taken the lock yet).
_STALE_STARTING_AGE_S = 30.0
# Progress writes are throttled to this; transitions write at once.
_STATUS_WRITE_MIN_INTERVAL_S = 1.0
_FOLLOW_INTERVAL_S = 0.5
# How long `jobs cancel` watches a job end: discarding the encodes takes a moment.
CANCEL_WAIT_S = 10.0


# ---------------------------------------------------------------------------
# Status model + paths
# ---------------------------------------------------------------------------


@dataclass
class JobStatus:
    """A detached job's public state, persisted as `status.json`."""

    job_id: str
    state: str = STARTING  # starting|running|done|failed|cancelled
    phase: str | None = None  # transcode|grid|transfer|None
    paused: bool = False
    paused_reason: str | None = None  # None|manual|capture-active|capture-active+manual
    pid: int | None = None
    session_id: str | None = None
    started: str = ""
    updated: str = ""
    folders: list[str] = field(default_factory=list)  # resolved absolute
    files_total: int = 0
    files_done: int = 0
    current_file: str | None = None
    percent: float = 0.0  # progress within the current phase, 0..100
    item_started: str | None = None  # when the current item started (ISO)
    item_percent: float | None = None  # progress within the current item, if known
    # Every WARNING/ERROR the run logged (the first _MAX_KEPT_WARNINGS kept
    # verbatim): `jobs list` and the GUI say "finished with N warnings".
    warning_count: int = 0
    warnings: list[str] = field(default_factory=list)
    exit_code: int | None = None
    error: str | None = None
    argv: list[str] = field(default_factory=list)
    schema: int = STATUS_SCHEMA

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> JobStatus | None:
        """Build from parsed JSON; None for bad or partial data."""
        if not isinstance(data, dict):
            return None
        job_id = data.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            return None
        known = {f.name for f in dataclasses.fields(cls)}
        try:
            return cls(**{k: v for k, v in data.items() if k in known})
        except TypeError:
            return None


def jobs_dir() -> Path:
    return session_cache.cache_dir() / JOBS_DIR_NAME


def job_dir(job_id: str) -> Path:
    return jobs_dir() / job_id


def _status_path(jd: Path) -> Path:
    return jd / STATUS_FILENAME


def _log_path(jd: Path) -> Path:
    return jd / LOG_FILENAME


def _lock_path(jd: Path) -> Path:
    return jd / LOCK_FILENAME


def _pause_path(jd: Path) -> Path:
    return jd / PAUSE_FILENAME


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Store I/O (atomic writes, tolerant reads, flock liveness)
# ---------------------------------------------------------------------------


def write_status(jd: Path, status: JobStatus) -> None:
    """Atomically write `status.json`. Best-effort."""
    status.updated = _now_iso()
    try:
        atomic_write_text(
            _status_path(jd), json.dumps(status.to_dict(), indent=2) + "\n"
        )
    except OSError as e:
        log.debug("Could not write job status in %s (%s)", jd, e)


def read_status(jd: Path) -> JobStatus | None:
    """Read `status.json`; missing/corrupt/partial returns None (never raises)."""
    try:
        raw = _status_path(jd).read_text()
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError, TypeError:
        return None
    return JobStatus.from_dict(data)


def is_live(jd: Path) -> bool:
    """True while the job's worker process is running (holds `job.lock`); a
    lock the filesystem cannot probe counts as held.
    """
    try:
        return flock_held(_lock_path(jd)) is not False
    except OSError:
        return False  # no lock file: nobody holds it


def is_manually_paused(jd: Path) -> bool:
    return _pause_path(jd).exists()


def _reconcile(jd: Path, status: JobStatus) -> JobStatus:
    """Mark an unfinished status whose worker is gone `failed`, in memory
    only (a `starting` job gets `_STALE_STARTING_AGE_S` of grace).
    """
    if status.state in _TERMINAL or is_live(jd):
        return status
    try:
        age = time.time() - _status_path(jd).stat().st_mtime
    except OSError:
        age = _STALE_STARTING_AGE_S + 1
    if status.state == STARTING and age < _STALE_STARTING_AGE_S:
        return status
    status.state = FAILED
    status.paused = False
    status.paused_reason = None
    if status.error is None:
        status.error = "worker exited without finishing"
    if status.exit_code is None:
        status.exit_code = -1
    return status


def _cleanup_dir(jd: Path) -> None:
    with contextlib.suppress(OSError):
        shutil.rmtree(jd)


def _job_dirs() -> list[Path]:
    """Every job directory on disk; none when the jobs directory is unreadable."""
    try:
        return [jd for jd in jobs_dir().iterdir() if jd.is_dir()]
    except OSError:
        return []


# ---------------------------------------------------------------------------
# Spawner (parent side)
# ---------------------------------------------------------------------------


def _reserve_job_dir() -> Path:
    base = session_cache.new_session_id()
    name = base
    suffix = 1
    while True:
        jd = job_dir(name)
        try:
            jd.mkdir(parents=True, exist_ok=False)
            return jd
        except FileExistsError:
            name = f"{base}-{suffix}"
            suffix += 1
        except OSError as e:
            raise RuntimeError(f"Could not create job directory: {e}") from e


def spawn_detached(
    *,
    argv_tail: list[str],
    folders: list[Path],
    session_id: str | None = None,
    verbose: bool = False,
) -> JobStatus:
    """Re-exec `octacam process <argv_tail>` as a detached background job, with
    `--verbose` when `verbose`.

    `argv_tail` must already carry absolute paths (the child runs from `$HOME`
    with no inherited cwd). Returns the initial `JobStatus`. POSIX-only.
    """
    if os.name != "posix":
        raise RuntimeError(
            "Detached processing (--detach) is only supported on Linux/macOS."
        )
    jd = _reserve_job_dir()
    status = JobStatus(
        job_id=jd.name,
        state=STARTING,
        session_id=session_id,
        started=_now_iso(),
        folders=[str(f) for f in folders],
        argv=list(argv_tail),
    )
    # Before spawning, so a job has a status even if its child never starts.
    write_status(jd, status)
    cmd = [
        sys.executable,
        "-m",
        "octacam",
        "process",
        *(["--verbose"] if verbose else []),
        *argv_tail,
        "--_job-dir",
        str(jd),
    ]
    try:
        # The detached child inherits the log file.
        log_fd = open(_log_path(jd), "ab")  # noqa: SIM115
    except OSError as e:
        _cleanup_dir(jd)
        raise RuntimeError(f"Could not open the job log: {e}") from e
    # The log keeps rich's colors for `jobs attach` (NO_COLOR still wins).
    env = os.environ.copy()  # carries OCTACAM_CACHE_DIR to the child
    env.setdefault("FORCE_COLOR", "1")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # own process group -> killpg reaches ffmpeg too
            close_fds=True,
            cwd=str(Path.home()),
            env=env,
        )
    except OSError as e:
        with contextlib.suppress(OSError):
            log_fd.close()
        _cleanup_dir(jd)
        raise RuntimeError(f"Could not start the detached job: {e}") from e
    with contextlib.suppress(OSError):
        log_fd.close()
    status.pid = proc.pid
    write_status(jd, status)
    return status


# ---------------------------------------------------------------------------
# Run side: the reporter, a detached child's worker, the pause gate
# ---------------------------------------------------------------------------


class NullReporter:
    """Where a run reports its progress. This one drops every report: no
    detached job records the run, and nothing pauses it by hand.

    Items may overlap (parallel transcodes): each is named by its 1-based index,
    and progress callbacks come from any thread.
    """

    def begin_phase(self, phase: str, total: int) -> None:
        pass

    def item_started(
        self, index: int, total: int, path: str | os.PathLike[str]
    ) -> None:
        pass

    def item_done(self, index: int | None = None) -> None:
        """End item *index* (None: the only one running)."""

    def set_paused(self, flag: bool, reason: str | None) -> None:
        pass

    def manually_paused(self) -> bool:
        return False

    def transcode_progress(self, index: int, total: int) -> ProgressCallback | None:
        return None

    def transfer_progress(self, index: int, total: int) -> TransferCallback | None:
        return None

    def add_warning(self, message: str) -> None:
        pass


_MAX_KEPT_WARNINGS = 50


class _WarningCapture(logging.Handler):
    """Records every WARNING+ the run logs into its job's status."""

    def __init__(self, reporter: NullReporter) -> None:
        super().__init__(level=logging.WARNING)
        self._reporter = reporter

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = " ".join(record.getMessage().split())
            self._reporter.add_warning(f"{record.levelname}: {message}")
        except Exception:  # never break the run over its own bookkeeping
            pass


@dataclass
class _Item:
    """An item a job is working on."""

    name: str
    started: str  # ISO
    fraction: float | None = None  # done so far, where known


class JobReporter(NullReporter):
    """A detached job's progress, written (best effort) to its status.json. Of
    several running items it shows the one started last: about the last to end,
    which is what a pausing job waits for.
    """

    def __init__(self, jd: Path, status: JobStatus) -> None:
        self._dir = jd
        self._status = status
        self._last_write = 0.0
        self._items: dict[int, _Item] = {}  # by index
        self._lock = threading.RLock()

    def _flush(self, *, force: bool = False) -> None:
        now = time.time()
        if force or (now - self._last_write) >= _STATUS_WRITE_MIN_INTERVAL_S:
            self._last_write = now
            write_status(self._dir, self._status)

    def _show_items(self) -> None:
        """Bring the status in line with the running items."""
        status = self._status
        item = self._items[max(self._items)] if self._items else None
        status.current_file = item.name if item else None
        status.item_started = item.started if item else None
        fraction = item.fraction if item else None
        status.item_percent = None if fraction is None else round(100.0 * fraction, 1)
        done = status.files_done + sum(i.fraction or 0.0 for i in self._items.values())
        if status.files_total > 0:
            status.percent = round(min(100.0, 100.0 * done / status.files_total), 1)

    def begin_phase(self, phase: str, total: int) -> None:
        with self._lock:
            self._status.phase = phase
            self._status.files_total = total
            self._status.files_done = 0
            self._status.percent = 0.0
            self._items.clear()
            self._show_items()
            log.info("Phase: %s (%d item(s))", phase, total)
            self._flush(force=True)

    def item_started(
        self, index: int, total: int, path: str | os.PathLike[str]
    ) -> None:
        # The last two parts ("Fly1/003", "003/camera_F.mkv"): a bare take
        # number doesn't say which fly.
        name = "/".join(Path(path).parts[-2:])
        with self._lock:
            self._status.files_total = total
            self._items[index] = _Item(name, _now_iso())
            self._show_items()
            log.info("[%s %d/%d] %s", self._status.phase or "?", index, total, name)
            self._flush(force=True)

    def item_done(self, index: int | None = None) -> None:
        with self._lock:
            if index is None:
                self._items.clear()
            else:
                self._items.pop(index, None)
            self._status.files_done += 1
            self._show_items()
            self._flush(force=True)

    def set_paused(self, flag: bool, reason: str | None) -> None:
        with self._lock:
            self._status.paused = flag
            self._status.paused_reason = reason
            self._flush(force=True)

    def manually_paused(self) -> bool:
        return is_manually_paused(self._dir)

    def add_warning(self, message: str) -> None:
        with self._lock:
            self._status.warning_count += 1
            if len(self._status.warnings) < _MAX_KEPT_WARNINGS:
                self._status.warnings.append(message)
            self._flush()

    def _progress(self, index: int, fraction: float, name: str | None = None) -> None:
        with self._lock:
            item = self._items.get(index)
            if item is None:  # ended meanwhile
                return
            item.fraction = min(1.0, fraction)
            item.name = name or item.name
            self._show_items()
            self._flush()

    def transcode_progress(self, index: int, total: int) -> ProgressCallback:
        """A transcode.ProgressCallback refining the within-item percent of any
        ffmpeg encode with a known frame count (a transcode, or a grid).
        """

        def _cb(prog: TranscodeProgress) -> None:
            frames = prog.total_frames
            self._progress(index, prog.frame / frames if frames else 0.0)

        return _cb

    def transfer_progress(self, index: int, total: int) -> TransferCallback:
        """A transfer.TransferCallback tracking the current file + folder percent."""

        def _cb(prog: TransferProgress) -> None:
            file_frac = prog.bytes_done / prog.file_size if prog.file_size else 0.0
            within = (prog.file_index - 1 + file_frac) / max(prog.file_count, 1)
            self._progress(index, within, prog.filename)

        return _cb


class Worker:
    """Handle held by the detached child for the life of the run."""

    def __init__(self, jd: Path, lock_handle, status: JobStatus) -> None:
        self.dir = jd
        self.status = status
        self._lock = lock_handle
        self.reporter = JobReporter(jd, status)

    def finish(
        self, state: str, exit_code: int | None, error: str | None = None
    ) -> None:
        self.status.state = state
        self.status.exit_code = exit_code
        self.status.error = error
        self.status.paused = False
        self.status.paused_reason = None
        self.status.current_file = None
        if state == DONE:
            self.status.percent = 100.0
        write_status(self.dir, self.status)
        with contextlib.suppress(OSError):
            _pause_path(self.dir).unlink(missing_ok=True)
        self._release()

    def _release(self) -> None:
        if self._lock is not None:
            try:
                fcntl.flock(self._lock.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    self._lock.close()
            self._lock = None


class JobLockError(RuntimeError):
    """The worker could not take its job.lock, so the job cannot be managed."""


def worker_start(jd: Path) -> Worker:
    """Attach the current process to `jd` as its worker: lock + mark running."""
    # `cancel` sends SIGINT, which a job started from a background shell script
    # inherits as ignored (and would hand on to its ffmpegs).
    with contextlib.suppress(ValueError):  # not on the main thread
        signal.signal(signal.SIGINT, signal.default_int_handler)
    status = read_status(jd) or JobStatus(job_id=jd.name)
    status.pid = os.getpid()
    status.state = RUNNING
    if not status.started:
        status.started = _now_iso()
    lock_handle = None
    try:
        # The handle outlives this block: it holds the lock.
        lock_handle = open(_lock_path(jd), "a+")  # noqa: SIM115
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
    except OSError as e:
        # Never run unlocked: every liveness check keys off this flock, so the
        # job would read as failed while it runs, refuse pause and cancel, and
        # have its directory removed by `cache clear --all` under it.
        if lock_handle is not None:
            with contextlib.suppress(OSError):
                lock_handle.close()
        status.state = FAILED
        status.error = f"could not take the job lock in {jd}: {e}"
        status.exit_code = 1
        with contextlib.suppress(OSError):
            write_status(jd, status)
        raise JobLockError(status.error) from e
    write_status(jd, status)
    return Worker(jd, lock_handle, status)


@contextlib.contextmanager
def worker(jd: Path | None) -> Iterator[NullReporter]:
    """The run's reporter. A detached job's run (*jd*) holds the job lock and
    ends as done, cancelled (a Ctrl-C, 130) or failed (the exit message, else
    the exception). Raises JobLockError when the lock cannot be taken.
    """
    if jd is None:
        yield NullReporter()
        return
    job = worker_start(jd)
    # Anything sketchy the run logs is counted and surfaced (status.json, `jobs
    # list`, the GUI), not left in log.txt only.
    capture = _WarningCapture(job.reporter)
    octacam_log = logging.getLogger("octacam")
    octacam_log.addHandler(capture)

    def finish(state: str, exit_code: int, error: str | None = None) -> None:
        octacam_log.removeHandler(capture)
        status = job.status
        if status.warning_count:
            log.warning(
                "Finished with %d warning(s)/error(s) \N{EM DASH} review them: %s%s",
                status.warning_count,
                " | ".join(status.warnings[:5]),
                " | ..." if status.warning_count > 5 else "",
            )
        job.finish(state, exit_code, error)

    try:
        yield job.reporter
    except KeyboardInterrupt:
        finish(CANCELLED, 130)
        raise
    except SystemExit as e:
        finish(FAILED, 1, e.code if isinstance(e.code, str) else "process failed")
        raise
    except BaseException as e:
        finish(FAILED, 1, repr(e))
        raise
    finish(DONE, 0)


def pause_reasons(reporter: NullReporter, ignore_capture: bool = False) -> list[str]:
    """Why the run should pause now: a gui/record holds the cameras, or the job
    was paused by hand. Empty when it need not.
    """
    reasons = []
    if not ignore_capture and session_cache.capture_active():
        reasons.append("capture-active")
    if reporter.manually_paused():
        reasons.append("manual")
    return reasons


@contextlib.contextmanager
def encodes_held(
    reporter: NullReporter, ignore_capture: bool = False
) -> Iterator[None]:
    """Within it, the running ffmpegs stop where they are whenever the run should
    pause (`hold_encodes`): their low priority does not keep them off the cores that a
    recording needs, and an hour-long video takes hours. A transfer, or an encode on
    the GPU, goes on to the next `pause_gate`.
    """
    from octacam.transcode import hold_encodes

    ended = threading.Event()

    def watch() -> None:
        held = False
        while not ended.wait(1.0):
            reasons = pause_reasons(reporter, ignore_capture)
            if reasons and hold_encodes(True):
                if not held:
                    log.info("Paused (%s). Resumes automatically.", "+".join(reasons))
                held = True
                reporter.set_paused(True, "+".join(reasons))
            elif held and not reasons:
                hold_encodes(False)
                held = False
                reporter.set_paused(False, None)
                log.info("Resumed processing.")

    watcher = threading.Thread(target=watch, name="pause-watch", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        ended.set()
        watcher.join()


def pause_gate(
    reporter: NullReporter, *, unit: str, ignore_capture: bool = False
) -> None:
    """Block at a work-unit boundary while a gui/record holds the cameras or the
    job is paused by hand, polling every second.

    A cancel or Ctrl-C interrupts the sleep. The capture pause has no timeout,
    so `ignore_capture` is the operator's only way past it.
    """
    announced = False
    while reasons := pause_reasons(reporter, ignore_capture):
        reason = "+".join(reasons)
        if not announced:
            log.info(
                "Paused before next %s \N{EM DASH} %s. Resumes automatically.",
                unit,
                reason,
            )
            announced = True
        reporter.set_paused(True, reason)
        time.sleep(1.0)
    if announced:
        reporter.set_paused(False, None)
        log.info("Resumed processing.")


# ---------------------------------------------------------------------------
# Admin / read API
# ---------------------------------------------------------------------------


def list_jobs() -> list[JobStatus]:
    """All jobs (reconciled + pruned), newest first."""
    prune()
    out: list[JobStatus] = []
    for jd in _job_dirs():
        status = read_status(jd)
        if status is None:
            continue
        out.append(_reconcile(jd, status))
    out.sort(key=lambda s: s.started, reverse=True)
    return out


def live_jobs() -> list[JobStatus]:
    return [s for s in list_jobs() if s.state not in _TERMINAL]


def latest_live_job() -> JobStatus | None:
    jobs = live_jobs()
    return jobs[0] if jobs else None


def latest_job() -> JobStatus | None:
    jobs = list_jobs()
    return jobs[0] if jobs else None


def resolve_job(
    id_or_none: str | None, *, require_live: bool = False
) -> JobStatus | None:
    """Resolve an explicit job id, or the most recent (live) job when None."""
    if id_or_none is None:
        return latest_live_job() if require_live else latest_job()
    jd = job_dir(id_or_none)
    status = read_status(jd)
    if status is None:
        return None
    status = _reconcile(jd, status)
    if require_live and status.state in _TERMINAL:
        return None
    return status


def cancel(status: JobStatus) -> bool:
    """Gracefully stop a live job (SIGINT to its group = a clean Ctrl-C)."""
    jd = job_dir(status.job_id)
    if status.pid is None or not is_live(jd):
        return False
    try:
        os.killpg(os.getpgid(status.pid), signal.SIGINT)
        return True
    except OSError:
        return False


def wait_ended(status: JobStatus, timeout_s: float = CANCEL_WAIT_S) -> bool:
    """Whether the job's worker is gone, waiting up to *timeout_s* for it."""
    jd = job_dir(status.job_id)
    deadline = time.monotonic() + timeout_s
    while is_live(jd):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def pause(status: JobStatus) -> bool:
    """Request a manual pause (the worker parks at its next work-unit boundary)."""
    jd = job_dir(status.job_id)
    try:
        _pause_path(jd).touch()
        return True
    except OSError:
        return False


def resume(status: JobStatus) -> bool:
    """Clear a manual pause (a capture-active auto-pause is unaffected)."""
    jd = job_dir(status.job_id)
    try:
        _pause_path(jd).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def prune() -> None:
    """Remove finished job dirs older than the retention window. Best-effort."""
    cutoff = time.time() - RETENTION_DAYS * 86400
    for jd in _job_dirs():
        if is_live(jd):
            continue
        try:
            mtime = _status_path(jd).stat().st_mtime
        except OSError:
            try:
                mtime = jd.stat().st_mtime
            except OSError:
                continue
        if mtime < cutoff:
            _cleanup_dir(jd)


def _is_finished(jd: Path) -> bool:
    """Whether a job directory is safe to remove: finished, or crashed past the
    grace `_reconcile` gives a `starting` job (whose child takes the
    lock only after a full interpreter startup).
    """
    status = read_status(jd)
    if status is not None:
        return _reconcile(jd, status).state in _TERMINAL
    # No status yet: junk, unless spawn_detached only just reserved the directory.
    if is_live(jd):
        return False
    try:
        age = time.time() - jd.stat().st_mtime
    except OSError:
        return True
    return age >= _STALE_STARTING_AGE_S


def _partition() -> tuple[list[Path], list[Path]]:
    """(live, finished) job directories, judged by `_is_finished`."""
    live: list[Path] = []
    finished: list[Path] = []
    for jd in _job_dirs():
        (finished if _is_finished(jd) else live).append(jd)
    return live, finished


def clear_finished() -> tuple[int, int]:
    """Remove every finished job directory regardless of age; return (removed, kept).

    A live or still-arming job (see `_is_finished`) is kept.
    """
    live, finished = _partition()
    for jd in finished:
        _cleanup_dir(jd)
    return len(finished), len(live)


def job_dir_counts() -> tuple[int, int]:
    """(live, finished) job-directory counts: what `clear_finished` would
    keep and remove.
    """
    live, finished = _partition()
    return len(live), len(finished)


# ---------------------------------------------------------------------------
# Attach viewer (tmux-like: follow log + status; Ctrl-C detaches, never cancels)
# ---------------------------------------------------------------------------


def render_state(status: JobStatus) -> str:
    if status.paused and status.state == RUNNING:
        return f"paused ({status.paused_reason or 'paused'})"
    return status.state


def _age(started: str) -> str:
    try:
        dt = datetime.datetime.fromisoformat(started)
        if dt.tzinfo is None:  # a hand-edited status: read as local time
            dt = dt.astimezone()
        secs = int((datetime.datetime.now().astimezone() - dt).total_seconds())
    except ValueError, TypeError, OverflowError, OSError:
        return "-"
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"
    return f"{secs // 86400}d"


def is_finished(status: JobStatus) -> bool:
    """Whether *status* is terminal (done, failed or cancelled)."""
    return status.state in _TERMINAL


def item_eta_s(status: JobStatus, now: float | None = None) -> float | None:
    """Seconds left on the job's current item, extrapolated from its own
    progress so far; None until it has moved enough to say (2 %), or when the
    step reports no progress.
    """
    pct = status.item_percent
    if not status.item_started or pct is None or pct < 2 or pct >= 100:
        return None
    try:
        started = datetime.datetime.fromisoformat(status.item_started).timestamp()
    except ValueError:
        return None
    elapsed = (time.time() if now is None else now) - started
    if elapsed <= 0:
        return None
    return elapsed * (100.0 - pct) / pct


def notice_dict(status: JobStatus) -> dict:
    """What the GUI's background-processing notice shows about one job."""
    eta = item_eta_s(status)
    return {
        "job_id": status.job_id,
        "state": status.state,
        "phase": status.phase,
        "paused": status.paused,
        "paused_reason": status.paused_reason,
        "current_file": status.current_file,
        "files_done": status.files_done,
        "files_total": status.files_total,
        "item_percent": status.item_percent,
        "eta_s": None if eta is None else round(eta),
        "warning_count": status.warning_count,
        "warnings": status.warnings[:5],
    }


def render_table(jobs: list[JobStatus], console: Console | None = None) -> None:
    from rich.console import Console
    from rich.table import Table

    if console is None:
        console = Console()
    if not jobs:
        console.print("No processing jobs.")
        return
    table = Table(show_edge=False, pad_edge=False)
    table.add_column("Job id")
    table.add_column("State")
    table.add_column("Phase")
    table.add_column("Progress", justify="right")
    table.add_column("Age", justify="right")
    table.add_column("Folders", justify="right")
    table.add_column("Warnings", justify="right")
    for s in jobs:
        table.add_row(
            s.job_id,
            render_state(s),
            s.phase or "-",
            f"{s.percent:.0f}%",
            _age(s.started),
            str(len(s.folders)),
            f"[yellow]{s.warning_count}[/yellow]" if s.warning_count else "0",
        )
    console.print(table)


class _LogFollower:
    """Line-buffered tail of a job's `log.txt` (tolerant of truncation)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = 0
        self._partial = ""

    def _read_new(self) -> str:
        try:
            size = self._path.stat().st_size
        except OSError:
            return ""
        if size < self._offset:  # truncated / rotated
            self._offset = 0
            self._partial = ""
        if size == self._offset:
            return ""
        try:
            with open(self._path, "rb") as f:
                f.seek(self._offset)
                chunk = f.read()
        except OSError:
            return ""
        self._offset += len(chunk)
        return chunk.decode("utf-8", "replace")

    def lines(self) -> list[str]:
        """Complete lines appended since the last call (a partial tail is held)."""
        text = self._partial + self._read_new()
        if not text:
            return []
        parts = text.split("\n")
        self._partial = parts.pop()  # trailing partial line (or "")
        return parts

    def drain(self) -> list[str]:
        """Remaining lines incl. any final partial -- call once the job has ended."""
        out = self.lines()
        if self._partial:
            out.append(self._partial)
            self._partial = ""
        return out


def _print_log_line(console: Console, line: str) -> None:
    """Replay one worker log line from its ANSI codes, never as rich markup
    (`[transcode 1/6]` would parse as a tag).
    """
    from rich.text import Text

    try:
        console.print(Text.from_ansi(line))
    except Exception:  # a rendering hiccup must never kill the viewer
        with contextlib.suppress(Exception):
            console.print(line, markup=False, highlight=False)


def _make_progress(console: Console):
    from rich.progress import (
        BarColumn,
        Progress,
        SpinnerColumn,
        TaskProgressColumn,
        TextColumn,
        TimeElapsedColumn,
    )

    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("{task.fields[counts]}"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    )


def _bar_description(status: JobStatus) -> str:
    state = render_state(status)
    if state != status.state or not status.phase:  # paused, or between phases
        return state
    return (
        f"{status.phase}: {status.current_file}"
        if status.current_file
        else status.phase
    )


def _bar_counts(status: JobStatus) -> str:
    return f"{status.files_done}/{status.files_total}" if status.files_total else ""


def _update_bar(progress, task_id, status: JobStatus) -> None:
    progress.update(
        task_id,
        description=_bar_description(status),
        completed=max(0.0, min(100.0, status.percent)),
        total=100.0,
        counts=_bar_counts(status),
    )


def _print_final(status: JobStatus, console: Console) -> None:
    if status.state == DONE:
        console.print(f"[green]Job {status.job_id} finished.[/]")
    elif status.state == CANCELLED:
        console.print(f"[yellow]Job {status.job_id} was cancelled.[/]")
    else:
        console.print(
            f"[red]Job {status.job_id} failed: {status.error or 'unknown error'}[/]"
        )


def _attach_exit_code(status: JobStatus) -> int:
    """0 for a job that finished cleanly or still runs, else non-zero."""
    if status.state == FAILED:
        code = status.exit_code
        # Only a real exit status passes through: a reconciled crash (-1) or a
        # signal (negative) would surface from sys.exit() as 255.
        if isinstance(code, int) and 1 <= code <= 255:
            return code
        return 1
    if status.state == CANCELLED:
        return 1
    return 0


def attach(status: JobStatus, console: Console | None = None) -> int:
    """Follow a job's log with a progress bar until it ends; return its exit
    code (`_attach_exit_code`). Ctrl-C detaches (0), never cancels.
    """
    from rich.console import Console

    if console is None:
        console = Console(stderr=True)
    jd = job_dir(status.job_id)
    console.print(
        f"[bold]Attached to job {status.job_id}[/] ({render_state(status)}). "
        "Press Ctrl-C to stop watching \N{EM DASH} this does NOT cancel the job."
    )
    follower = _LogFollower(_log_path(jd))
    # Replay whatever the log already holds before starting the live bar.
    for line in follower.lines():
        _print_log_line(console, line)
    fresh = _reconcile(jd, read_status(jd) or status)
    if fresh.state in _TERMINAL:
        for line in follower.drain():
            _print_log_line(console, line)
        _print_final(fresh, console)
        return _attach_exit_code(fresh)

    detached = False
    final = fresh
    with _make_progress(console) as progress:
        task = progress.add_task(
            _bar_description(fresh), total=100.0, counts=_bar_counts(fresh)
        )
        _update_bar(progress, task, fresh)
        try:
            while True:
                for line in follower.lines():
                    _print_log_line(console, line)  # scrolls above the live bar
                current = read_status(jd)
                if current is not None:
                    current = _reconcile(jd, current)
                    final = current
                    _update_bar(progress, task, current)
                    if current.state in _TERMINAL:
                        for line in follower.drain():
                            _print_log_line(console, line)
                        break
                elif not is_live(jd):
                    final = _reconcile(jd, read_status(jd) or status)
                    break
                time.sleep(_FOLLOW_INTERVAL_S)
        except KeyboardInterrupt:
            detached = True
    if detached:
        console.print(
            f"\n[dim]Detached from job {status.job_id} \N{EM DASH} it keeps running. "
            f"Reattach: octacam jobs attach {status.job_id}[/]"
        )
        return 0
    _print_final(final, console)
    return _attach_exit_code(final)
