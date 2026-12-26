"""Where the 2-photon module keeps its files, beside octacam's own recording
layout (`recording_format`): the take's 2P sidecars live in its
`octacam_recording/` info folder, the paired ThorImage/ThorSync folders under
`<take>/2P/<name>`, and its renders next to the take's grid. Also the one strict
listing of a 2P folder's files (`list_files`).
"""

import os
import stat
import time
from pathlib import Path

from octacam.files import is_partial

# The take's 2P facts, written by the plugin when the take ends: whether it was
# armed, synced with ThorImage, and the board's end-of-run report.
TAKE_INFO_FILENAME = "twophoton.json"
# What `process` paired the take with (and how), once its 2P data is copied.
MATCH_FILENAME = "twophoton_match.json"
# Written instead of MATCH_FILENAME while the take's 2P data isn't settled yet.
PENDING_FILENAME = "twophoton_pending.json"
# Which share experiment a 2P-only folder came from (attribution across runs).
TWOPHOTON_2P_ONLY_SOURCE_FILENAME = ".octacam_2p_source.json"
# One per fly: every RecordingN rename, append-only (a revert's record).
RECONCILIATION_LOG_FILENAME = "reconciliation_log.md"
# One per day: every take against its 2P data, rebuilt by each run.
MANIFEST_FILENAME = "2p_reconciliation.md"
# The paired 2P folders inside a take.
TWOPHOTON_DIRNAME = "2P"
# A fly's 2P-only acquisitions before the RecordingN renumber.
TWOPHOTON_ONLY_DIRNAME = "2P_only"
# A renumber's name for a session of a fly while it frees that session's own: the
# prefix and `<k>-`. A run stopped in between leaves it to the next one.
PARKED_PREFIX = ".reconcile-tmp-"
# The behavior + 2P quick-look video, beside the take's grid.
SYNCED_VIDEO_FILENAME = "synced_2p.mp4"
# Older takes (the rig's first NAS layout) kept videos and renders in these
# subfolders; develop's layout keeps both flat at the take's root.
LEGACY_BEHAVIOR_DIRNAME = "Behavior"
LEGACY_RENDERINGS_DIRNAME = "Renderings"
GRID_FILENAME = "grid.mp4"
# Appended to a verified share folder's name before its files are deleted. A
# delete cut short (a file open on the 2P PC) leaves a folder nothing takes for
# an acquisition, and a later run finishes it.
DELETING_SUFFIX = ".octacam-deleting"
# The copy a share folder being deleted has, in that folder.
COPY_NOTE_FILENAME = ".octacam_copy.json"
# An empty file made on the share for a moment: its date tells the 2P PC's clock.
CLOCK_FILENAME = ".octacam_clock"
# In the name of a stack while it is written.
STACK_TEMP_SUFFIX = ".octacam-assemble-part"


def list_files(folder: Path) -> dict[str, os.stat_result]:
    """The stat of every file under *folder*, by relative path.

    Raises OSError when any part of it cannot be read: `Path.rglob` and
    `Path.is_file` answer "nothing there" while a share is down, which a copy or
    a delete must never act on. A file removed meanwhile is left out.
    """
    files: dict[str, os.stat_result] = {}
    todo = [""]
    while todo:
        prefix = todo.pop()
        try:
            with os.scandir(folder / prefix) as found:
                entries = list(found)
        except FileNotFoundError:
            if not prefix:
                raise
            continue
        for entry in entries:
            try:
                info = entry.stat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                files[prefix + entry.name] = info
            elif not entry.is_symlink():
                todo.append(f"{prefix}{entry.name}/")
    return files


def share_clock_s(share: Path) -> float | None:
    """How far the clock of the computer that has *share* is ahead of ours (s), by
    the date it gives a new file; None when none can be made there.
    """
    probe = share / CLOCK_FILENAME
    try:
        probe.unlink(missing_ok=True)
        before = time.time()
        handle = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            dated = os.fstat(handle).st_mtime
        finally:
            os.close(handle)
        ahead_s = dated - (before + time.time()) / 2
        probe.unlink()
    except OSError:
        return None
    return ahead_s


def is_temp(path: Path) -> bool:
    """Whether *path* is a half-written copy or stack a killed run left."""
    return is_partial(path) or STACK_TEMP_SUFFIX in path.name


def info_file(take: Path, name: str) -> Path:
    """Where *take* keeps the 2P sidecar *name*: its `octacam_recording/` info
    folder, or the take itself for an older flat take (either layout reads).
    """
    from octacam.recording_format import recording_info_dir

    nested = recording_info_dir(take) / name
    flat = take / name
    return flat if not nested.exists() and flat.exists() else nested


def renders_dir(take: Path) -> Path:
    """Where *take*'s renders go: beside its grid (the take's root), or its
    `Renderings/` subfolder for an older take that already has one.
    """
    legacy = take / LEGACY_RENDERINGS_DIRNAME
    return legacy if legacy.is_dir() else take


def behavior_video(take: Path) -> Path | None:
    """The video a synced render shows for *take*: its grid, else its first
    camera video (either layout), else None.
    """
    for folder in (take, take / LEGACY_RENDERINGS_DIRNAME):
        if (folder / GRID_FILENAME).is_file():
            return folder / GRID_FILENAME
    for folder in (take, take / LEGACY_BEHAVIOR_DIRNAME):
        videos = sorted(
            p
            for p in folder.glob("*.mp4")
            if p.name != SYNCED_VIDEO_FILENAME and not is_partial(p)
        )
        if videos:
            return videos[0]
    return None
