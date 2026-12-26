"""Discover, settle-check, and pair ThorSync/ThorImage folders with octacam takes.

ThorSync/ThorImage write flat, auto-incrementing folders (`SyncData102`,
`Fly1_004`, ...) directly under an experiment folder on the Windows share,
completely decoupled from octacam's own `<date>_/<Fly>/<take>` naming. A take is
paired with its 2P counterpart by start time, and by the ThorSync DAQ signals
when a `SyncData` folder exists: the capture that started with the take and
whose camera pulse count equals the take's frame count (see `signals`). The
count alone does not name a take: a day's takes are mostly equally long.

Two folder kinds are recognized, distinguished structurally rather than by a
fixed naming scheme (ThorImage's own folder name is operator-chosen and
varies: `Fly1`, `Fly1_001`, `Test1_005`, ...):

* **ThorSync** -- a folder named `SyncData<N>` holding `Episode001.h5` (the
  analog/digital trace) + `ThorRealTimeDataSettings.xml` (a settings
  snapshot written once at start). Its own directory mtime is a decent start
  proxy: only those two files are ever created in it, so nothing bumps the
  directory's mtime again after the initial write.
* **ThorImage** -- any folder containing an `Experiment.xml`. Its directory
  mtime is *not* a usable start proxy (thousands of per-frame `.tif` files
  keep bumping it throughout the whole capture); `Experiment.xml`'s own
  `<Date uTime="...">` attribute (a Unix timestamp) is used instead, with
  the directory mtime as a last-resort fallback if that's unparseable.

Neither folder type has a definitive "acquisition complete" marker beyond
mtime quiescence (`is_settled`).

This module never touches ThorSync/ThorImage source files' *content*, is
config-agnostic (callers resolve any `%`-templated source path before
calling in), and does not perform any file transfer itself -- see
`transfer.transfer_tree` for that.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import itertools
import logging
import os
import re
import stat
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from octacam.plugins.twophoton.layout import DELETING_SUFFIX, list_files
from octacam.plugins.twophoton.signals import (
    EPISODE_GLOB,
    SETTINGS_XML_FILENAME,
    CaptureSegment,
    camera_edge_diff,
    frameout_edge_diff,
    read_capture_segments,
)

log = logging.getLogger("octacam")

EXPERIMENT_XML_FILENAME = "Experiment.xml"
SYNC_FOLDER_PREFIX = "SyncData"

# Edge-count tolerance for a signal-verified match (camera/frameout edges vs.
# the take's own recorded frame count / ThorImage's own timepoints) -- shared
# by match_takes_to_twophoton_batch and correlate_sync_folder_to_image.
_VERIFY_TOLERANCE = 1
# How late the board's cancel can land after octacam stopped the cameras.
LATE_STOP_S = 0.5
# ThorImage's start (`Experiment.xml` uTime, whole seconds) and its capture's
# CaptureOn rise, both on the 2P PC's clock: 0.5-3 s apart on all 79 real pairs
# (2026-10-14 to 10-22, streaming and Z-stacks). A capture whose start is
# further from the segment's is another one, whatever its frame count (real
# 2026-10-22 Fly1/003: two ~650-frame captures 171 s apart, the wrong one
# matching SyncData206's FrameOut count 2 edges better).
_CAPTURE_START_TOLERANCE_S = 5.0
# How far a take's first frame and the start of its 2P capture may lie apart, on
# the clocks of two computers (or `match_window_s`, when that is wider): 1 to 5 s
# on every real pair, and half a minute for clocks nobody has set in a while. A
# capture further off is another take's, whatever its frame count.
START_GAP_S = 30.0
# No acquisition outlasts this (the plugin's ceiling defaults to 1 h): an
# older start rules a folder out without reading its files' mtimes.
_LONGEST_ACQUISITION_S = 4 * 3600.0


@dataclass(frozen=True)
class TwoPhotonFolder:
    """One discovered ThorSync/ThorImage take folder."""

    path: Path
    kind: str  # "sync" | "image"
    start_time: float  # unix seconds, best-effort
    # The latest mtime of any file in it, recursively (see last_write): None
    # until asked, as it stats every frame file (thousands, over a share).
    last_mtime: float | None = field(default=None, compare=False, hash=False)


def last_write(folder: TwoPhotonFolder) -> float:
    """*folder*'s latest file mtime, computed once when first asked."""
    if folder.last_mtime is None:
        object.__setattr__(folder, "last_mtime", _folder_last_mtime(folder.path))
    assert folder.last_mtime is not None
    return folder.last_mtime


@dataclass(frozen=True)
class TwoPhotonMatch:
    """One folder matched to a take, with enough context to audit the pairing."""

    folder: TwoPhotonFolder
    # How far the take's first frame and the 2P start lie apart (a ThorSync
    # episode matched by its signals: the start of the matched capture in it).
    gap_s: float
    ambiguous: bool  # more than one same-kind candidate also overlapped
    # "verified": confirmed by reading the actual DAQ signal (edge count
    # matches the take's own recorded frame count / ThorImage's own
    # timepoints) -- see `signals`. "timestamp": the coarse
    # time-window heuristic only (match_take_to_twophoton), because
    # verification wasn't attempted, wasn't possible (no h5py, no SyncData
    # folder for this session), or found no matching edge count.
    confidence: str = "timestamp"
    # Informational only (see _end_gap_seconds) -- never gates a match. Signed;
    # positive means the 2P folder's last write landed after the take ended
    # (ThorImage writes its TIFFs ~25-30 s after the capture).
    end_gap_s: float = 0.0
    # How far the 2P PC's clock was taken to be ahead for this pair (s); the gaps
    # are what is left.
    clock_offset_s: float = 0.0


@dataclass(frozen=True)
class TakeInfo:
    """One behavior take, as much as the matcher needs to know about it."""

    folder: Path  # the local recording folder (used only as a dict key)
    # unix seconds: the take's first frame (`takes.match_start_s`), not the
    # moment Start was pressed -- octacam is armed before ThorImage starts.
    start_time: float
    duration_s: float
    camera_frame_counts: list[int]  # per-camera recorded frame counts
    # Stopped from octacam (not by ThorImage nor its duration): the board's
    # cancel lands a little after the cameras stopped.
    stopped_early: bool = False
    # The board's stop_idle_ms for a take synced with ThorImage (s); None: the
    # plugin's default (a take from before twophoton.json recorded it).
    stop_idle_s: float | None = None
    # It is being recorded right now: any 2P data since its start may be its.
    running: bool = False

    def shifted(self, ahead_s: float) -> TakeInfo:
        """The take as the 2P PC would date it, whose clock is *ahead_s* ahead."""
        if not ahead_s:
            return self
        return dataclasses.replace(self, start_time=self.start_time + ahead_s)


DELTA = "\N{GREEK CAPITAL LETTER DELTA}"


def _thorimage_start_time(experiment_xml: Path) -> float | None:
    """Parse `<Date uTime="...">` from a ThorImage `Experiment.xml`, or
    None if the file is missing, unparseable, or lacks that attribute.
    """
    try:
        root = ET.parse(experiment_xml).getroot()
    except ET.ParseError, OSError:
        return None
    date_el = root.find("Date")
    if date_el is None:
        return None
    u_time = date_el.get("uTime")
    if u_time is None:
        return None
    try:
        return float(u_time)
    except ValueError:
        return None


def thorimage_planned_duration_s(experiment_xml: Path) -> float | None:
    """How long a streaming ThorImage acquisition is set to run, if not stopped
    early: declared timepoints x scans per timepoint (FastZ planes + flyback,
    frame averaging) / `LSM frameRate` (real: 3000 x 1 / 7.7 Hz = 390 s for
    394 s takes). None for a single-timepoint capture (Z-stack) or when a
    field is missing.
    """
    timepoints = thorimage_timepoints(experiment_xml)
    if not timepoints or timepoints <= 1:
        return None
    try:
        lsm = ET.parse(experiment_xml).getroot().find("LSM")
        frame_rate = float(lsm.get("frameRate", "0")) if lsm is not None else 0.0
    except ET.ParseError, OSError, ValueError:
        return None
    if frame_rate <= 0:
        return None
    scans = (thorimage_declared_frameout_edges(experiment_xml) or timepoints) * (
        thorimage_frame_average(experiment_xml)
    )
    return scans / frame_rate


def thorimage_declared_frameout_edges(experiment_xml: Path) -> int | None:
    """FrameOut edges the *declared* acquisition would record, before any
    early stop or frame averaging: timepoints, or for FastZ timepoints x
    (planes + flyback).
    """
    timepoints = thorimage_timepoints(experiment_xml)
    if timepoints is None:
        return None
    geometry = _fastz_geometry(experiment_xml)
    return timepoints * (geometry[0] + geometry[1]) if geometry else timepoints


def _experiment_xmls(source_root: Path) -> list[Path]:
    """The `Experiment.xml` of every ThorImage folder under *source_root*."""
    return [
        x
        for x in source_root.glob(f"*/*/{EXPERIMENT_XML_FILENAME}")
        if x.is_file() and not x.parent.name.endswith(DELETING_SUFFIX)
    ]


def latest_thorimage_plan(source_root: Path) -> tuple[Path, float] | None:
    """`(newest streaming ThorImage folder, its planned duration)` under
    *source_root*'s experiment folders -- what ThorImage is set to record next,
    as far as the share tells. None when there is none.
    """
    try:
        ranked = sorted(
            _experiment_xmls(source_root), key=lambda x: x.stat().st_mtime, reverse=True
        )
    except OSError:
        return None
    for xml in ranked[:20]:
        planned = thorimage_planned_duration_s(xml)
        if planned:
            return xml.parent, planned
    return None


# ThorImage starts ThorSync (its "ThorSync" checkbox) a few seconds before its
# capture; an episode starting later than this after the capture is another one.
_SYNC_LATE_START_S = 30.0


@dataclass(frozen=True)
class ThorSyncCoverage:
    """Whether ThorSync recorded ThorImage's newest capture."""

    capture: Path
    start_time: float  # the capture's start, unix seconds
    sync: Path | None  # the SyncData folder that recorded it; None: nothing did


def thorsync_coverage(source_root: Path) -> ThorSyncCoverage | None:
    """Whether a ThorSync episode under *source_root* recorded ThorImage's newest
    capture: one that started by the capture's start (plus a margin) and was
    still writing when it began. Unticking ThorImage's ThorSync box records the
    2P images alone (real 2026-10-20: a whole day, no AirFlow, no timing
    check). None when there is no capture or the share can't be listed.
    """
    try:
        newest = max(
            _experiment_xmls(source_root),
            key=lambda x: x.stat().st_mtime,
            default=None,
        )
        if newest is None:
            return None
        start = _thorimage_start_time(newest) or newest.parent.stat().st_mtime
        syncs = [
            f
            for d in source_root.glob(f"*/{SYNC_FOLDER_PREFIX}*")
            if (f := classify_twophoton_folder(d)) is not None and f.kind == "sync"
        ]
        for sync in sorted(syncs, key=lambda f: f.start_time, reverse=True):
            if sync.start_time > start + _SYNC_LATE_START_S:
                continue
            if sync.start_time < start - _LONGEST_ACQUISITION_S:
                break
            if (
                sync.start_time >= start - _SYNC_LATE_START_S
                or last_write(sync) >= start
            ):
                return ThorSyncCoverage(newest.parent, start, sync.path)
    except OSError:
        return None
    return ThorSyncCoverage(newest.parent, start, None)


def thorimage_timepoints(experiment_xml: Path) -> int | None:
    """Parse `<Timelapse timepoints="...">` from a ThorImage `Experiment.xml`
    -- the acquisition's own recorded frame count, for cross-checking against a
    verified segment's `FrameOut` edge count. None if missing/unparseable.
    """
    try:
        root = ET.parse(experiment_xml).getroot()
    except ET.ParseError, OSError:
        return None
    timelapse_el = root.find("Timelapse")
    if timelapse_el is None:
        return None
    timepoints = timelapse_el.get("timepoints")
    if timepoints is None:
        return None
    try:
        return int(timepoints)
    except ValueError:
        return None


def thorimage_expected_frameout_edges(experiment_xml: Path) -> int | None:
    """How many `FrameOut` edges ThorSync should record for this ThorImage
    acquisition -- what a verified segment's edge count is compared against.

    `FrameOut` pulses once per *scan*: per timepoint that is 1 for a plain
    stream, every Z plane plus the piezo's flyback frame(s) for FastZ
    (confirmed 2026-10-07, `AllPPL1xCI80`: 500 timepoints x (5 + 1) = 3000
    edges), times `averageNum` with frame averaging (2026-10-14 Fly4/003:
    476 frames x 4 ~ 1906 edges). Counted over the timepoints actually
    recorded -- fewer than declared when the capture was stopped early (since
    octacam stops with ThorImage, a real take). Z-stacks (one timepoint) are
    matched by `thorimage_zstack_signature` instead. None if
    missing/unparseable.
    """
    timepoints = thorimage_timepoints(experiment_xml)
    if timepoints is None:
        return None
    if timepoints <= 1:
        return timepoints  # Z-stacks: see thorimage_zstack_signature
    geometry = _fastz_geometry(experiment_xml)
    planes, scans_per_timepoint = (
        (geometry[0], geometry[0] + geometry[1]) if geometry else (1, 1)
    )
    recorded = _timepoints_recorded(experiment_xml.parent, timepoints, planes)
    return recorded * scans_per_timepoint * thorimage_frame_average(experiment_xml)


def _fastz_geometry(experiment_xml: Path) -> tuple[int, int] | None:
    """`(planes, flyback frames)` for a FastZ (`Streaming zFastEnable`)
    capture, else None.
    """
    try:
        root = ET.parse(experiment_xml).getroot()
    except ET.ParseError, OSError:
        return None
    streaming_el, zstage_el = root.find("Streaming"), root.find("ZStage")
    if (
        streaming_el is None
        or zstage_el is None
        or streaming_el.get("enable") != "1"
        or streaming_el.get("zFastEnable") != "1"
    ):
        return None
    try:
        return int(zstage_el.get("steps", "1")), int(
            streaming_el.get("flybackFrames", "0")
        )
    except ValueError:
        return None


def thorimage_frame_average(experiment_xml: Path) -> int:
    """Scans averaged into each saved frame: `LSM averageNum` when
    `averageMode="1"`, else 1. `FrameOut` pulses once per *scan*, so an
    averaged capture records N edges per saved frame -- real 2026-10-14
    Fly4/003 (rolling average left on, N=4): 1906 edges for 476 frames. A
    Z-stack shows the same N edges per slice (thorimage_zstack_signature).
    """
    try:
        lsm = ET.parse(experiment_xml).getroot().find("LSM")
    except ET.ParseError, OSError:
        return 1
    if lsm is None or lsm.get("averageMode") != "1":
        return 1
    try:
        return max(1, int(lsm.get("averageNum", "1")))
    except ValueError:
        return 1


def thorimage_frameout_tolerance(experiment_xml: Path) -> int:
    """Allowed `|FrameOut edges - expected|` for this capture: an averaged
    capture stopped early can end mid-group, leaving up to N-1 scans that
    never became a saved frame, plus the ones being scanned at the stop --
    for FastZ, whole volumes' scans.
    """
    geometry = _fastz_geometry(experiment_xml)
    scans_per_timepoint = geometry[0] + geometry[1] if geometry else 1
    scans = scans_per_timepoint * thorimage_frame_average(experiment_xml)
    # Stopped early, ThorImage may scan up to two frames it never saves (real
    # 2026-10-16: 93 and 112 saved frames, 95 and 114 FrameOut edges;
    # 2026-10-14: 418 and 419).
    declared = thorimage_timepoints(experiment_xml)
    if declared is not None and declared > 1:
        planes = geometry[0] if geometry else 1
        if _timepoints_recorded(experiment_xml.parent, declared, planes) < declared:
            scans *= 2
    return max(_VERIFY_TOLERANCE, scans)


def _channel_frames(folder: Path) -> int | None:
    """Frames the first channel recorded: its per-frame files plus the pages
    of its assembled stacks (`<chan>.tif`, FastZ's `<chan>_Z01.tif`...), so a
    copy on the destination counts the same as the share's folder. None when
    there is nothing to count (no channel, no files, an unreadable folder).
    """
    from octacam.plugins.twophoton.tiff import (
        _matching_frame_files,
        _thorimage_channel_names,
    )

    channels = _thorimage_channel_names(folder / EXPERIMENT_XML_FILENAME)
    if not channels:
        return None
    chan = channels[0]
    try:
        n = len(_matching_frame_files(folder, chan))
        stacks = [folder / f"{chan}.tif", *sorted(folder.glob(f"{chan}_Z*.tif"))]
    except OSError:
        return None
    for stack in stacks:
        if stack.is_file():
            pages = _stack_pages(stack)
            if pages is None:
                return None  # cannot tell: the caller keeps the declared count
            n += pages
    return n or None


def _stack_pages(stack: Path) -> int | None:
    """An assembled stack's frame count, from its OME header (no page walk)."""
    try:
        import tifffile

        with tifffile.TiffFile(stack) as tif:
            shape = tif.series[0].shape
    except Exception:  # no tifffile, or not a readable stack
        return None
    return int(shape[0]) if len(shape) == 3 else 1


def _timepoints_recorded(folder: Path, declared: int, planes: int = 1) -> int:
    """Timepoints a streaming capture actually wrote -- fewer than the
    *declared* ones when it was stopped early (a real, usable take since
    octacam stops with ThorImage, 2026-10-14). Counted from the first
    channel's frames (one per plane per timepoint, whole volumes only), on
    the share or assembled on the destination; *declared* when they cannot
    be counted.
    """
    if declared <= 1:
        return declared
    frames = _channel_frames(folder)
    n = (frames or 0) // max(planes, 1)
    return n if 0 < n < declared else declared


def twophoton_identity(folder: Path) -> tuple[str, str]:
    """`(name, fingerprint)` of one ThorImage/ThorSync acquisition, the same for
    its copies: what tells a copy from another acquisition of that name.

    ThorImage and ThorSync reuse their folder names, across experiments and once
    the share is cleared. The fingerprint is `Experiment.xml`'s `<Date uTime>`
    for an image folder (its content when it has none), and the size and a sample
    of the episode for a sync folder: takes of one length record episodes of one
    size. It is `""` when neither is there or readable.
    """
    experiment_xml = folder / EXPERIMENT_XML_FILENAME
    start = _thorimage_start_time(experiment_xml)
    if start is not None:
        return (folder.name, f"uTime={int(start)}")
    try:
        if experiment_xml.is_file():
            digest = hashlib.blake2b(experiment_xml.read_bytes(), digest_size=16)
            return (folder.name, f"xml={digest.hexdigest()}")
        episodes = sorted(folder.glob(EPISODE_GLOB))
        if episodes:
            return (folder.name, f"h5={_sampled_digest(episodes[0])}")
    except OSError:
        pass
    return (folder.name, "")


_SAMPLE_BYTES = 1024 * 1024


def _sampled_digest(path: Path) -> str:
    """*path*'s size with a digest of its start, middle and end: an episode is
    gigabytes, over a share.
    """
    size = path.stat().st_size
    digest = hashlib.blake2b(digest_size=16)
    with path.open("rb") as f:
        for offset in (0, size // 2, max(0, size - _SAMPLE_BYTES)):
            f.seek(offset)
            digest.update(f.read(_SAMPLE_BYTES))
    return f"{size}-{digest.hexdigest()}"


def thorimage_zstack_signature(experiment_xml: Path) -> tuple[int, int] | None:
    """`(slices, frameout_edges_per_slice)` ThorSync records for a
    step-and-shoot Z-stack, or None if this isn't one.

    A Z-stack's ThorSync episode has one `CaptureOn` segment *per slice*,
    each carrying one `FrameOut` edge per averaged frame -- confirmed on real
    data (2026-10-07, `AllPPL1xCI80`): `ZStage steps="201"` with
    `LSM averageMode="1" averageNum="4"` recorded 201 segments x 4 edges;
    with `averageMode="0"` 201 x 1. Comparing a single segment against
    `timepoints` (1) -- the streaming rule -- left every averaged Z-stack's
    SyncData unattributable.

    Slices are the ones recorded: a stack stopped early has fewer, as many
    as its frames. A Z-stack repeated over time (Z+T, streaming off) is
    assumed to be one segment per slice of every volume: never seen on real
    data, to study on a first real capture (out of scope for now).
    """
    try:
        root = ET.parse(experiment_xml).getroot()
    except ET.ParseError, OSError:
        return None
    z, stream = root.find("ZStage"), root.find("Streaming")
    timepoints = thorimage_timepoints(experiment_xml) or 1
    if z is None or z.get("enable") != "1":
        return None
    if stream is not None and stream.get("enable") == "1":
        return None
    try:
        steps = int(z.get("steps", "0"))
    except ValueError:
        return None
    if steps <= 1:
        return None
    declared = steps * timepoints
    frames = _channel_frames(experiment_xml.parent)
    slices = frames if frames is not None and 0 < frames < declared else declared
    return slices, thorimage_frame_average(experiment_xml)


def _folder_last_mtime(folder: Path) -> float:
    """The latest mtime of any file under *folder*, recursively. Files only: a
    directory's mtime misses one that keeps growing without a new entry
    (ThorSync's `Episode001.h5`). The folder's own when it holds no file.
    """
    mtimes = [info.st_mtime for info in list_files(folder).values()]
    return max(mtimes) if mtimes else folder.stat().st_mtime


def _is_file(path: Path) -> bool:
    """`Path.is_file`, which says no while a share is down, raising instead."""
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except FileNotFoundError, NotADirectoryError:
        return False


def classify_twophoton_folder(candidate: Path) -> TwoPhotonFolder | None:
    """*candidate* as a ThorSync/ThorImage folder, or None when it is neither (or
    is being deleted): on the share, or already on the destination. Raises
    OSError when it cannot be read.
    """
    if candidate.name.endswith(DELETING_SUFFIX):
        return None
    experiment_xml = candidate / EXPERIMENT_XML_FILENAME
    if _is_file(experiment_xml):
        start = _thorimage_start_time(experiment_xml)
        if start is None:
            experiment_xml.read_bytes()  # raises when it is there but unreadable
            start = candidate.stat().st_mtime
        return TwoPhotonFolder(candidate, "image", start)
    if candidate.name.startswith(SYNC_FOLDER_PREFIX):
        # ThorSync writes its settings file once, at the start: on the share
        # its mtime equals the folder's (real data: to the 0.1 s), and unlike
        # the folder's, a copy keeps it -- on the NAS the folder's own mtime is
        # the copy time, which misordered a 2P-only Z-stack's RecordingN.
        settings = candidate / SETTINGS_XML_FILENAME
        start = (settings if _is_file(settings) else candidate).stat().st_mtime
        return TwoPhotonFolder(candidate, "sync", start)
    return None


def discover_twophoton_folders(source_root: Path) -> list[TwoPhotonFolder]:
    """Find ThorSync/ThorImage take folders one level under each experiment
    folder in *source_root* (e.g. `source_root/MB247_CI63/SyncData102`); a
    ThorSync folder nothing was ever written to is left out.

    A *source_root* that is not there (the share may not be mounted yet) gives an
    empty list. A share that goes away meanwhile raises OSError: half of its
    folders must never pass for all of them. A folder this account may not open is
    skipped with a warning.
    """
    found: list[TwoPhotonFolder] = []
    if not source_root.is_dir():
        return found
    for experiment_dir in _subdirs(source_root):
        for candidate in _subdirs(experiment_dir):
            try:
                classified = classify_twophoton_folder(candidate)
                if classified is None or (
                    classified.kind == "sync" and not list_files(candidate)
                ):
                    continue
            except FileNotFoundError:
                continue  # removed meanwhile
            except PermissionError as e:
                log.warning("2P: skipping %s: %s", candidate, e)
                continue
            found.append(classified)
    return found


def _subdirs(folder: Path) -> list[Path]:
    """*folder*'s folders, by name: none when it is gone or not ours to open.
    Raises OSError when it cannot be read.
    """
    found: list[Path] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if stat.S_ISDIR(entry.stat().st_mode):
                        found.append(Path(entry.path))
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        return []
    except PermissionError as e:
        log.warning("2P: skipping %s: %s", folder, e)
        return []
    return sorted(found)


# How long an image folder with no image file at all must stay quiet before it
# counts as settled: longer than any acquisition (twophoton max_duration_s
# defaults to 1 h), since ThorImage writes no TIFF until the capture ends.
_EMPTY_IMAGE_FOLDER_SETTLE_S = 2 * 3600.0


def _has_image_data(folder: Path) -> bool:
    """Whether a ThorImage folder holds any image file besides its previews."""
    try:
        with os.scandir(folder) as entries:
            return any(
                e.name.lower().endswith((".tif", ".tiff")) and "_Preview" not in e.name
                for e in entries
            )
    except OSError:
        return False


def is_settled(
    folder: TwoPhotonFolder,
    settle_s: float,
    now: float | None = None,
    ahead_s: float = 0.0,
) -> bool:
    """Whether *folder* has been mtime-quiescent for at least *settle_s*, by its files
    as they are now (a run copies for hours after its scan). *ahead_s*: how far the
    clock of the 2P PC, which dates them, is known to be ahead of ours.

    Neither ThorSync nor ThorImage leaves a definitive "done" marker (see
    module docstring) -- this is the best available signal, same idea as the
    legacy script's delay-based check. One exception: ThorImage writes no
    TIFF until the capture ends, so mid-acquisition its folder holds only an
    `Experiment.xml` written at the start -- quiet for the whole capture.
    Such a folder only counts as settled after
    `_EMPTY_IMAGE_FOLDER_SETTLE_S` (an aborted, empty capture still gets
    transferred, later), so a sweep running during a long take never copies
    it half-written and then skips the complete one as "already present".
    """
    now = (time.time() if now is None else now) + ahead_s
    quiet_s = now - _folder_last_mtime(folder.path)
    if folder.kind == "image" and not _has_image_data(folder.path):
        return quiet_s >= max(settle_s, _EMPTY_IMAGE_FOLDER_SETTLE_S)
    return quiet_s >= settle_s


def _segment_start(sync: TwoPhotonFolder, segment: CaptureSegment) -> float:
    """When *segment*'s `CaptureOn` rose, in unix seconds on the 2P PC's clock."""
    return sync.start_time + segment.start_sample / (segment.sample_rate or 100_000.0)


def _starts_capture(
    image: TwoPhotonFolder, sync: TwoPhotonFolder, segment: CaptureSegment
) -> bool:
    """Whether *image*'s ThorImage start is the start of *segment*'s capture."""
    gap = abs(_segment_start(sync, segment) - image.start_time)
    return gap <= _CAPTURE_START_TOLERANCE_S


def _start_gap_seconds(take_start: float, candidate: TwoPhotonFolder) -> float:
    """The sole timestamp-tier acceptance/ranking criterion: how far
    *candidate*'s start drifted from the take's own start.

    On this trigger architecture, octacam is armed and then the 2P
    acquisition's own start signals octacam to start recording (via
    ThorSync) -- so a genuinely paired take and 2P folder should start within
    a couple of seconds of each other, not tens of seconds. Confirmed on
    real data: real matched pairs across two independent experiments showed
    start diffs of 0.5-9.6s (one 36s outlier on a session's very first
    pairing), regardless of `end`/duration. Since 2026-10-14 a synced take
    also stops with ThorImage, but a fixed-duration one still ends
    independently, so the end never decides. See `_end_gap_seconds`
    for that (informational-only) side.
    """
    return abs(candidate.start_time - take_start)


def _end_gap_seconds(take_end: float, candidate: TwoPhotonFolder) -> float:
    """How far *candidate*'s last write landed from the take's own computed
    end -- signed (positive: the 2P folder finished writing after the take
    ended -- ThorImage writes its TIFFs after the capture). Purely
    informational: a fixed-duration take stops independently of ThorImage,
    so this can differ by a lot and must never gate a match -- see
    `_start_gap_seconds` for the one criterion that does.
    """
    return last_write(candidate) - take_end


def _overlaps(
    take_start: float, take_end: float, candidate: TwoPhotonFolder, window_s: float
) -> bool:
    """Whether *candidate*'s `[start_time, last_mtime]` window overlaps
    `[take_start, take_end]`, each padded by *window_s* -- a loose "is this
    even worth investigating" pre-filter, used only to bound which
    `SyncData` folders get opened for signal verification (deliberately
    generous: verification itself, not timing shape, is what confirms or
    rejects the candidate -- see match_takes_to_twophoton_batch). Not used for
    the timestamp-only decision itself; see `_start_gap_seconds` for
    that.
    """
    if candidate.start_time > take_end + window_s:
        return False
    if candidate.start_time < take_start - window_s - _LONGEST_ACQUISITION_S:
        return False  # ended long before, whatever its last write
    return last_write(candidate) >= take_start - window_s


def match_take_to_twophoton(
    take_start: float,
    take_duration_s: float,
    candidates: list[TwoPhotonFolder],
    match_window_s: float,
) -> list[TwoPhotonMatch]:
    """Match a behavior take's time window against discovered 2P folders.

    A candidate matches only when its **start** lands within *match_window_s*
    of the take's own start (see `_start_gap_seconds`) -- octacam is
    triggered directly by the 2P acquisition's own start (via ThorSync), so a
    genuine pair's start should differ by at most a couple of seconds, not
    "somewhere within a loose window". This is *more* selective than the old
    duration-aware check against the false positive it was built to catch (a
    short, unrelated acquisition nested inside a much longer take): such a
    snapshot's own start essentially never coincidentally lands within a few
    seconds of the take's start, so the tight start window excludes it
    without needing to compare duration at all. End time and duration are
    **not** part of this decision -- a fixed-duration take stops independently
    of ThorImage, so they can differ and are only carried informationally
    (`_end_gap_seconds`, `TwoPhotonMatch.end_gap_s`).

    Returns 0-2 matches -- at most one per kind (`sync`/`image`); never
    forces a pairing that isn't there. When more than one same-kind candidate
    matches, the best-aligned (smallest start gap) wins and the match is
    flagged `ambiguous=True` so the caller can log/audit rather than
    silently trust it (real 2P sessions were found where ThorSync/ThorImage
    are *not* always started 1:1 with each other or with a single take).

    This is the timestamp-only fallback -- see
    `match_takes_to_twophoton_batch` for the verified/no-double-booking
    matcher `octacam process` actually drives.
    """
    take_end = take_start + take_duration_s

    by_kind: dict[str, list[tuple[float, TwoPhotonFolder]]] = {}
    for c in candidates:
        gap = _start_gap_seconds(take_start, c)
        if gap > match_window_s:
            continue
        by_kind.setdefault(c.kind, []).append((gap, c))

    matches: list[TwoPhotonMatch] = []
    for kind_matches in by_kind.values():
        kind_matches.sort(key=lambda item: item[0])
        best_gap, best_folder = kind_matches[0]
        matches.append(
            TwoPhotonMatch(
                folder=best_folder,
                gap_s=best_gap,
                ambiguous=len(kind_matches) > 1,
                end_gap_s=_end_gap_seconds(take_end, best_folder),
            )
        )
    return matches


def _tied(ranked: list, best_diff: int, best_gap: float, window_s: float) -> int:
    """Folders in *ranked* (diff, gap, folder, ...) as good as the best: the
    same edge-count diff and a start gap within *window_s* of the best's.
    """
    return len(
        {
            id(r[2])
            for r in ranked
            if r[0] == best_diff and abs(r[1] - best_gap) <= window_s
        }
    )


def match_takes_to_twophoton_batch(
    takes: list[TakeInfo],
    candidates: list[TwoPhotonFolder],
    match_window_s: float,
    verify_window_s: float,
    verify_with_signals: bool,
    other_takes: Sequence[TakeInfo] = (),
    known_offsets_s: Sequence[float] = (0.0,),
    paired: Callable[[], Collection[Path]] = tuple,
    unsure: set[Path] | None = None,
) -> dict[Path, list[TwoPhotonMatch]]:
    """Match a whole batch of takes (sharing one 2P share) against discovered
    2P folders, processed in chronological order so the same folder is never
    double-booked across two different takes.

    Two tiers, tried per take in this order:

    1. **Verified** (`confidence="verified"`): among the ThorSync captures that
       started with the take (within *match_window_s*, else within `START_GAP_S`),
       the one whose `Cameras` edge count matches the take's recorded
       frame count (`signals.read_capture_segments`). It claims that *segment*,
       not the folder: an episode can span several takes. The ThorImage folder
       that started with the segment and whose frame count matches its
       `FrameOut` edges is verified with it; when none has that count, the one that
       started with it is its images all the same (still being written, or stopped).
    2. **Timestamp** (`confidence="timestamp"`): what tier 1 did not resolve
       falls back to `match_take_to_twophoton` over the folders with nothing
       claimed in them.

    *verify_with_signals* off (or `h5py` unavailable, or no `SyncData` folder)
    leaves tier 2 alone.

    The takes are matched as if they had started later by how far the 2P PC's clock
    was ahead. When that is one of several *known_offsets_s*
    (`NasIndex.clock_offsets_s`), each take found nothing for at one is matched at the
    next, in the order that finds most. When not one of them has 2P data that started
    with it, the clocks may have been apart by something else then: they are matched
    at the offset (up to *verify_window_s*) at which most of them have a capture of
    their length (`_clock_offset`), with a warning, if two of them agree. One take
    alone does not tell, as many captures have one length: *unsure* gets the folders
    that may be its data. A capture that started with one of *other_takes* (known, but
    not in this batch), or in a folder of *paired* (asked only then), is another
    take's, and says nothing about the clocks.
    """
    start_gap_s = max(START_GAP_S, match_window_s)

    @functools.cache  # an episode is read once, an unreadable one not asked again
    def segments_of(sync: Path) -> list[CaptureSegment]:
        return (read_capture_segments(sync) or []) if verify_with_signals else []

    def match(
        offset_s: float, takes: list[TakeInfo], candidates: list[TwoPhotonFolder]
    ) -> dict[Path, list[TwoPhotonMatch]]:
        offsets = known_offsets_s if offset_s in known_offsets_s else (offset_s,)
        found = _match_batch(
            [t.shifted(offset_s) for t in takes],
            [t.shifted(s) for t in others for s in offsets],
            candidates,
            match_window_s,
            start_gap_s,
            segments_of,
        )
        if not offset_s:
            return found
        return {
            folder: [dataclasses.replace(m, clock_offset_s=offset_s) for m in matches]
            for folder, matches in found.items()
        }

    def match_in_turn(offsets: Iterable[float]) -> dict[Path, list[TwoPhotonMatch]]:
        found: dict[Path, list[TwoPhotonMatch]] = {}
        left, free = takes, candidates
        for known_s in offsets:
            found |= match(known_s, left, free)
            left = [t for t in left if not found[t.folder]]
            used = {m.folder.path for matches in found.values() for m in matches}
            free = [c for c in free if c.path not in used]
        return found

    others = list(other_takes)
    if len(known_offsets_s) > 1:
        others += takes  # each by the other clock too
    found = max(
        map(match_in_turn, itertools.permutations(known_offsets_s)),
        key=lambda found: sum(map(len, found.values())),
    )
    if any(found.values()):
        return found
    offset_s = _clock_offset(
        takes,
        candidates,
        start_gap_s,
        verify_window_s,
        [t.shifted(s) for t in other_takes for s in known_offsets_s],
        segments_of,
        frozenset(paired()),
        unsure if unsure is not None else set(),
    )
    if offset_s is None:
        return found
    log.warning(
        "2P: no 2P data started with any of %d take(s), but some did %.0f s %s: "
        "paired with that. Compare the clocks of this computer and the 2P PC, and "
        "check the pairs",
        len(takes),
        abs(offset_s),
        "later" if offset_s > 0 else "earlier",
    )
    return match(offset_s, takes, candidates)


def _fitting_segments(
    take: TakeInfo, sync: TwoPhotonFolder, segments: list[CaptureSegment]
) -> list[tuple[int, float, int]]:
    """`(edge diff, start gap, index)` of *sync*'s captures (*segments*) with as many
    camera pulses as *take* has frames; the gap is signed (positive: after the
    take).
    """
    fitting = []
    for index, segment in enumerate(segments):
        diff = camera_edge_diff(
            segment,
            take.camera_frame_counts,
            late_stop_s=LATE_STOP_S if take.stopped_early else 0.0,
            stop_idle_s=take.stop_idle_s,
        )
        if diff is not None and diff <= _VERIFY_TOLERANCE:
            gap = _segment_start(sync, segment) - take.start_time
            fitting.append((diff, gap, index))
    return fitting


def _clock_offset(
    takes: list[TakeInfo],
    candidates: list[TwoPhotonFolder],
    start_gap_s: float,
    verify_window_s: float,
    other_takes: Sequence[TakeInfo],
    segments_of: Callable[[Path], list[CaptureSegment]],
    paired: frozenset[Path],
    unsure: set[Path],
) -> float | None:
    """How far the 2P PC's clock is ahead (s): the start gap most *takes* have to
    a capture of their length, the smallest such, when two takes agree on it; else
    None, and *unsure* gets the folders of every such capture.
    """

    def anothers(sync: TwoPhotonFolder) -> bool:
        return sync.path.resolve() in paired or any(
            started_with(t, sync, start_gap_s) for t in other_takes
        )

    gaps = [
        (n, gap, c, index)
        for n, take in enumerate(takes)
        for c in candidates
        if c.kind == "sync"
        and _overlaps(
            take.start_time, take.start_time + take.duration_s, c, verify_window_s
        )
        and not anothers(c)
        for _diff, gap, index in _fitting_segments(take, c, segments_of(c.path))
        if abs(gap) <= verify_window_s
    ]
    if not gaps:
        return None

    def agreeing(gap: float) -> int:
        return len(
            {n for n, g, *_ in gaps if abs(g - gap) <= _CAPTURE_START_TOLERANCE_S}
        )

    n, best, sync, _index = max(gaps, key=lambda g: (agreeing(g[1]), -abs(g[1])))
    if agreeing(best) > 1:
        return best
    folders: set[Path] = set()
    for _n, _gap, c, k in gaps:
        segment = segments_of(c.path)[k]
        folders.add(c.path.resolve())
        folders.update(
            image.path.resolve()
            for image in candidates
            if image.kind == "image" and _starts_capture(image, c, segment)
        )
    if folders <= unsure:  # said already
        return None
    unsure |= folders
    log.warning(
        "2P: no 2P data started with %s, but a capture of its length did %.0f s %s "
        "(%s). If it is this take's, the two clocks were that far apart: it is paired "
        "once a second take shows the same. If not, it stays on the share until you "
        "delete the recording here",
        takes[n].folder,
        abs(best),
        "later" if best > 0 else "earlier",
        sync.path.name,
    )
    return None


def started_with(
    take: TakeInfo, folder: TwoPhotonFolder, gap_s: float = START_GAP_S
) -> bool:
    """Whether *folder* may hold *take*'s 2P data, by time alone: it started with
    the take, or is a ThorSync episode that was running then.
    """
    if folder.start_time > take.start_time + gap_s:
        return take.running
    if folder.start_time >= take.start_time - gap_s:
        return True
    return (
        folder.kind == "sync"
        and folder.start_time >= take.start_time - _LONGEST_ACQUISITION_S
        and last_write(folder) >= take.start_time
    )


def _match_batch(
    takes: list[TakeInfo],
    other_takes: list[TakeInfo],
    candidates: list[TwoPhotonFolder],
    match_window_s: float,
    start_gap_s: float,
    segments_of: Callable[[Path], list[CaptureSegment]],
) -> dict[Path, list[TwoPhotonMatch]]:
    """`match_takes_to_twophoton_batch` on clocks that agree to *start_gap_s*."""
    ordered = sorted(takes, key=lambda t: t.start_time)

    def anothers(take: TakeInfo, start: float) -> bool:
        """Whether a capture at *start*, not right with *take*, was with another."""
        return abs(start - take.start_time) > match_window_s and any(
            abs(start - other.start_time) <= match_window_s
            for other in (*takes, *other_takes)
        )

    claimed_folders: set[Path] = set()
    claimed_segments: set[tuple[Path, int]] = set()
    timepoints_cache: dict[Path, int | None] = {}
    result: dict[Path, list[TwoPhotonMatch]] = {}

    for take in ordered:
        take_end = take.start_time + take.duration_s
        matches: list[TwoPhotonMatch] = []
        # Rank every (folder, segment) within tolerance rather than taking the
        # first one found: the exact count wins over one a frame off.
        ranked: list[tuple[int, float, TwoPhotonFolder, int]] = []
        for c in candidates:
            if c.kind != "sync":
                continue
            if not _overlaps(take.start_time, take_end, c, start_gap_s):
                continue
            ranked += [
                (diff, abs(gap), c, index)
                for diff, gap, index in _fitting_segments(take, c, segments_of(c.path))
                if abs(gap) <= start_gap_s
                and (c.path, index) not in claimed_segments
                and not anothers(take, take.start_time + gap)
            ]
        if ranked:
            # Two takes can start within START_GAP_S: a capture that started with
            # this one goes before an exact count that did not.
            ranked.sort(key=lambda r: (r[1] > match_window_s, r[0], r[1]))
            best_diff, best_gap, best_folder, best_idx = ranked[0]
            # Ambiguous when another folder fits the pulse count equally well and
            # starts about as close: the start gap then barely decided.
            tied = _tied(ranked, best_diff, best_gap, match_window_s)
            matches.append(
                TwoPhotonMatch(
                    folder=best_folder,
                    gap_s=best_gap,
                    ambiguous=tied > 1,
                    confidence="verified",
                    end_gap_s=_end_gap_seconds(take_end, best_folder),
                )
            )
            claimed_segments.add((best_folder.path, best_idx))
            segment = segments_of(best_folder.path)[best_idx]
            image_ranked: list[tuple[int, float, TwoPhotonFolder]] = []
            for c in candidates:
                if c.kind != "image" or c.path in claimed_folders:
                    continue
                if not _starts_capture(c, best_folder, segment):
                    continue
                if c.path not in timepoints_cache:
                    timepoints_cache[c.path] = thorimage_expected_frameout_edges(
                        c.path / EXPERIMENT_XML_FILENAME
                    )
                timepoints = timepoints_cache[c.path]
                if timepoints is None:
                    continue
                diff = frameout_edge_diff(segment, timepoints)
                if diff <= thorimage_frameout_tolerance(
                    c.path / EXPERIMENT_XML_FILENAME
                ):
                    gap = _start_gap_seconds(take.start_time, c)
                    image_ranked.append((diff, gap, c))
            if image_ranked:
                image_ranked.sort(key=lambda r: (r[0], r[1]))
                best_diff, best_gap, best_image = image_ranked[0]
                tied = _tied(image_ranked, best_diff, best_gap, match_window_s)
                matches.append(
                    TwoPhotonMatch(
                        folder=best_image,
                        gap_s=best_gap,
                        ambiguous=tied > 1,
                        confidence="verified",
                        end_gap_s=_end_gap_seconds(take_end, best_image),
                    )
                )
                claimed_folders.add(best_image.path)
            else:
                begun = [
                    (abs(_segment_start(best_folder, segment) - c.start_time), c)
                    for c in candidates
                    if c.kind == "image"
                    and c.path not in claimed_folders
                    and _starts_capture(c, best_folder, segment)
                ]
                if begun:
                    _gap, image = min(begun, key=lambda b: b[0])
                    matches.append(
                        TwoPhotonMatch(
                            folder=image,
                            gap_s=_start_gap_seconds(take.start_time, image),
                            ambiguous=len(begun) > 1,
                            end_gap_s=_end_gap_seconds(take_end, image),
                        )
                    )
                    claimed_folders.add(image.path)

        resolved_kinds = {m.folder.kind for m in matches}
        # An episode all of whose captures are taken has nothing for this take.
        taken = Counter(path for path, _index in claimed_segments)
        spent = {p for p, n in taken.items() if n == len(segments_of(p))}
        remaining = [
            c
            for c in candidates
            if c.path not in claimed_folders | spent and c.kind not in resolved_kinds
        ]
        for m in match_take_to_twophoton(
            take.start_time, take.duration_s, remaining, match_window_s
        ):
            matches.append(m)
            claimed_folders.add(m.folder.path)

        result[take.folder] = matches
    return result


def render_twophoton_manifest(
    day_label: str,
    takes: list[dict],
    unclaimed: list[TwoPhotonFolder],
    source_reachable: bool,
    attributed: dict[Path, str] | None = None,
    cut_offs: dict[str, str] | None = None,
) -> str:
    """Render a human-readable `2p_reconciliation.md` for one day/session
    destination folder: every behavior take transferred that day against its
    matched 2P folder(s) (or "unmatched"), plus every 2P folder discovered on
    the share that day no take claimed -- the single legible file this feature
    replaces per-take `twophoton_match.json` digging with. Pure/deterministic
    (no filesystem access) so it's cheap to unit test in isolation from the
    disk-scanning caller.

    *takes* -- one dict per take: `{"name": str, "start_time": float,
    "duration_s": float, "armed": bool, "matches": list[dict]}`, where each
    match dict has `build_match_record`'s per-entry shape (`path`,
    `kind`, `gap_s`, `end_gap_s`, `ambiguous`, `confidence`).
    *unclaimed* is every still-live 2P folder that day no take's
    `twophoton_match.json` references. *source_reachable* -- False when the
    live rescan of the share (the plugin's `source`) couldn't happen (share
    unmounted), in which case the unclaimed-folder section is replaced by a
    note instead of silently claiming there's nothing unclaimed. *attributed*
    -- `{folder.path: fly_folder_name}` for whichever unclaimed folders the
    caller has decided belong to a specific fly (same decision the sweep
    itself makes, shown here purely as a preview -- see
    `sweep.attribute`); absent entries default to the
    generic bucket. *cut_offs* -- `{folder name: message}` for unclaimed
    ThorSync folders whose recording was cut off; a matched one carries its
    own `thorsync_cut_off` in the match entry. Both are listed up front
    under **Warnings**.
    """

    def fmt_time(t: float) -> str:
        return time.strftime("%H:%M:%S", time.localtime(t))

    lines = [
        f"# 2P reconciliation -- {day_label}",
        "",
        (
            f"Generated {time.strftime('%Y-%m-%d %H:%M:%S')} -- this file is "
            "fully regenerated on every `octacam process` run; hand edits will "
            "be overwritten."
        ),
        "",
        "<!-- warnings -->",
        "## Behavior takes",
        "",
        (
            f"Start {DELTA} is what decided the match (octacam is triggered "
            "directly by the 2P acquisition's own start, so a real pair's start "
            f"should agree to within a couple of seconds). End {DELTA} is "
            "informational only, never used to accept or reject a match: the 2P "
            "folder's last file write against the take's end, so it also counts "
            "ThorImage/ThorSync still writing after the capture (minutes after a "
            "long one), and it differs when octacam and the 2P side stopped "
            "independently (a take not synced with ThorImage)."
        ),
        "",
        (
            "| Take | Start | Duration | Armed | 2P match | Kind | Confidence "
            f"| Start {DELTA} | End {DELTA} (info) |"
        ),
        "|---|---|---|---|---|---|---|---|---|",
    ]
    warnings: list[str] = []
    for take in sorted(takes, key=lambda t: t["start_time"]):
        start = fmt_time(take["start_time"])
        duration = f"{take['duration_s']:.1f}s"
        armed = "yes" if take["armed"] else "no"
        matches = take["matches"]
        if not matches:
            lines.append(
                f"| {take['name']} | {start} | {duration} | {armed} | "
                "**unmatched** | | | | |"
            )
            continue
        for i, m in enumerate(matches):
            prefix = (
                f"{take['name']} | {start} | {duration} | {armed}"
                if i == 0
                else " |  |  | "
            )
            flag = " (ambiguous)" if m.get("ambiguous") else ""
            if m.get("no_images"):
                flag += " (no images saved)"
            if m.get("clock_offset_s"):
                flag += f" (2P clock {m['clock_offset_s']:+.0f} s off)"
            cut = m.get("thorsync_cut_off")
            if cut:
                flag += " (!) cut off"
                warnings.append(
                    f"**{take['name']}**: "
                    + cut.get("message", "ThorSync recording cut off")
                )
            end_gap = m.get("end_gap_s", 0.0)
            lines.append(
                f"| {prefix} | {m['path']}{flag} | {m['kind']} | "
                f"{m['confidence']} | {m['gap_s']}s | {end_gap:+.1f}s |"
            )

    lines += ["", "## Unclaimed 2P folders on the share"]
    if not source_reachable:
        lines += [
            "",
            (
                "the 2P share (the plugin's `source`) wasn't reachable when this file "
                "was generated -- this section couldn't be checked."
            ),
        ]
    elif not unclaimed:
        lines += ["", "None."]
    else:
        attributed = attributed or {}
        lines += [
            "",
            (
                "Not referenced by any take's `twophoton_match.json` above. "
                '"Filed under" is a preview of where `process` will actually '
                "put it: a specific fly's own `2P_only/` when its name matches "
                "that fly's already-claimed ThorImage prefix (e.g. a Z-stack done "
                "before the paired behavior takes), otherwise the generic "
                "`2p_only/<experiment>/<date>/` bucket -- may be a discarded/test "
                "recording either way."
            ),
            "",
            "| Folder | Kind | Start | Filed under |",
            "|---|---|---|---|",
        ]
        for f in sorted(unclaimed, key=lambda f: f.start_time):
            filed_under = attributed.get(f.path)
            filed = f"{filed_under}/2P_only" if filed_under else "2p_only/ (generic)"
            cut_msg = (cut_offs or {}).get(f.path.name)
            name = f"{f.path.name} (!) cut off" if cut_msg else f.path.name
            if cut_msg:
                warnings.append(f"**{f.path.name}** (unclaimed): {cut_msg}")
            lines.append(f"| {name} | {f.kind} | {fmt_time(f.start_time)} | {filed} |")

    marker = lines.index("<!-- warnings -->")
    lines[marker : marker + 1] = (
        ["## (!) Warnings", "", *[f"- {w}" for w in warnings], ""] if warnings else []
    )
    return "\n".join(lines) + "\n"


def build_match_record(matches: list[TwoPhotonMatch], source_root: Path) -> dict:
    """A JSON-able record of what was matched, for auditability.

    Paths are recorded relative to *source_root* (not absolute) so the record
    stays portable and doesn't leak the share's local mount point. `gap_s`
    is the start-time gap that decided the match (or ranked it, for a
    verified match); `end_gap_s` is informational only -- see
    `TwoPhotonMatch`. `clock_offset_s` is there only for a pair found by shifting
    the clocks.
    """
    return {
        "matched": [
            {
                "path": str(m.folder.path.relative_to(source_root)),
                "kind": m.folder.kind,
                "gap_s": round(m.gap_s, 1),
                "end_gap_s": round(m.end_gap_s, 1),
                "ambiguous": m.ambiguous,
                "confidence": m.confidence,
            }
            | (
                {"clock_offset_s": round(m.clock_offset_s, 1)}
                if m.clock_offset_s
                else {}
            )
            for m in matches
        ]
    }


_RECORDING_NUMBER_SUFFIX_RE = re.compile(r"_\d+$")


def _thorimage_base_name(name: str) -> str:
    """Strip a trailing `_<digits>` recording-number suffix, e.g.
    `"Fly1_004"` -> `"Fly1"`; `"Fly1"` (no `_<digits>` at the end,
    just a bare trailing digit that's part of the fly label itself) is
    unchanged, as is `"Fly1_Zstack"` (no digit suffix at all).

    Used only to derive a fly's *known* ThorImage prefix from its already-
    claimed matches -- an unclaimed candidate is compared against that prefix
    with a direct `startswith` check (see `sweep.attribute`),
    not by computing its own base name, so a same-session folder like
    `Fly1_Zstack_000` still correctly matches a known `Fly1` prefix even
    though its own base name would be `Fly1_Zstack`.
    """
    return _RECORDING_NUMBER_SUFFIX_RE.sub("", name)


_FLY_PREFIX_RE = re.compile(r"^(Fly\d+)(?:_|$)")


def _fly_prefix(name: str) -> str | None:
    """The leading `Fly<N>` token in *name*, or `None` if it doesn't start
    with one.

    `_thorimage_base_name` only strips a trailing `_<digits>` suffix, so
    it can't unify two folders for the same fly-session when the modality
    word is appended directly to the fly name itself with no digit to strip
    at all (confirmed on real data: a fly-session's own folders can be
    `Fly1_Streaming`, `Fly1_Streaming_000`, `Fly1_Zstack`,
    `Fly1_FastZ_Test`, `Fly1_ZT_Test` -- an open-ended, unenumerable set of
    modality vocabulary, not a suffix pattern). This extracts the fly
    identity itself instead of trying to strip every possible modality word,
    for use as a coarser fallback signal alongside `_thorimage_base_name`'s
    more precise (modality-preserving) prefix check.
    """
    m = _FLY_PREFIX_RE.match(name)
    return m.group(1) if m else None


def _thorimage_group_key(name: str) -> str:
    """The key used to group same-fly ThorImage folders when there's no
    *existing* claimed fly to attribute against at all (see
    `reconcile.promote_generic`) -- the leading `Fly<N>` token
    when present, else the plain trailing-recording-number-stripped base
    name.

    A real bug found building this: grouping by `_thorimage_base_name`
    alone can't unify a brand-new fly's *own first-ever* batch when it mixes
    modality words with no shared digit suffix to strip (e.g. `Fly1_Zstack`
    and `Fly1_004` -- the same fly, but `_thorimage_base_name` gives
    `"Fly1_Zstack"` and `"Fly1"`, two different keys) -- confirmed via a
    real promotion run that split one such batch into two separate new Fly
    folders. `_fly_prefix` already exists as exactly this coarser,
    modality-agnostic signal elsewhere (`sweep.attribute`'s own
    fallback), so grouping prefers it first and only falls back to
    `_thorimage_base_name` for a name with no `Fly<N>` token at all (a
    sync-correlated or otherwise non-Fly-prefixed name).
    """
    return _fly_prefix(name) or _thorimage_base_name(name)


def _thorimage_detail(name: str) -> str:
    """The modality/detail word(s) in a ThorImage folder name, beyond the fly
    number and any trailing recording-number suffix -- e.g. `"Zstack"` for
    `"Fly1_Zstack"` or `"Fly1_Zstack_000"`, `"FastZ_Test"` for
    `"Fly1_FastZ_Test"`, and `""` for a plain `"Fly1"`/`"Fly1_004"`
    (no detail beyond the fly/recording number) or for a name with no leading
    `Fly<N>` token at all (e.g. a `SyncData102` folder, which carries no
    fly-identifying name to extract a detail from).

    Used to fold a matched 2P folder's own detail into the reconciled
    `RecordingN_2P`/`RecordingN_Synced` directory name (see
    `reconcile.reconcile`), so the surface-level name hints at what's
    inside without opening it -- e.g. `Recording1_2P_Zstack` instead of a
    bare `Recording1_2P`.
    """
    base = _thorimage_base_name(name)
    m = _FLY_PREFIX_RE.match(base)
    if m is None:
        return ""
    return base[m.end() :]


def correlate_sync_folder_to_image(
    sync_folder: TwoPhotonFolder,
    image_candidates: list[TwoPhotonFolder],
    tolerance: int = _VERIFY_TOLERANCE,
    window_s: float = 3600.0,
) -> TwoPhotonFolder | None:
    """Find which discovered ThorImage folder *sync_folder* actually paired
    with, purely from the recorded DAQ signal -- no octacam take involved.

    A `SyncData*` folder's `FrameOut` edge count (per `CaptureOn` segment) is
    checked against every candidate's own `Experiment.xml <Timelapse
    timepoints="...">` (scaled for FastZ, see
    `thorimage_expected_frameout_edges`), within *window_s* of the sync folder's
    own start and starting with the segment it is checked against
    (`_starts_capture`); an exact/near match is decisive, the same signal
    already used to confirm a behavior-take pairing transitively (see
    `match_takes_to_twophoton_batch`) -- this is that same check with no take in
    the loop, for a `SyncData` folder that never matched any take at all (e.g. a
    same-fly Z-stack ThorSync happened to be running for). Returns the best
    (lowest edge-count diff) candidate within *tolerance*, or `None` (no h5py,
    no segments, or nothing within tolerance) -- never raises.
    """
    segments = read_capture_segments(sync_folder.path)
    if not segments:
        return None
    ranked: list[tuple[int, float, TwoPhotonFolder]] = []
    for candidate in image_candidates:
        gap = abs(candidate.start_time - sync_folder.start_time)
        if gap > window_s:
            continue
        timepoints = thorimage_expected_frameout_edges(
            candidate.path / EXPERIMENT_XML_FILENAME
        )
        if timepoints is None:
            continue
        zstack = thorimage_zstack_signature(candidate.path / EXPERIMENT_XML_FILENAME)
        if zstack is not None:
            # Whole-episode signature: one segment per slice, each with the
            # averaged-frame edge count (see thorimage_zstack_signature).
            slices, per_slice = zstack
            if not _starts_capture(candidate, sync_folder, segments[0]):
                continue
            if all(seg.frameout_edges == per_slice for seg in segments):
                diff = abs(len(segments) - slices)
                if diff <= tolerance:
                    ranked.append((diff, gap, candidate))
            continue
        seg_tolerance = max(
            tolerance,
            thorimage_frameout_tolerance(candidate.path / EXPERIMENT_XML_FILENAME),
        )
        for segment in segments:
            if not _starts_capture(candidate, sync_folder, segment):
                continue
            diff = frameout_edge_diff(segment, timepoints)
            if diff <= seg_tolerance:
                ranked.append((diff, gap, candidate))
    if not ranked:
        return None
    ranked.sort(key=lambda r: (r[0], r[1]))
    return ranked[0][2]
