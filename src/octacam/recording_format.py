"""A recording on disk: its layout, how recordings are found, and the summary and
timestamps schema.

A recording folder holds its videos; everything else (summary, timestamps,
config snapshot, camera parameter files) goes in its `octacam_recording`
subfolder. Older recordings keep those flat beside the videos and are read
forever: every reader goes through `recording_info_dir`.
"""

from __future__ import annotations

import datetime
import fcntl
import itertools
import json
import os
import time
from pathlib import Path
from typing import IO, TYPE_CHECKING

import numpy as np

from octacam.ffmpeg import encoder_of, nvenc_max_sessions
from octacam.files import atomic_write, atomic_write_text, flock_held, is_partial

if TYPE_CHECKING:
    from octacam.cameras.take import CameraStats
    from octacam.config import RecordingSettings
    from octacam.pulses import PulseClock

RECORDING_SUMMARY_FILENAME = "recording_summary.json"
# The captures ffmpeg could not read to the end, one name per line.
DAMAGED_CAPTURES_FILENAME = "damaged_captures.txt"
# Every camera's per-frame series (opt-in: record.save_timestamps).
TIMESTAMPS_FILENAME = "timestamps.npz"
# The rig config with the live settings, beside each camera's parameter file
# (`<serial>.<ext>`): a config directory a session can relaunch from.
CONFIG_SNAPSHOT_FILENAME = "octacam_config.toml"
# Every backend's parameter-file suffix (`CameraBackend.extension`), here so
# the transfer step needs no SDK import; tests/test_backends.py keeps it in step.
PARAM_FILE_EXTENSIONS = ("pfs", "txt", "fake")
RECORDING_INFO_DIRNAME = "octacam_recording"

SCHEMA_VERSION = 4
# Summary lists of per-pulse indices are capped at this length (the full series
# is in timestamps.npz); the counts next to them are never capped.
SUMMARY_INDEX_LIMIT = 1000

# A recording's own captures, which `octacam process` turns into `.mp4`s.
CAPTURE_SUFFIXES = (".mkv", ".raw")

# Where flock cannot tell (some network mounts), a provisional take is running
# while a file in its folder changed this recently.
_RUNNING_IDLE_S = 60.0


# ------------------------------------------------------------------ layout


def recording_info_dir(folder: str | Path) -> Path:
    """The directory holding *folder*'s metadata: the `octacam_recording`
    subfolder, or *folder* for an older flat recording.

    The summary decides, and the subfolder's wins over a flat one (an older take
    in the same folder). Without a summary, the subfolder if it exists.
    """
    folder = Path(folder)
    nested = folder / RECORDING_INFO_DIRNAME
    if (nested / RECORDING_SUMMARY_FILENAME).is_file():
        return nested
    if (folder / RECORDING_SUMMARY_FILENAME).is_file():
        return folder
    return nested if nested.is_dir() else folder


def recording_summary_path(folder: str | Path) -> Path:
    """Where the recording in *folder* keeps its summary (either layout)."""
    return recording_info_dir(folder) / RECORDING_SUMMARY_FILENAME


def is_recording_dir(folder: str | Path) -> bool:
    """Whether *folder* has a summary (either layout); an `octacam_recording`
    subfolder is never a recording folder itself.
    """
    folder = Path(folder)
    if folder.name == RECORDING_INFO_DIRNAME:
        return False
    return recording_summary_path(folder).is_file()


def holds_take(folder: str | Path) -> bool:
    """True when recording into `folder` would overwrite something: a take's summary or
    any video.
    """
    folder = Path(folder)
    if is_recording_dir(folder):
        return True
    try:
        return any(p.suffix in (".mkv", ".raw", ".mp4") for p in folder.iterdir())
    except OSError:
        return False


def recording_folder(path: str | Path) -> Path:
    """The recording folder *path* names: a summary file or an
    `octacam_recording` subfolder stands for the folder around it, anything
    else for itself (pure path arithmetic).
    """
    path = Path(path)
    if path.name == RECORDING_SUMMARY_FILENAME:
        path = path.parent
    return path.parent if path.name == RECORDING_INFO_DIRNAME else path


def walk_folders(root: Path) -> list[Path]:
    """*root* and every directory beneath it, sorted, never entering an
    `octacam_recording` subfolder (metadata: never a recording, never loose
    videos) or a symlinked directory.
    """
    found = []
    for directory, subdirs, _files in os.walk(root):
        subdirs[:] = [d for d in subdirs if d != RECORDING_INFO_DIRNAME]
        found.append(Path(directory))
    return sorted(found)


def find_recordings(paths, recursive: bool) -> list[Path]:
    """The recording folders *paths* name (see `recording_folder`), and
    with *recursive* every one beneath them; deduplicated in the order found.
    """
    found: dict[Path, Path] = {}
    for raw in paths:
        folder = recording_folder(raw)
        candidates = walk_folders(folder) if recursive else [folder]
        for candidate in candidates:
            if is_recording_dir(candidate):
                found.setdefault(candidate.resolve(), candidate)
    return list(found.values())


def untranscoded(folder: str | Path) -> list[Path]:
    """The captures in *folder* with no `.mp4` beside them."""
    return [
        path
        for path in sorted(Path(folder).glob("*"))
        if path.suffix in CAPTURE_SUFFIXES
        and not is_partial(path)
        and not path.with_suffix(".mp4").exists()
    ]


# ----------------------------------------------------------------- summary


def read_summary(folder: str | Path) -> dict:
    """*folder*'s summary (either layout). Raises OSError when it cannot be read
    and ValueError when it is not a JSON object.
    """
    summary = json.loads(recording_summary_path(folder).read_text())
    if not isinstance(summary, dict):
        # Callers catch ValueError, as the docstring promises.
        raise ValueError("not a JSON object")  # noqa: TRY004
    return summary


def video_frame_count(entry: dict, summary: dict) -> int | None:
    """How many frames the video of *summary*'s camera *entry* holds, or None."""
    frames = entry.get("frames")
    if not isinstance(frames, int):
        return None
    if (summary.get("schema_version") or SCHEMA_VERSION) < 4:
        # These summaries count the frames the writer dropped, which the video lacks.
        frames -= entry.get("dropped") or 0
    return frames


def start_time_ns(summary: dict) -> int | None:
    """When the take started (wall clock), or None when *summary* does not say."""
    start = summary.get("start_time_ns")
    if isinstance(start, int) and start > 0:
        return start
    try:
        started = datetime.datetime.fromisoformat(summary.get("start_time") or "")
    except TypeError, ValueError:
        return None
    return int(started.timestamp() * 1e9)


def is_provisional(summary: dict) -> bool:
    """Whether *summary* is the one written at a take's start, which only the
    teardown replaces. It counts no frame though the videos hold them: the take
    is still running (`being_recorded`), or octacam died during it (a hard kill,
    a crash, a power cut). Before the `provisional` key, such a summary was
    aborted with no `completed` verdict and no frame on any camera.
    """
    marked = summary.get("provisional")
    if marked is not None:
        return bool(marked)
    cameras = summary.get("cameras") or []
    return (
        bool(summary.get("aborted"))
        and summary.get("completed") is None
        and bool(cameras)
        and all(c.get("frames") == 0 for c in cameras if isinstance(c, dict))
    )


def hold_summary(folder: str | Path) -> IO | None:
    """Lock the summary now in *folder* until the returned handle is closed (or
    this process dies): a take holds its provisional one while it runs, which is
    how any other process, under any account, tells it from a dead one
    (`being_recorded`). None where it cannot be locked.
    """
    try:
        handle = open(recording_summary_path(folder))  # noqa: SIM115
    except OSError:
        return None
    for _ in range(20):
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:  # another process's probe, over in an instant
            time.sleep(0.01)
        except OSError:
            break
    handle.close()
    return None


def being_recorded(folder: str | Path) -> bool:
    """Whether a take is being recorded into *folder* right now, by any octacam on
    this machine. Read the summary after this, not before: the take may end in
    between.
    """
    held = None
    try:
        held = flock_held(recording_summary_path(folder))
        # A finished take's summary is locked only by another process's probe.
        if held is False or not is_provisional(read_summary(folder)):
            return False
        if held:
            return True
        newest = max(p.stat().st_mtime for p in Path(folder).iterdir())
    except OSError, ValueError:
        return bool(held)  # a locked file is unreadable on some network mounts
    return time.time() - newest < _RUNNING_IDLE_S


def write_summary(folder: str | Path, summary: dict) -> Path:
    """Write *summary* into *folder*'s `octacam_recording` subfolder (writers
    always use it); return its path.
    """
    path = Path(folder) / RECORDING_INFO_DIRNAME / RECORDING_SUMMARY_FILENAME
    # Atomic: the final summary replaces the provisional one written at the
    # start, and a full disk at the end of a long take must not truncate it to
    # nothing (a raw take's geometry lives there).
    atomic_write_text(path, json.dumps(summary, indent=2) + "\n")
    return path


def write_timestamps(folder: str | Path, arrays: dict[str, np.ndarray]) -> Path:
    """Write `build_timestamps_arrays` output into *folder*'s
    `octacam_recording` subfolder; return its path.
    """
    path = Path(folder) / RECORDING_INFO_DIRNAME / TIMESTAMPS_FILENAME
    with atomic_write(path, "xb") as handle:
        # The keys are array names, never `allow_pickle`; the numpy stubs cannot
        # tell.
        np.savez_compressed(handle, **arrays)  # pyrefly: ignore[bad-argument-type]
    return path


_DROPPED_FRAMES_NOTE = (
    "Every frame is assigned to the trigger pulse that exposed it, from the "
    "camera's hardware timestamps (or, under a software trigger, the trigger's "
    "sequence number). `missed_pulses` lists pulses the camera delivered no frame "
    "for (a missed trigger, or a frame lost in transport \N{EM DASH} `stream` shows "
    "the "
    "SDK's own loss counters) and `writer_dropped` counts frames the writer queue "
    "could not accept. On an octacam-driven train (software/managed) both are "
    "filled with the previous frame, so video frame k is pulse k in every camera "
    "and `dropped`/`dropped_indices` count/list those filled frames; "
    "timestamps.npz marks them per frame (`dropped`, `missed`) with each frame's "
    "`pulse_index`. On an external trigger missed pulses are reported only. "
    "`writer_skipped` counts frames the writer could not accept that were skipped "
    "instead of filled (a sustained encoder or disk shortfall): after one, video "
    "frame k is no longer pulse k, so map frames to pulses with `pulse_index`. "
    "`late_pulse_indices` are frames exposed markedly after their pulse."
)

_TIMESTAMP_NOTE = (
    "Per-camera `timestamp_source` records where each camera's per-frame "
    "timestamps came from. `hardware` = the camera/SDK timestamp (a free-running "
    "counter with a per-camera epoch \N{EM DASH} precise for relative timing, but NOT "
    "wall-clock and NOT aligned across cameras). `host` = host `time.time_ns()` "
    "(UTC wall clock; used when the backend supplies none). The full per-frame "
    f"series is written to {TIMESTAMPS_FILENAME} when save_timestamps is on."
)


def _timestamp_source(frames: int, host_fallback_count: int) -> str | None:
    """`"hardware"`, `"host"` (a backend without timestamps, e.g.
    pycameleon) or `"mixed"` (stray zero timestamps); None without frames.
    """
    if frames <= 0:
        return None
    if host_fallback_count <= 0:
        return "hardware"
    if host_fallback_count >= frames:
        return "host"
    return "mixed"


def _capped(indices: list[int]) -> list[int]:
    return list(indices[:SUMMARY_INDEX_LIMIT])


def _real_duration_s(settings: RecordingSettings, cameras: list[CameraStats]) -> float:
    """A plugin-ended take's length: its longest camera's pulse span times that
    camera's median timestamp interval per pulse (an external clock's rate may
    differ from the target fps). Raw timestamps can jump (a GS3's +128 s, which
    the pulse tracker folds), so their first-to-last difference cannot be
    trusted. Without timestamps, the most frames over the target fps.
    """
    spans = []
    for camera in cameras:
        rows = [
            (stamp, pulse)
            for stamp, pulse in zip(
                camera.timestamp_ns, camera.pulse_index, strict=False
            )
            if stamp
        ]
        per_pulse = [
            (t1 - t0) / (p1 - p0)
            for (t0, p0), (t1, p1) in itertools.pairwise(rows)
            if p1 > p0 and t1 > t0
        ]
        if per_pulse:
            pulses = rows[-1][1] - rows[0][1] + 1
            spans.append(pulses * float(np.median(per_pulse)) / 1e9)
    if spans:
        return round(max(spans), 3)
    frames = max((camera.frames for camera in cameras), default=0)
    return round(frames / settings.fps, 3) if settings.fps > 0 else 0.0


def build_recording_summary(
    settings: RecordingSettings,
    cameras: list[CameraStats],
    start_wall_ns: int,
    aborted: bool,
    pulse_clock: PulseClock | None = None,
    sync: dict | None = None,
    primed_pulses: int = 0,
    completed: bool | None = None,
    first_frame_wall_ns: int = 0,
    ended_by: str | None = None,
    duration_limit_s: float | None = None,
    provisional: bool = False,
) -> dict:
    """The recording_summary.json payload, from each camera's stats (no I/O).

    `provisional` marks the summary written at the start, which the teardown
    replaces: one still on disk means octacam died during the take
    (`is_provisional`).

    `transform_applied` is true only when the transform was baked into the
    video (display form and a non-identity transform).

    A take a plugin bounds itself (`duration_limit_s`, its ceiling) records
    who ended it (`ended_by`) and its real length as `duration_s` (frames /
    target fps): the set duration never applied. `first_frame_time_ns` is when
    the first frames were in, which for an external trigger can be long after
    `start_time_ns` (Start pressed).
    """
    extension = settings.video_format().extension
    start_iso = (
        datetime.datetime.fromtimestamp(
            start_wall_ns / 1e9, tz=datetime.UTC
        ).isoformat()
        if start_wall_ns
        else None
    )
    cams = []
    for camera in cameras:
        applied = settings.record_form == "display" and not camera.transform.is_identity
        size = camera.frame_size
        dropped = camera.dropped_indices
        missed, late = camera.missed_pulses, camera.late_pulses
        cams.append(
            {
                "name": camera.name,
                "serial": camera.serial,
                "file": f"{camera.name}.{extension}",
                "width": size[0] if size else None,
                "height": size[1] if size else None,
                "pixel_format": camera.pixel_format,
                "fps": round(camera.mean_fps, 3),
                "frames": camera.frames,
                "dropped": len(dropped),
                "dropped_indices": _capped(dropped),
                "missed_pulses": len(missed),
                "missed_pulse_indices": _capped(missed),
                "writer_dropped": camera.writer_dropped,
                "writer_skipped": len(camera.writer_skipped),
                "writer_skipped_pulse_indices": _capped(camera.writer_skipped),
                "late_frames": len(late),
                "late_pulse_indices": _capped(late),
                "extra_frames": camera.extra_frames,
                "primed_frames": camera.primed_frames,
                "clock_mismatch": camera.clock_mismatch,
                "timestamp_glitches": camera.timestamp_glitches,
                "unclocked_frames": camera.unclocked_frames,
                "stream": camera.stream,
                "start_offset_pulses": (sync or {})
                .get("start_offsets", {})
                .get(camera.name),
                "start_timestamp_ns": camera.start_timestamp_ns,
                "timestamp_source": _timestamp_source(
                    camera.frames, camera.host_fallback_count
                ),
                "host_fallback_count": camera.host_fallback_count,
                "writer_failed": camera.writer_failed,
                "transform": camera.transform.to_dict(),
                "transform_applied": applied,
            }
        )
    summary = {
        "schema_version": SCHEMA_VERSION,
        "start_time": start_iso,
        "start_time_ns": start_wall_ns or None,
        "aborted": aborted,
        "provisional": provisional,
        # Ran to its end, not stopped: octacam check tells an early stop from
        # cameras that disagree by it.
        "completed": completed,
        "fps_target": settings.fps,
        "duration_s": _real_duration_s(settings, cameras)
        if duration_limit_s is not None
        else settings.duration_s,
        "duration_limit_s": duration_limit_s,
        "ended_by": ended_by,
        "first_frame_time_ns": first_frame_wall_ns or None,
        "trigger_source": settings.trigger_source,
        "save_method": settings.save_method,
        # The args of the encoder used (nvenc's for save_method="nvenc").
        "ffmpeg_params": settings.video_format().ffmpeg_params,
        "record_form": settings.record_form,
        # Resolved now, so a transfer on a later day keeps the recording's date.
        "relative_directory": settings.relative_save_dir(),
        # Who recorded it (the rig config's [users] key), or None.
        "user": settings.user or None,
        "pulse_train": (
            {**pulse_clock.to_dict(), "primed": primed_pulses}
            if pulse_clock is not None
            else None
        ),
        "sync": {
            "ok": (sync or {}).get("ok", True),
            "warnings": list((sync or {}).get("warnings", [])),
            "notes": list((sync or {}).get("notes", [])),
        },
        "dropped_frames_note": _DROPPED_FRAMES_NOTE,
        "timestamp_note": _TIMESTAMP_NOTE,
        "cameras": cams,
    }
    if settings.save_method == "nvenc":
        # Cameras beyond the cap encoded on CPU. Auto (None) resolves to the cap
        # the off-lock warm-up cached for this encoder: never a fresh GPU probe.
        cap = settings.max_nvenc_sessions
        if cap is None:
            encoder = encoder_of(settings.video_format().ffmpeg_params) or "h264_nvenc"
            cap = nvenc_max_sessions(encoder)
        summary["max_nvenc_sessions"] = cap
    return summary


def build_timestamps_arrays(cameras: list[CameraStats]) -> dict[str, np.ndarray]:
    """The `timestamps.npz` arrays, from each camera's stats (no I/O).

    Per camera, one entry per video frame: `"<name>/timestamp_ns"` (int64; a
    fill carries the time its pulse was due), `"<name>/dropped"` (bool: a
    fill), `"<name>/missed"` (bool: of those, a pulse the camera never
    delivered), `"<name>/pulse_index"` (int64) and `"<name>/arrival_ns"`
    (int64: host wall-clock delivery, 0 for a fill). A camera's series are
    truncated to their shortest.
    """
    arrays: dict[str, np.ndarray] = {}
    for camera in cameras:
        series = {
            "timestamp_ns": (camera.timestamp_ns, np.int64),
            "dropped": (camera.dropped, bool),
            "missed": (camera.missed, bool),
            "pulse_index": (camera.pulse_index, np.int64),
            "arrival_ns": (camera.arrival_ns, np.int64),
        }
        n = min(len(values) for values, _dtype in series.values())
        for key, (values, dtype) in series.items():
            arrays[f"{camera.name}/{key}"] = np.asarray(values[:n], dtype=dtype)
    return arrays
