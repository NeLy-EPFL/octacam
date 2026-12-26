"""Offline transcodes for `octacam process`: one recording video re-encoded
into an atomic partial output, with ffmpeg's progress reported as it runs.
"""

import contextlib
import fcntl
import io
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from octacam.ffmpeg import (
    DEFAULT_PIX_FMT,
    VF_OPTS,
    copies_video,
    find_ffmpeg,
    nvenc_encoder,
    output_args,
    quiet_argv,
    rawvideo_input_args,
    split_opts,
    video_frames,
)
from octacam.files import file_stamp, flock_held, partial_glob, partial_path

log = logging.getLogger("octacam")

# The offline pass re-encodes harder than capture (writer.DEFAULT_FFMPEG_PARAMS).
# On rig recordings `veryslow` takes 2.3 to 2.8 times the CPU time of `slow` for
# files 1 to 2.5% smaller at the same PSNR.
DEFAULT_TRANSCODE_FFMPEG_PARAMS = (
    f"-c:v libx264 -preset slow -crf 20 -pix_fmt {DEFAULT_PIX_FMT}"
)

# Recorded pixel format -> (ffmpeg rawvideo pixel format, bytes per pixel).
# Every backend records Mono8.
_RAW_PIXEL_FORMATS = {"Mono8": ("gray", 1)}

# A capture (.mkv) keeps its times in whole milliseconds, so at a higher rate two
# frames share one and ffmpeg would drop the second.
_MAX_TIMESTAMPED_FPS = 1000

# Encoder options and filters that change how many frames come out.
_FRAME_COUNT_OPTS = re.compile(
    r"-(r|t|to|ss|v?frames|vsync|fps_mode|filter_complex|lavfi)(:.*)?"
)
_FRAME_COUNT_FILTERS = re.compile(
    r"fps|framerate|interpolate|framestep|decimate|select|trim|loop|tpad|setpts|tile"
)


@dataclass(frozen=True)
class TranscodeProgress:
    """One block of ffmpeg's `-progress` stream. `total_frames` is None when
    unknown (an indeterminate bar); `fps`/`speed` are 0.0 until measured.
    """

    frame: int
    fps: float
    out_time_s: float
    speed: float
    total_frames: int | None
    done: bool


ProgressCallback = Callable[[TranscodeProgress], None]


class DamagedCapture(RuntimeError):
    """ffmpeg read a capture to its end, but not all of its frames."""


def transcode_file(
    src: Path,
    output: Path,
    ffmpeg_params: str = DEFAULT_TRANSCODE_FFMPEG_PARAMS,
    *,
    width: int | None = None,
    height: int | None = None,
    fps: float | None = None,
    pixel_format: str = "Mono8",
    frames: int | None = None,
    cut_short: bool = False,
    on_progress: ProgressCallback | None = None,
    raw_output: bool = False,
) -> Path:
    """Re-encode one `.raw`/`.mkv`/`.mp4` to *output* (its extension picks
    the container), never stream-copying: captures use a fast preset, and this
    offline pass is where a slower one pays off.

    A `.raw` has no geometry: *width*/*height*/*fps* (from the recording
    summary) are required, and *frames* (else the file size) sizes the bar. An
    encoded input uses *width*/*height* only to make a gray output 4:2:0.

    *output* appears only when it holds the whole capture and is on the disk:
    exactly *frames* frames (when known, and the encoder args keep the count), no
    error reported by ffmpeg, and a source that did not change meanwhile (a take
    still being recorded). Else it raises. A *cut_short* capture (its writer or
    octacam died) has errors at its end and an unknown count, so those are only
    warned about.
    """
    src, output = Path(src), Path(output)
    total_frames = frames
    if src.suffix == ".raw":
        if width is None or height is None or fps is None:
            raise FileNotFoundError(
                f"no recording_summary.json geometry for {src}; cannot "
                "determine width/height/fps to transcode the raw stream"
            )
        if pixel_format not in _RAW_PIXEL_FORMATS:
            raise ValueError(f"cannot transcode {pixel_format} raw video from {src}")
        input_pix_fmt, bytes_per_pixel = _RAW_PIXEL_FORMATS[pixel_format]
        if total_frames is None and width and height:
            total_frames = src.stat().st_size // (width * height * bytes_per_pixel)
        input_args = rawvideo_input_args(width, height, fps, str(src), input_pix_fmt)
    else:
        input_args = ["-i", str(src)]
        if fps is not None and fps > _MAX_TIMESTAMPED_FPS:
            input_args = ["-r", f"{fps:g}", *input_args]
    frame_size = (width, height) if width and height else None
    # Built before the temp exists: no ffmpeg or bad quoting leaves the folder alone.
    exe = find_ffmpeg(require_encoder=nvenc_encoder(ffmpeg_params))
    cmd = [exe, *input_args, *output_args(ffmpeg_params, frame_size)]
    expected = total_frames if keeps_frame_count(ffmpeg_params) else None
    copied = copies_video(ffmpeg_params)
    before, start = file_stamp(src), time.monotonic()
    with atomic_output(output) as tmp:
        encoded = run_ffmpeg(
            [*cmd, "-y", str(tmp)],
            src,
            on_progress=on_progress,
            total_frames=total_frames,
            expect_frames=None if copied else expected,
            lenient=cut_short,
            raw_output=raw_output,
        )
        if copied:  # ffmpeg counts no frame then
            encoded = video_frames(tmp)
            if encoded is None and expected is not None:
                raise RuntimeError(
                    "its frames could not be counted (`-c:v copy` needs ffprobe)"
                )
            if expected is not None and encoded != expected and not cut_short:
                raise RuntimeError(f"it has {encoded} of {expected} frames")
        if file_stamp(src) != before:
            raise RuntimeError(
                "it changed while it was transcoded (is it still being recorded?)"
            )
    took = time.monotonic() - start
    log.info(
        "Transcoded %s: %s frames in %s (%.0f fps)",
        "/".join(src.parts[-2:]),
        encoded,
        f"{took / 60:.1f} min" if took >= 60 else f"{took:.1f} s",
        (encoded or 0) / max(took, 1e-3),
    )
    return output


def keeps_frame_count(ffmpeg_params: str) -> bool:
    """Whether one frame comes out per frame in: no rate, trim or select."""
    tokens = shlex.split(ffmpeg_params)
    filters = split_opts(tokens, VF_OPTS)[1]
    return not (
        any(_FRAME_COUNT_OPTS.fullmatch(token) for token in tokens)
        or any(_FRAME_COUNT_FILTERS.search(f) for f in filters)
    )


# --- atomic partial outputs ------------------------------------------------------

# Without flock, a temp idle this long is an orphan. Generous: deleting a live
# temp is worse than keeping a dead one, and a live ffmpeg touches it every few
# seconds.
_PARTIAL_IDLE_S = 6 * 3600


def _partial_is_live(path: Path) -> bool:
    """Whether a process still writes *path*: `atomic_output` holds a
    flock on its temp while it owns it, so a lockable temp is an orphan. Where
    flock cannot tell (some network mounts), an idle-mtime test. Anything
    uninspectable is live, so the sweep only ever errs toward keeping.
    """
    try:
        held = flock_held(path, "r+")
    except OSError:
        return True
    return _partial_is_recent(path) if held is None else held


def _partial_is_recent(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime < _PARTIAL_IDLE_S
    except OSError:
        return True


def _sweep_orphan_partials(output: Path, keep: Path) -> None:
    """Delete *output*'s temps whose writer is gone, never a live one or *keep*."""
    try:
        stale_paths = list(
            output.parent.glob(partial_glob(output, extension_last=True))
        )
    except OSError:
        return
    for stale in stale_paths:
        if stale == keep:
            continue
        try:
            if not _partial_is_live(stale):
                stale.unlink(missing_ok=True)
        except OSError:
            pass


@contextlib.contextmanager
def atomic_output(output: Path):
    """Yield a temp to encode into, renamed onto *output* only on success.

    Any exception, Ctrl-C included, deletes the temp, so a partial encode never
    appears at *output* or replaces it. The temp is created and flock-ed before
    ffmpeg runs (every caller passes `-y`), so a concurrent run can tell it
    from an orphan.
    """
    tmp = partial_path(output, extension_last=True)
    try:
        # The handle outlives this block: it holds the lock.
        lock = open(tmp, "w")  # noqa: SIM115
    except OSError:
        # Let the encode fail with the real error (read-only dir, ENOSPC).
        lock = None
    if lock is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        _sweep_orphan_partials(output, keep=tmp)
        try:
            yield tmp
            if lock is not None:
                # What it was made from may be deleted next.
                os.fsync(lock.fileno())
            os.replace(tmp, output)  # inside the try: a failed rename cleans up
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    finally:
        if lock is not None:
            with contextlib.suppress(OSError):
                lock.close()


# --- running ffmpeg ----------------------------------------------------------------


# The ffmpegs running now, so that a cancel or a pause reaches those of other threads.
_running: set[subprocess.Popen] = set()


def kill_encodes() -> None:
    """Kill every ffmpeg `run_ffmpeg` runs: each call then raises."""
    for proc in list(_running):
        with contextlib.suppress(OSError):
            proc.kill()


def hold_encodes(hold: bool) -> int:
    """Stop the running ffmpegs where they are, or let them go on; return how many.
    Not one that encodes on the GPU: it needs little CPU, and stopped it would keep an
    encoder session that a recording may want.
    """
    signum = signal.SIGSTOP if hold else signal.SIGCONT
    held = [proc for proc in list(_running) if "_nvenc" not in str(proc.args)]
    for proc in held:
        with contextlib.suppress(OSError):
            proc.send_signal(signum)
    return len(held)


def run_ffmpeg(
    args: list[str],
    src: Path,
    *,
    on_progress: ProgressCallback | None = None,
    total_frames: int | None = None,
    expect_frames: int | None = None,
    lenient: bool = False,
    raw_output: bool = False,
) -> int:
    """Run the ffmpeg argv *args* (executable first) for *src*, at the lowest CPU
    priority (which counts within one terminal or service only: the kernel shares a
    core equally between those); return the frames it encoded. It ends with octacam,
    even one that is killed.
    Raises RuntimeError on failure. With *raw_output* ffmpeg's own output goes to
    the terminal; otherwise its progress feeds *on_progress* and its messages are
    shown only when something is wrong.

    ffmpeg exits 0 after a read error (it stops there) and after a damaged
    stretch (it repeats frames), so an error message, or another count than
    *expect_frames*, is a failure too; *lenient* only warns of those.

    It owns the reporting flags (-nostdin, -hide_banner, -loglevel, -progress,
    -stats, -nostats) and drops any in *args*: pass only inputs and outputs.
    """
    prefix = []
    for command in (["setpriv", "--pdeathsig", "KILL"], ["nice", "-n", "19"]):
        if shutil.which(command[0]):
            prefix += command
    proc = subprocess.Popen(
        [*prefix, *_reporting_args(args, raw_output)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _running.add(proc)
    assert proc.stdout is not None and proc.stderr is not None  # PIPE => set
    tail: deque[str] = deque(maxlen=40)
    errors: list[str] = []
    # Drained on its own thread, so a chatty ffmpeg never stalls on a full pipe.
    stderr_thread = threading.Thread(
        target=_read_messages,
        args=(proc.stderr, tail, errors, raw_output),
        daemon=True,
    )
    stderr_thread.start()
    try:
        with io.TextIOWrapper(proc.stdout, errors="replace") as progress:
            encoded = _parse_progress(progress, on_progress, total_frames)
    except BaseException:
        # A Ctrl-C or a raising callback takes ffmpeg down too.
        proc.kill()
        raise
    finally:
        returncode = proc.wait()
        _running.discard(proc)
        stderr_thread.join(timeout=2)
    if returncode != 0:
        if raw_output:  # its messages are on the terminal already
            raise RuntimeError(f"ffmpeg failed for {src} (exit code {returncode})")
        raise RuntimeError(f"ffmpeg failed for {src}: " + "\n".join(tail).strip())
    problems = []
    if expect_frames is not None and encoded != expect_frames:
        problems.append(f"it encoded {encoded} of {expect_frames} frames")
    if errors:
        more = f" (+{len(errors) - 3} more)" if len(errors) > 3 else ""
        problems.append("it reported: " + "; ".join(errors[:3]) + more)
    if problems:
        message = f"ffmpeg could not read all of {src}: " + ", and ".join(problems)
        if not lenient:
            raise DamagedCapture(message)
        log.warning("%s", message)
    return encoded


def _reporting_args(args: list[str], raw_output: bool) -> list[str]:
    """*args* with its reporting flags replaced by the output mode's: a quiet
    ffmpeg, or with *raw_output* ffmpeg's own `-stats` at info level. Both write
    `-progress` for octacam, name each message's level (`_read_messages`), and
    run off the tty (raw mode only loses ffmpeg's 'q' key).
    """
    cleaned, _ = split_opts(
        args[1:],
        ("-loglevel", "-progress"),
        flags=("-nostdin", "-hide_banner", "-stats", "-nostats"),
    )
    flags = [
        "-hide_banner",
        "-loglevel",
        "level+info" if raw_output else "level+warning",
        "-stats" if raw_output else "-nostats",
        "-progress",
        "pipe:1",
    ]
    return quiet_argv(args[0], *flags, *cleaned)


def _to_int(value: str, default: int) -> int:
    try:
        return int(value)
    except ValueError:  # ffmpeg prints "N/A" before the first measurement
        return default


def _to_float(value: str, default: float) -> float:
    try:
        return float(value)
    except ValueError:
        return default


def _parse_progress(
    stream, on_progress: ProgressCallback | None, total_frames: int | None
) -> int:
    """Emit one TranscodeProgress per `-progress` block (closed by a
    `progress=` line); a field ffmpeg reports as `N/A` keeps its value. Returns
    the last frame count.
    """
    frame = 0
    fps = 0.0
    out_time_s = 0.0
    speed = 0.0
    for line in stream:
        key, sep, value = line.strip().partition("=")
        if not sep:
            continue
        value = value.strip()
        if key == "frame":
            frame = _to_int(value, frame)
        elif key == "fps":
            fps = _to_float(value, fps)
        elif key == "out_time_us":
            out_time_s = _to_float(value, out_time_s * 1e6) / 1e6
        elif key == "speed":
            speed = _to_float(value.rstrip("x"), speed)
        elif key == "progress" and on_progress is not None:
            on_progress(
                TranscodeProgress(
                    frame, fps, out_time_s, speed, total_frames, value == "end"
                )
            )
    return frame


# How `-loglevel level+...` tags each message.
_ERROR_LEVEL = re.compile(r"\[(?:error|fatal|panic)\] ")
_ANY_LEVEL = re.compile(rb"\[(?:info|warning|error|fatal|panic)\] ")


def _read_messages(
    stream: io.BufferedReader, tail: deque[str], errors: list[str], echo: bool
) -> None:
    """Keep ffmpeg's last messages in *tail* and its errors in *errors*; *echo*
    passes the output on as it comes (its status line ends in a carriage return),
    without the level tags.
    """

    def keep(line: bytes) -> None:
        text = line.decode(errors="replace").rstrip()
        if text:
            tail.append(text)
        if _ERROR_LEVEL.search(text):
            errors.append(text)

    pending = b""
    with stream:
        while data := stream.read1(65536):
            if echo:
                sys.stderr.buffer.write(_ANY_LEVEL.sub(b"", data))
                sys.stderr.buffer.flush()
            *lines, pending = re.split(rb"[\r\n]+", pending + data)
            for line in lines:
                keep(line)
        keep(pending)
