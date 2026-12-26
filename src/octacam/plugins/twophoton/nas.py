"""One walk of the destination tree, for everything the 2P steps ask of it: the
transferred takes (with their summaries and pairing records) and every 2P
folder already there.

Built once per run and destination. The walk never enters a 2P folder, a take's
metadata or a take's subfolders other than `2P/`, the folders the settings leave
out (`skip_folders`), nor goes deeper than the layout needs (`MAX_DEPTH`).
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from octacam.plugins.twophoton.layout import (
    LEGACY_BEHAVIOR_DIRNAME,
    LEGACY_RENDERINGS_DIRNAME,
    PARKED_PREFIX,
    TWOPHOTON_2P_ONLY_SOURCE_FILENAME,
    TWOPHOTON_DIRNAME,
    TWOPHOTON_ONLY_DIRNAME,
    share_clock_s,
)
from octacam.plugins.twophoton.matching import START_GAP_S
from octacam.plugins.twophoton.takes import (
    match_record,
    read_json,
    start_s,
    summary_of,
    take_info,
)
from octacam.recording_format import RECORDING_INFO_DIRNAME, is_recording_dir

if TYPE_CHECKING:
    from octacam.plugins.twophoton.matching import TakeInfo

log = logging.getLogger("octacam")

# Clocks this close (s) are taken as one: a take and its 2P data start within a few.
CLOCKS_AGREE_S = 2.0
# The generic bucket for 2P data no fly claims: 2p_only/<experiment>/<date>/<name>.
GENERIC_DIRNAME = "2p_only"
# A fly's renumbered 2P-only session: RecordingN_2P[_<detail>]/2P/<name>.
RECONCILED_2P_DIR_RE = re.compile(
    rf"^(?:{re.escape(PARKED_PREFIX)}\d+-)*Recording\d+_2P(_.+)?$"
)
# Files only a ThorImage/ThorSync folder holds: never walked into.
_ACQUISITION_MARKERS = ("Experiment.xml", "ThorRealTimeDataSettings.xml")
# How deep the walk goes: a take is <day>/<fly>/<take> and a renumbered 2P-only
# session's folder <day>/<fly>/RecordingN_2P/2P (4); one more level allows a
# deeper relative_directory. Every folder down to here is listed over the share,
# recordings in it or not, unless `skip_folders` names its top one.
MAX_DEPTH = 5


def is_2p_only_leaf(leaf: Path) -> bool:
    """Whether the 2P folder *leaf* sits in a fly's `2P_only/` or a
    `RecordingN_2P*/2P/`: 2P data without a behavior take.
    """
    parent = leaf.parent
    return parent.name == TWOPHOTON_ONLY_DIRNAME or (
        parent.name == TWOPHOTON_DIRNAME
        and bool(RECONCILED_2P_DIR_RE.match(parent.parent.name))
    )


def fly_of_leaf(leaf: Path, root: Path) -> Path | None:
    """The fly folder, `<root>/<day>/<fly>`, whose 2P-only folder *leaf* is; None
    when it is none.
    """
    if not is_2p_only_leaf(leaf):
        return None
    wrapped = leaf.parent.name == TWOPHOTON_DIRNAME
    fly_dir = leaf.parents[2] if wrapped else leaf.parents[1]
    return fly_dir if _is_fly_dir(fly_dir, root) else None


def _is_fly_dir(folder: Path, root: Path) -> bool:
    return folder.is_relative_to(root) and len(folder.relative_to(root).parts) == 2


@dataclass
class NasTake:
    """A transferred take: its folder, summary, pairing record and plugin facts."""

    path: Path
    summary: dict
    match: dict
    info: dict

    def fly_dir(self, root: Path) -> Path | None:
        """`<root>/<day>/<fly>` the take sits in; None at any other depth, where
        the folders above it may be several flies.
        """
        return self.path.parent if _is_fly_dir(self.path.parent, root) else None


@dataclass
class NasIndex:
    root: Path
    takes: list[NasTake] = field(default_factory=list)
    # Every 2P folder on the destination: in a take's 2P/, a fly's 2P_only/, a
    # RecordingN_2P*/2P/, or the generic bucket.
    twophoton_dirs: list[Path] = field(default_factory=list)
    # A take-less fly's 2P-only folder -> the share experiment it came from.
    source_markers: dict[Path, str] = field(default_factory=dict)
    # How far the 2P PC's clock is ahead now (s), when measured (`measure_clock`).
    share_clock_s: float | None = None

    @classmethod
    def build(
        cls, root: Path, *, skip: Collection[str] = (), max_depth: int = MAX_DEPTH
    ) -> NasIndex:
        """Walk *root*, but not its folders named in *skip*. Raises OSError when
        the destination goes away meanwhile: a take that is not seen has its 2P
        data taken for nobody's.
        """
        index = cls(root)
        try:
            root.stat()  # is_dir() says no while the server does not answer
        except FileNotFoundError:
            return index
        index._walk(max_depth, skip)
        return index

    def _walk(self, max_depth: int, skip: Collection[str]) -> None:
        def on_error(e: OSError) -> None:
            if not isinstance(e, PermissionError | FileNotFoundError):
                raise e

        for directory, subdirs, files in os.walk(self.root, onerror=on_error):
            here = Path(directory)
            rel = here.relative_to(self.root).parts
            if is_recording_dir(here):
                self.takes.append(
                    NasTake(here, summary_of(here), match_record(here), take_info(here))
                )
                self._leaves(here / TWOPHOTON_DIRNAME)
                subdirs[:] = []
            elif here.name in (TWOPHOTON_DIRNAME, TWOPHOTON_ONLY_DIRNAME) or (
                len(rel) == 3 and rel[0] == GENERIC_DIRNAME
            ):
                self._leaves(here)
                subdirs[:] = []
            elif any(marker in files for marker in _ACQUISITION_MARKERS):
                subdirs[:] = []  # a 2P folder somewhere unexpected
            elif len(rel) >= max_depth:
                subdirs[:] = []
            else:
                subdirs[:] = sorted(
                    d
                    for d in subdirs
                    if d
                    not in (
                        RECORDING_INFO_DIRNAME,
                        LEGACY_BEHAVIOR_DIRNAME,
                        LEGACY_RENDERINGS_DIRNAME,
                    )
                    and (rel or d not in skip)
                )

    def _leaves(self, parent: Path) -> None:
        """Note each 2P folder in *parent* (absent: none)."""
        try:
            leaves = sorted(p for p in parent.iterdir() if p.is_dir())
        except FileNotFoundError, NotADirectoryError, PermissionError:
            return
        for leaf in leaves:
            self.twophoton_dirs.append(leaf)
            marker = read_json(leaf / TWOPHOTON_2P_ONLY_SOURCE_FILENAME)
            if marker and marker.get("experiment"):
                self.source_markers[leaf] = str(marker["experiment"])

    # ------------------------------------------------------------ updates

    def note_copy(self, leaf: Path, experiment: str | None = None) -> None:
        """Add a 2P folder this run copied (with its source marker)."""
        if leaf not in self.twophoton_dirs:
            self.twophoton_dirs.append(leaf)
        if experiment:
            self.source_markers[leaf] = experiment

    def refresh_take(self, path: Path) -> None:
        """Re-read a take this run paired, as the walk would now see it."""
        for take in self.takes:
            if take.path == path:
                take.match = match_record(path)
                for entry in take.match.get("matched", []):
                    if entry.get("path"):
                        self.note_copy(
                            path / TWOPHOTON_DIRNAME / Path(entry["path"]).name
                        )

    def relocate(self, source: Path, target: Path) -> None:
        """Follow a folder the reconcile moved, with everything under it."""

        def moved(path: Path) -> Path:
            return (
                target / path.relative_to(source)
                if path.is_relative_to(source)
                else path
            )

        for take in self.takes:
            take.path = moved(take.path)
        self.twophoton_dirs = [moved(leaf) for leaf in self.twophoton_dirs]
        self.source_markers = {moved(k): v for k, v in self.source_markers.items()}

    # ------------------------------------------------------------ queries

    def matched_sources(self, source_root: Path) -> set[Path]:
        """Every share folder a transferred take is paired with. A record names
        its folder by share path, and ThorImage and ThorSync reuse names from day
        to day once the share is cleared (real 2026-10-22: Fly1_Streaming_002 and
        SyncData202 were also paired on 10-16 and 10-20, so the new ones were
        never swept): a name claims the share folder only when the take's copy
        is that acquisition (`twophoton_identity`), or has no complete copy yet.
        """
        from octacam.plugins.twophoton.matching import twophoton_identity

        claimed: set[Path] = set()
        share_ids: dict[Path, tuple[str, str] | None] = {}
        for take in self.takes:
            for entry in take.match.get("matched", []):
                if not entry.get("path"):
                    continue
                share = (source_root / entry["path"]).resolve()
                copy = take.path / TWOPHOTON_DIRNAME / Path(entry["path"]).name
                # A partial copy is not the acquisition yet, but it is claimed.
                if copy.is_dir() and take.match.get("complete") is not False:
                    if share not in share_ids:
                        share_ids[share] = (
                            twophoton_identity(share) if share.is_dir() else None
                        )
                    want = share_ids[share]
                    if (
                        want is not None
                        and want[1]
                        and twophoton_identity(copy) != want
                    ):
                        continue  # another acquisition under the same name
                claimed.add(share)
        return claimed

    def known_takes(self, without: Collection[Path] = ()) -> list[TakeInfo]:
        """The takes here, but not those at *without*, by when they started: what
        tells the matcher that a capture is another take's.
        """
        from octacam.plugins.twophoton.matching import TakeInfo

        known: list[TakeInfo] = []
        for take in self.takes:
            start_ns = take.summary.get("first_frame_time_ns") or take.summary.get(
                "start_time_ns"
            )
            if take.path not in without and isinstance(start_ns, int | float):
                duration_s = take.summary.get("duration_s") or 0.0
                known.append(TakeInfo(take.path, start_ns / 1e9, duration_s, []))
        return known

    def measure_clock(self, share: Path) -> None:
        """Compare the clock of the 2P PC, which dates its data, with ours."""
        ahead_s = share_clock_s(share)
        if ahead_s is None:
            log.info(
                "2P: the clock of the 2P PC cannot be checked (no file can be made in "
                "%s). Keep it together with this computer's",
                share,
            )
            return
        self.share_clock_s = ahead_s if abs(ahead_s) > CLOCKS_AGREE_S else 0.0
        if abs(ahead_s) > START_GAP_S:
            log.warning(
                "The clock of the 2P PC is %.0f s %s this computer's. octacam allows "
                "for it, but set both from the network",
                abs(ahead_s),
                "ahead of" if ahead_s > 0 else "behind",
            )

    def clock_offset_s(self, start_time: float) -> float:
        """How far the 2P PC's clock was ahead (s) at *start_time*: what it is now,
        unless a pair of takes nearer to *start_time* than now (and within a day)
        says otherwise. 0 when nothing tells.
        """
        pairs = [
            (abs(start - start_time), entry.get("clock_offset_s", 0.0))
            for take in self.takes
            if (start := start_s(take.summary)) is not None
            for entry in take.match.get("matched", [])
            if entry.get("confidence") == "verified"
        ]
        gap, offset_s = min(pairs, default=(math.inf, 0.0))
        now_s = self.share_clock_s
        if now_s is None:
            return offset_s if gap <= 86400 else 0.0
        same = abs(offset_s - now_s) <= START_GAP_S  # the finer one, then
        closer = gap <= min(86400, abs(time.time() - start_time))
        return offset_s if closer and not same else now_s

    def twophoton_dirs_named(self, name: str) -> list[Path]:
        return [p for p in self.twophoton_dirs if p.name == name]
