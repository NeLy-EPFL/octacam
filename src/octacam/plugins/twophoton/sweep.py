"""2P data no take claimed: settled share folders are copied under the fly they
belong to (`<fly>/2P_only/<name>`, by ThorImage's own names), else into
`2p_only/<experiment>/<date>/<name>`; and a take transferred before its 2P data
settled is paired once it has. What may belong to a take recorded here and not
processed yet stays on the share for it (`waiting_takes`).
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import time
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from octacam import session_cache
from octacam.plugins.twophoton.copying import (
    CopyMode,
    SharedSources,
    Verified,
    already_verified,
    copy_twophoton_folder,
    finish_deletes,
    finish_pairing,
    holds_another,
    is_complete_copy,
    listing,
    remove_sources,
    write_source_marker,
)
from octacam.plugins.twophoton.layout import MATCH_FILENAME, TWOPHOTON_ONLY_DIRNAME
from octacam.plugins.twophoton.matching import (
    TakeInfo,
    TwoPhotonFolder,
    TwoPhotonMatch,
    _fly_prefix,
    _thorimage_base_name,
    correlate_sync_folder_to_image,
    is_settled,
    match_takes_to_twophoton_batch,
    started_with,
    twophoton_identity,
)
from octacam.plugins.twophoton.nas import (
    GENERIC_DIRNAME,
    NasIndex,
    fly_of_leaf,
    is_2p_only_leaf,
)
from octacam.plugins.twophoton.settings import TwoPhotonSettings, settings_for
from octacam.plugins.twophoton.takes import (
    current_take_dest,
    is_armed,
    match_record,
    match_start_s,
    pending_record,
    read_json,
    sidecar,
    start_s,
    stop_idle_s,
    stopped_early,
    summary_of,
)
from octacam.recording_format import (
    CONFIG_SNAPSHOT_FILENAME,
    being_recorded,
    recording_info_dir,
)

log = logging.getLogger("octacam")

# (experiment, ThorImage base name or "fly:<FlyN>") -> the fly folders whose data
# carries it.
FlyNames = dict[tuple[str, str], set[Path]]


def _add_fly_name(names: FlyNames, experiment: str, name: str, fly_dir: Path) -> None:
    names.setdefault((experiment, _thorimage_base_name(name)), set()).add(fly_dir)
    token = _fly_prefix(name)
    if token is not None:
        names.setdefault((experiment, f"fly:{token}"), set()).add(fly_dir)


def fly_names(index: NasIndex) -> FlyNames:
    """Each fly's ThorImage names: from its takes' paired ThorImage folders,
    and its 2P-only folders' source markers (a fly with no take at all).
    ThorImage names a fly's sessions consistently (`Fly1`, `Fly1_001`,
    `Fly1_Zstack`) even when its numbers differ from octacam's.
    """
    names: FlyNames = {}
    for take in index.takes:
        fly_dir = take.fly_dir(index.root)
        if fly_dir is None:
            continue
        for entry in take.match.get("matched", []):
            if entry.get("kind") == "image" and entry.get("path"):
                p = Path(entry["path"])
                _add_fly_name(names, p.parent.name, p.name, fly_dir)
    for leaf, experiment in index.source_markers.items():
        fly_dir = fly_of_leaf(leaf, index.root)
        if fly_dir is not None:
            _add_fly_name(names, experiment, leaf.name, fly_dir)
    return names


def attribute(
    folder: TwoPhotonFolder,
    experiment: str,
    names: FlyNames,
    image_candidates: list[TwoPhotonFolder],
) -> Path | None:
    """The fly folder *folder* (unclaimed) belongs to, or None (the generic
    bucket): the one fly of the same day whose ThorImage names it extends
    (`Fly1_Zstack` for `Fly1`), else whose `Fly<N>` token it shares. A ThorSync
    folder carries no name: it goes with the ThorImage folder its signals
    match (`correlate_sync_folder_to_image`). Never guesses between flies.
    """
    name = folder.path.name
    if folder.kind != "image":
        image = correlate_sync_folder_to_image(folder, image_candidates)
        if image is None:
            return None
        name = image.path.name
    # ThorImage reuses names every day (Fly1_Zstack in many experiments): only
    # a fly of the same day (day folders are YYMMDD_...) can claim one. Real
    # 2026-10-14: today's Fly1_Zstack was filed under September's Fly1.
    day = time.strftime("%y%m%d", time.localtime(folder.start_time))

    def same_day(fly_dir: Path) -> bool:
        prefix = fly_dir.parent.name[:6]
        return not prefix.isdigit() or prefix == day

    found = {
        fly_dir
        for (exp, base), fly_dirs in names.items()
        if exp == experiment and (name == base or name.startswith(base + "_"))
        for fly_dir in fly_dirs
        if same_day(fly_dir)
    }
    if not found:
        token = _fly_prefix(name)
        if token is not None:
            found = {
                d for d in names.get((experiment, f"fly:{token}"), set()) if same_day(d)
            }
    return next(iter(found)) if len(found) == 1 else None


def locally_matched(source_root: Path) -> set[Path]:
    """Share folders a cached local take is paired with (it may not be on the
    destination yet: a dry run, or a copy still pending).
    """
    matched: set[Path] = set()
    for folder in session_cache.all_folders():
        matched |= _recorded_folders(match_record(folder), source_root)
    return matched


def as_take(folder: Path, summary: dict) -> TakeInfo | None:
    """*folder* as the matcher needs it, None without a start time or duration."""
    start = match_start_s(folder, summary)
    duration_s = summary.get("duration_s")
    if start is None or duration_s is None:
        return None
    return TakeInfo(
        folder=folder,
        start_time=start,
        duration_s=duration_s,
        camera_frame_counts=[
            c["frames"]
            for c in summary.get("cameras", [])
            if isinstance(c.get("frames"), int)
        ],
        stopped_early=stopped_early(summary),
        stop_idle_s=stop_idle_s(folder, summary),
    )


def waiting_takes(
    source_root: Path, *, processing: Collection[Path] = (), more: Iterable[Path] = ()
) -> list[TakeInfo]:
    """The armed takes with 2P data under *source_root* that no run has paired or
    noted as pending: recorded here (the session cache) or among *more*, but not
    those the caller is *processing*. A take leaves the list once it is processed,
    its folder is deleted, or the cache forgets it. One being recorded right now is
    in it (`TakeInfo.running`): whether it was armed is only noted at its end.
    """
    from octacam.process import config_for_recording

    mine = {f.resolve() for f in processing}
    resolved = source_root.resolve()
    waiting: list[TakeInfo] = []
    for folder in dict.fromkeys(
        f.resolve() for f in (*session_cache.all_folders(), *more)
    ):
        if folder in mine or match_record(folder).get("matched"):
            continue
        if pending_record(folder) is not None:
            continue
        running = being_recorded(folder)
        summary = summary_of(folder)
        if not running and not is_armed(folder, summary):
            continue
        settings = settings_for(
            config_for_recording(folder, None),
            recording_info_dir(folder) / CONFIG_SNAPSHOT_FILENAME,
        )
        root = settings.source_root if settings is not None else None
        take = as_take(folder, summary)
        if take is not None and root is not None and root.resolve() == resolved:
            waiting.append(replace(take, running=running))
    return waiting


def held_for(
    waiting: Sequence[TakeInfo], folders: Iterable[TwoPhotonFolder], index: NasIndex
) -> dict[Path, TakeInfo]:
    """The share folders among *folders* that may be a *waiting* take's data, by
    their time (`matching.started_with`) on the 2P PC's clock, and whose.
    """
    takes = [
        (t, t.shifted(s)) for t in waiting for s in index.clock_offsets_s(t.start_time)
    ]
    return {f.path: t for f in folders for t, moved in takes if started_with(moved, f)}


@contextlib.contextmanager
def one_run_at_a_time(dry_run: bool = False) -> Iterator[None]:
    """Wait for another run of this user that is copying 2P data: two would copy,
    record and delete the same share folders. A dry run never waits.
    """
    if dry_run:
        yield
        return
    path = session_cache.cache_dir() / "twophoton.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+")  # noqa: SIM115
    except OSError as e:
        log.debug("2P: no lock (%s)", e)
        yield
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.seek(0)
            log.info(
                "2P: waiting for another octacam run (process %s) that copies 2P data",
                handle.read().strip() or "unknown",
            )
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_EX)
        handle.truncate(0)
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        yield


def still_written(
    matches: Iterable[TwoPhotonMatch], settle_s: float
) -> list[TwoPhotonMatch]:
    """Those of *matches* whose folder has not settled, by the 2P PC's clock."""
    return [
        m
        for m in matches
        if not is_settled(m.folder, settle_s, ahead_s=m.clock_offset_s)
    ]


@dataclass
class PendingTake:
    folder: Path
    take: TakeInfo
    record: dict


def pending_takes(source_root: Path) -> list[PendingTake]:
    """Cached local takes still waiting for 2P data from *source_root*. A take
    whose local folder is gone (deleted, or past the cache's retention) cannot
    be found this way.
    """
    resolved = source_root.resolve()
    pending = []
    for folder in session_cache.all_folders():
        record = pending_record(folder)
        if not record:
            continue
        try:
            if Path(record["source_root"]).resolve() != resolved:
                continue
        except KeyError, OSError:
            continue
        summary = summary_of(folder)
        take = as_take(folder, summary) or TakeInfo(
            folder=folder,
            start_time=record["start_time"],
            duration_s=record["duration_s"],
            camera_frame_counts=record.get("camera_frame_counts", []),
        )
        pending.append(PendingTake(folder, take, record))
    return pending


def _partial_pairing(take: Path, source_root: Path) -> set[Path]:
    """The share folders a pending *take* was paired with, when copying them
    failed (its match record says `complete: false`); else none.
    """
    record = read_json(sidecar(take, MATCH_FILENAME)) or {}
    if record.get("complete") is not False:
        return set()
    return _recorded_folders(record, source_root)


def _recorded_folders(record: dict, source_root: Path) -> set[Path]:
    """The share folders a match *record* names. A folder that holds another
    acquisition than the record's by now is not: the share reuses names. A record
    from before it said which one claims its folders by name.
    """
    folders: set[Path] = set()
    for entry in record.get("matched", []):
        if not entry.get("path"):
            continue
        share = source_root / entry["path"]
        identity = entry.get("identity")
        if identity and twophoton_identity(share)[1] not in (identity, ""):
            continue
        folders.add(share.resolve())
    return folders


@dataclass
class SweepResult:
    copied: int = 0
    failed: int = 0
    # The unclaimed share folders it filed.
    filed: set[Path] = field(default_factory=set)
    # Synced renders for takes paired late: (take dest, take start).
    renders: list[tuple[Path, float | None]] = field(default_factory=list)


def sweep(
    source_root: Path,
    folders: list[TwoPhotonFolder],
    index: NasIndex,
    settings: TwoPhotonSettings,
    mode: CopyMode,
    *,
    claimed_this_run: frozenset[Path] = frozenset(),
    waiting: Sequence[TakeInfo] = (),
    unsure: set[Path] | None = None,
    delete_sources: bool = False,
) -> SweepResult:
    """Pair pending takes with share folders that have settled since, then copy
    every settled folder nobody claims: not paired with a take (this run's,
    cached local ones', or any on the destination), not one a *waiting* take may
    need, and not completely on the destination already (by acquisition identity,
    as names repeat across experiments). A copy cut short is finished where it is.
    *folders* is this run's scan of *source_root*. With *delete_sources* (the
    rig deletes after transfer), each share folder whose copy was verified by
    content is deleted, as a paired take's are. One of *unsure* may be the data of a
    take this run could not pair: it stays unless a pending take gets it.
    """
    result = SweepResult()
    if delete_sources and not mode.dry_run:
        finish_deletes(source_root, index.twophoton_dirs_named)
    # A pending take's partial copy: its folders go back to that take, whatever
    # the destination already holds of them, and are never filed elsewhere.
    pending = pending_takes(source_root)
    retrying: set[Path] = set()
    for p in pending:
        retrying |= _partial_pairing(p.folder, source_root)
    claimed = (
        index.matched_sources(source_root)
        | locally_matched(source_root)
        | claimed_this_run
    ) - retrying
    unclaimed: list[TwoPhotonFolder] = []
    unfinished: dict[Path, Path] = {}  # share folder -> where its copy was begun
    stored: list[TwoPhotonFolder] = []  # copied before, but still on the share
    for f in folders:
        if f.path.resolve() in claimed:
            stored.append(f)
            continue
        if f.path.resolve() not in retrying:
            copy = _copy_of(f, index)
            if copy is not None and is_complete_copy(copy, f.path):
                stored.append(f)
                continue
            if copy is not None:
                unfinished[f.path] = copy
        unclaimed.append(f)
    # An episode can span several takes: one that a transferred take is paired with
    # may hold a pending take's capture too.
    candidates = [
        f for f in folders if f in unclaimed or (f.kind == "sync" and unclaimed)
    ]
    unsure = set() if unsure is None else unsure
    taken = {*retrying, *unsure}
    if pending and candidates:
        taken |= _pair_pending(
            source_root,
            pending,
            candidates,
            settings,
            mode,
            result,
            index,
            waiting,
            unsure,
            delete_sources,
        )
    unclaimed = [f for f in unclaimed if f.path.resolve() not in taken]
    held = held_for(waiting, unclaimed, index)
    for take in {t.folder: t for t in held.values()}.values():
        log.warning(
            "2P sweep: leaving %s on the share for %s, which is not processed yet. "
            "Process that recording, or delete it if it is not needed",
            ", ".join(p.name for p, t in held.items() if t.folder == take.folder),
            take.folder,
        )
    ahead_s = index.clock_offsets_s(time.time())[0]
    if delete_sources and not mode.dry_run:
        stored = [f for f in stored if f.path.resolve() not in unsure]
        waits = [*waiting, *(p.take for p in pending_takes(source_root))]
        remove_sources(_released(stored, index, waits, settings, mode), source_root)
    todo = [
        f
        for f in unclaimed
        if f.path not in held and is_settled(f, settings.settle_s, ahead_s=ahead_s)
    ]
    if not todo:
        log.info("2P sweep: nothing new and settled under %s", source_root)
        return result

    names = fly_names(index) if settings.attribute_unclaimed_to_fly else {}
    deletable: Verified = {}
    for folder in todo:
        experiment = folder.path.parent.name
        images = [
            c for c in folders if c.kind == "image" and c.path.parent.name == experiment
        ]
        dest = unfinished.get(folder.path)
        if dest is None:
            fly_dir = attribute(folder, experiment, names, images) if names else None
            dest = _new_dest(folder, experiment, fly_dir, index.root)
        else:
            fly_dir = fly_of_leaf(dest, index.root)
        if folder.kind == "sync":
            from octacam.plugins.twophoton.signals import (
                describe_cut_off,
                episode_cut_off,
            )

            cut = episode_cut_off(folder.path)
            if cut is not None:
                log.warning("2P sweep: %s", describe_cut_off(folder.path.name, cut))
        copied = copy_twophoton_folder(folder, dest, mode)
        result.copied += len(copied.copied)
        result.failed += len(copied.failed)
        if not mode.dry_run and not copied.failed:
            log.info("2P sweep: %s -> %s", folder.path, dest)
            flys = fly_dir is not None and is_2p_only_leaf(dest)
            if flys:
                write_source_marker(dest, experiment)
            index.note_copy(dest, experiment if flys else None)
            result.filed.add(folder.path.resolve())
            if delete_sources and copied.verified:
                deletable[folder.path] = (copied.verified, dest)
    if deletable:
        remove_sources(deletable, source_root)
    elif delete_sources and mode.dry_run and todo:
        log.info(
            "[dry-run] 2P sweep: would delete the %d share folder(s) once their "
            "copies are verified",
            len(todo),
        )
    log.info(
        "%s2P sweep: %d folder(s), %d file(s) copied, %d failed",
        "[dry-run] " if mode.dry_run else "",
        len(todo),
        result.copied,
        result.failed,
    )
    return result


def _released(
    stored: Iterable[TwoPhotonFolder],
    index: NasIndex,
    waiting: Sequence[TakeInfo],
    settings: TwoPhotonSettings,
    mode: CopyMode,
) -> Verified:
    """Those of the *stored* share folders (copied by an earlier run) that no take
    waits for: each was kept for one that has its data by now or was deleted, or its
    delete failed or was never reached. Every copy of it must be the same by content.
    """
    held = held_for(waiting, stored, index)
    ahead_s = index.clock_offsets_s(time.time())[0]
    released: Verified = {}
    for folder in stored:
        try:
            if folder.path in held or not is_settled(
                folder, settings.settle_s, ahead_s=ahead_s
            ):
                continue
            copies = [
                p
                for p in index.twophoton_dirs_named(folder.path.name)
                if twophoton_identity(p) == twophoton_identity(folder.path)
            ]
            files = listing(folder.path) if copies else {}
            if files and all(already_verified(p, files, mode) for p in copies):
                released[folder.path] = (files, copies[0])
        except OSError:
            continue  # gone, deleted by this run, or not readable now
    return released


def _new_dest(
    folder: TwoPhotonFolder, experiment: str, fly_dir: Path | None, root: Path
) -> Path:
    """Where the sweep files *folder*: under *fly_dir*, else in the generic
    bucket's day. When another acquisition of that name is there already (the
    share was cleared and the name used again the same day), in the generic bucket
    under the day and its start time.
    """
    name = folder.path.name
    start = time.localtime(folder.start_time)
    generic = root / GENERIC_DIRNAME / experiment
    dest = (
        fly_dir / TWOPHOTON_ONLY_DIRNAME / name
        if fly_dir is not None
        else generic / time.strftime("%y%m%d", start) / name
    )
    try:
        occupied = holds_another(folder.path, dest)
    except OSError:
        occupied = False  # the copy finds out, and fails
    if occupied:
        other = generic / time.strftime("%y%m%d_%H%M%S", start) / name
        log.warning(
            "2P sweep: %s holds another acquisition of that name; %s goes to %s",
            dest,
            folder.path,
            other,
        )
        return other
    return dest


def _copy_of(folder: TwoPhotonFolder, index: NasIndex) -> Path | None:
    """Where *folder* is on the destination already, whole or in part: a same-named
    folder that is the same acquisition (`twophoton_identity`). A finished one
    first.
    """
    same_name = index.twophoton_dirs_named(folder.path.name)
    if not same_name:
        return None
    want = twophoton_identity(folder.path)
    copies = [p for p in same_name if twophoton_identity(p) == want]
    return next((p for p in copies if is_complete_copy(p)), next(iter(copies), None))


def _pair_pending(
    source_root: Path,
    pending: list[PendingTake],
    candidates: list[TwoPhotonFolder],
    settings: TwoPhotonSettings,
    mode: CopyMode,
    result: SweepResult,
    index: NasIndex,
    waiting: Sequence[TakeInfo],
    unsure: set[Path],
    delete_sources: bool,
) -> set[Path]:
    """Pair each *pending* take with those of *candidates* that match it now,
    copying them into its destination. Returns the folders taken out of the
    sweep: paired, matched but still being written (the take waits), or *unsure*,
    maybe a take's.
    """
    by_folder = {p.folder: p for p in pending}
    dests = {
        p.folder: current_take_dest(
            Path(p.record["dest"]), start_s(summary_of(p.folder))
        )
        for p in pending
    }
    batch = match_takes_to_twophoton_batch(
        [p.take for p in pending],
        candidates,
        settings.match_window_s,
        settings.verify_window_s,
        settings.verify_with_signals,
        [*waiting, *index.known_takes(without=set(dests.values()))],
        index.clock_offsets_s(pending[0].take.start_time),
        paired=lambda: index.matched_sources(source_root),
        unsure=unsure,
    )
    shared = SharedSources(batch.values(), held_for(waiting, candidates, index))
    taken = set(unsure)
    for take_folder, matches in batch.items():
        if not matches:
            continue
        taken.update(m.folder.path.resolve() for m in matches)
        writing = still_written(matches, settings.settle_s)
        if writing:
            log.info(
                "2P sweep: %s still being written \N{EM DASH} pending take %s waits",
                ", ".join(m.folder.path.name for m in writing),
                take_folder,
            )
            shared.finish(matches, None)
            continue
        item = by_folder[take_folder]
        dest = dests[take_folder]
        take_mode = CopyMode(
            verify=item.record.get("verify", mode.verify),
            by_content=item.record.get("by_content", mode.by_content),
            dry_run=mode.dry_run,
            assemble=mode.assemble,
        )
        paired = finish_pairing(take_folder, dest, matches, source_root, take_mode)
        result.failed += paired.failed
        result.copied += paired.copied
        log.info(
            "2P sweep: paired %s with the earlier take %s",
            ", ".join(str(m.folder.path) for m in matches),
            take_folder,
        )
        index.refresh_take(dest)
        if paired.complete:
            result.renders.append((dest, start_s(summary_of(item.folder))))
        # The take's own choice, made when it was transferred (its copies are
        # compared by content then), and the user's to delete their share data.
        deleting = delete_sources and not mode.dry_run
        done = shared.finish(matches, paired if deleting else None)
        if done:
            remove_sources(done, source_root)
    return taken
