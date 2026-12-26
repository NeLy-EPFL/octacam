"""`octacam process`'s 2P steps (`TwoPhotonSteps`), for recordings that enable
the twophoton plugin and name a 2P `source` (see `settings`).

Right after the recordings' own transfer (the data first):

1. pair each armed take with its ThorSync/ThorImage folders on the share (by
   the ThorSync signals, else start time; `matching`) and copy them into it as
   `<take>/2P/<name>`, ThorImage's frames as one stack per channel; a take whose
   2P data is still being written waits (`twophoton_pending.json`);
2. sweep the share for settled 2P data nobody claims, filed under its fly;
3. rewrite the touched days' `2p_reconciliation.md`;
4. renumber the touched flies' sessions (`RecordingN_<Beh|2P|Synced>`), and
   point the grids at the renamed takes.

Last, after the grids: the synced behavior + 2P video of each newly paired take
and the touched flies' Z-stack projections, from the destination's copy.

The share is scanned and the destination walked once per run.
"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from octacam.plugins.twophoton.settings import TwoPhotonSettings, settings_for
from octacam.plugins.twophoton.takes import (
    current_take_dest,
    is_armed,
    match_record,
    pending_record,
    start_s,
    summary_of,
)
from octacam.process import (
    ProcessContext,
    ProcessSteps,
    deletes_local,
    transfer_root,
)
from octacam.recording_format import CONFIG_SNAPSHOT_FILENAME, recording_info_dir

if TYPE_CHECKING:
    from octacam.plugins.twophoton.matching import TakeInfo, TwoPhotonFolder
    from octacam.plugins.twophoton.nas import NasIndex

# The pairing, copying and destination-walk modules (and numpy) load when a
# step runs, not with the plugin: registering `octacam twophoton` imports this
# package on every `octacam` call.

log = logging.getLogger("octacam")


@dataclass
class _Target:
    """The run's recordings sharing one share and destination."""

    source_root: Path
    dest_root: Path
    settings: TwoPhotonSettings
    folders: list[Path] = field(default_factory=list)

    def days(self) -> set[str]:
        """The days its takes were recorded on."""
        starts = (start_s(summary_of(folder)) for folder in self.folders)
        return {_day(start) for start in starts if start is not None}


def _day(start_time: float) -> str:
    return time.strftime("%y%m%d", time.localtime(start_time))


@dataclass
class _Render:
    """A synced render to make: the take's destination when queued, its start."""

    dest: Path
    start: float | None
    settings: TwoPhotonSettings


def _follow_renames(ctx: ProcessContext, folders: list[Path]) -> None:
    """Point `ctx.dests` at where each of *folders* is on its destination now."""
    for folder in folders:
        dest = ctx.dests.get(folder)
        if dest is not None:
            ctx.dests[folder] = current_take_dest(dest, start_s(summary_of(folder)))


class TwoPhotonSteps(ProcessSteps):
    def __init__(self) -> None:
        self._renders: list[_Render] = []
        # Fly folders this run touched, with their settings (Z-stack renders).
        self._flies: dict[Path, TwoPhotonSettings] = {}
        # The share folders this run paired or filed: another of its targets (a
        # destination dated by day) has a destination without them.
        self._done: set[Path] = set()

    # ------------------------------------------------------------ dests

    def transfer_dest(self, folder: Path, dest: Path) -> Path:
        """An earlier run may have renumbered the take (`RecordingN_*`)."""
        return current_take_dest(dest, start_s(summary_of(folder)))

    # ------------------------------------------------------------ data

    def after_transfer(self, ctx: ProcessContext) -> int:
        from octacam.plugins.twophoton.sweep import one_run_at_a_time

        targets = self._targets(ctx)
        failed = 0
        # A failed sweep (nobody's data) is no reason to keep a recording here.
        keep = ctx.keep = set()
        for target in targets:
            others = [
                t
                for t in targets
                if t is not target and t.source_root == target.source_root
            ]
            theirs = {day for t in others for day in t.days()} - target.days()
            try:
                with one_run_at_a_time(ctx.options.dry_run):
                    failed += self._run_target(target, ctx, theirs)
            except OSError as e:
                log.error(
                    "2P: stopped at %s: %s. The takes left keep their 2P data on the "
                    "share for a later run",
                    target.source_root,
                    e,
                )
                failed += 1
                keep.update(target.folders)
            except Exception:  # a step must never take down the run
                log.exception("2P processing of %s failed", target.source_root)
                failed += 1
                keep.update(target.folders)
        _follow_renames(ctx, [f for t in targets for f in t.folders])
        return failed

    def _targets(self, ctx: ProcessContext) -> list[_Target]:
        targets: dict[tuple[Path, Path, str], _Target] = {}
        for folder in ctx.folders:
            dest = ctx.dests.get(folder)
            transfer = ctx.configs[folder].transfer
            if dest is None or transfer is None or not transfer.directory:
                continue
            snapshot = recording_info_dir(folder) / CONFIG_SNAPSHOT_FILENAME
            settings = settings_for(ctx.configs[folder], snapshot)
            if settings is None or settings.source_root is None:
                continue
            dest_root = transfer_root(folder, transfer)
            key = (settings.source_root, dest_root, settings.model_dump_json())
            target = targets.setdefault(
                key, _Target(settings.source_root, dest_root, settings)
            )
            target.folders.append(folder)
        return list(targets.values())

    def _run_target(
        self, target: _Target, ctx: ProcessContext, other_days: set[str]
    ) -> int:
        """Pair *target*'s takes and sweep the share, but for data of *other_days*:
        another target of this run files that.
        """
        from octacam.plugins.twophoton.copying import CopyMode
        from octacam.plugins.twophoton.matching import discover_twophoton_folders
        from octacam.plugins.twophoton.nas import NasIndex
        from octacam.plugins.twophoton.sweep import fly_names, sweep, waiting_takes

        settings = target.settings
        options = ctx.options
        # Another run, or another target, may have numbered the fly's sessions since.
        _follow_renames(ctx, target.folders)
        deleting = {f: deletes_local(f, options, ctx.configs) for f in target.folders}
        transfer = ctx.configs[target.folders[0]].transfer
        checksum = bool(transfer and transfer.checksum)
        scan = (
            discover_twophoton_folders(target.source_root)
            if target.source_root.is_dir()
            else None
        )
        if scan is None:
            log.warning(
                "2P: the share %s is not reachable \N{EM DASH} no 2P data paired or "
                "copied this run",
                target.source_root,
            )
        index = NasIndex.build(target.dest_root, skip=settings.skip_folders)
        if scan is not None and not options.dry_run:
            index.measure_clock(target.source_root)
        # A take this run does not look at (another session's, or one with other
        # settings) finds its 2P data where it was.
        waiting = waiting_takes(
            target.source_root, processing=target.folders, more=ctx.folders
        )
        failed, claimed, unsure = self._pair(
            target, ctx, scan or [], index, waiting, deleting, checksum
        )
        self._done |= claimed
        mode = CopyMode(
            verify=checksum or any(deleting.values()),
            by_content=any(deleting.values()),
            dry_run=options.dry_run,
            assemble=settings.assemble_tiff_stacks,
        )
        if scan is not None:
            elsewhere = {
                f.path.resolve() for f in scan if _day(f.start_time) in other_days
            }
            swept = sweep(
                target.source_root,
                scan,
                index,
                settings,
                mode,
                claimed_this_run=frozenset(self._done | elsewhere),
                # Again: a take recorded while this run copied has its data there now.
                waiting=waiting_takes(
                    target.source_root, processing=target.folders, more=ctx.folders
                ),
                unsure=unsure,
                delete_sources=any(deleting.values()) and settings.delete_share_data,
            )
            self._done |= swept.filed
            failed += swept.failed
            self._renders += [_Render(d, s, settings) for d, s in swept.renders]

        # A take paired without ThorSync is aligned on the trigger board's clock
        # (its box in ThorImage unticked); its day's other takes, in this run or
        # not, lend their periods to a stopped-early one.
        from octacam.plugins.twophoton.board_sync import write_board_syncs

        takes = sorted(
            {d for f in target.folders if (d := ctx.dests.get(f)) is not None}
            | {r.dest for r in self._renders if r.settings is settings}
        )
        days = {
            target.dest_root / take.relative_to(target.dest_root).parts[0]
            for take in takes
            if take.is_relative_to(target.dest_root)
        }
        no_thorsync = write_board_syncs(
            takes,
            references=[
                t.path
                for t in index.takes
                if any(day in t.path.parents for day in days)
            ],
            dry_run=options.dry_run,
        )
        # Their AirFlow channel is missing too: airflow_control's logged commands.
        if no_thorsync and (log_dir := settings.airflow_log_dir) is not None:
            from octacam.plugins.twophoton.airflow import attach_airflow_commands

            attach_airflow_commands(no_thorsync, log_dir, dry_run=options.dry_run)

        fly_dirs = {dest.parent for f in target.folders if (dest := ctx.dests.get(f))}
        if settings.reconcile_recordings:
            from octacam.plugins.twophoton.reconcile import reconcile_flies

            reconcile_flies(index, fly_dirs, options.dry_run)
            _follow_renames(ctx, target.folders)  # the grids go to the renamed take

        if settings.write_manifest:
            # After the sweep and the reconcile: the takes under their final
            # names, and only what is still on the share.
            from octacam.plugins.twophoton.manifest import rebuild_manifests

            names = fly_names(index) if settings.attribute_unclaimed_to_fly else {}
            remaining = (
                [f for f in scan if options.dry_run or f.path.exists()]
                if scan is not None
                else None
            )
            rebuild_manifests(
                index,
                target.source_root,
                remaining,
                names,
                dry_run=options.dry_run,
                days=days,
            )
        for fly_dir in fly_dirs:
            self._flies.setdefault(fly_dir, settings)
        return failed

    def _pair(
        self,
        target: _Target,
        ctx: ProcessContext,
        scan: list[TwoPhotonFolder],
        index: NasIndex,
        waiting: list[TakeInfo],
        deleting: dict[Path, bool],
        checksum: bool,
    ) -> tuple[int, set[Path], set[Path]]:
        """Pair and copy each armed take's 2P data, noted in *index*. Returns the
        failures, the share folders this run claimed (a dry run writes no record) and
        those that may be an unpaired take's. A share folder that a *waiting* or
        pending take may need is not deleted.
        """
        from octacam.plugins.twophoton.copying import (
            CopyMode,
            Paired,
            SharedSources,
            finish_pairing,
            remove_sources,
            write_pending,
        )
        from octacam.plugins.twophoton.matching import match_takes_to_twophoton_batch
        from octacam.plugins.twophoton.sweep import (
            as_take,
            held_for,
            locally_matched,
            pending_takes,
            still_written,
            waiting_takes,
        )

        settings = target.settings
        takes: dict[Path, TakeInfo] = {}
        for folder in target.folders:
            summary = summary_of(folder)
            if not is_armed(folder, summary):
                continue
            if match_record(folder).get("matched") and pending_record(folder) is None:
                # Paired by an earlier run (a resumed or repeated one): its
                # share folders are gone, so re-pairing would find nothing and
                # mark it pending. Only its render may still be missing.
                dest = ctx.dests.get(folder)
                if dest is not None:
                    self._renders.append(_Render(dest, start_s(summary), settings))
                continue
            take = as_take(folder, summary)
            if take is None:
                log.warning("2P: %s has no start time or duration; not paired", folder)
                continue
            takes[folder] = take
        if not takes:
            return 0, set(), set()
        unsure: set[Path] = set()
        batch = match_takes_to_twophoton_batch(
            list(takes.values()),
            scan,
            settings.match_window_s,
            settings.verify_window_s,
            settings.verify_with_signals,
            [
                *waiting,
                *index.known_takes(without={d for f in takes if (d := ctx.dests[f])}),
            ],
            index.clock_offsets_s(min(take.start_time for take in takes.values())),
            paired=lambda: (
                index.matched_sources(target.source_root)
                | locally_matched(target.source_root)
            ),
            unsure=unsure,
        )
        failed = 0
        claimed: set[Path] = set()
        pending = [p.take for p in pending_takes(target.source_root)]
        others = [*waiting, *(t for t in pending if t.folder not in takes)]
        shared = SharedSources(batch.values(), held_for(others, scan, index))

        def finish(folder: Path, matches: list, paired: Paired | None) -> None:
            """*folder* is done with the share: delete what no take needs any more."""
            wanted = deleting[folder] and settings.delete_share_data
            done = shared.finish(
                matches, paired if wanted and not ctx.options.dry_run else None
            )
            if not done:
                return
            # Copying took a while: a take recorded since may need an episode too.
            now = waiting_takes(
                target.source_root, processing=target.folders, more=ctx.folders
            )
            for path in held_for(now, [m.folder for m in matches], index):
                done.pop(path, None)
            remove_sources(done, target.source_root)

        for folder, matches in batch.items():
            dest = ctx.dests[folder]
            assert dest is not None
            mode = CopyMode(
                verify=checksum or deleting[folder],
                by_content=deleting[folder],
                dry_run=ctx.options.dry_run,
                assemble=settings.assemble_tiff_stacks,
            )
            for m in matches:
                if m.ambiguous:
                    log.warning(
                        "2P: more than one %s folder fits %s \N{EM DASH} took the "
                        "closest (%s, %.1f s off)",
                        m.folder.kind,
                        folder,
                        m.folder.path,
                        m.gap_s,
                    )
            claimed.update(m.folder.path.resolve() for m in matches)
            writing = still_written(matches, settings.settle_s)
            if not matches or writing:
                # Never half a pair: the settled ThorSync folder alone, while
                # ThorImage still writes its TIFFs, lost the rest for good.
                if writing:
                    log.info(
                        "2P: %s still being written for %s \N{EM DASH} the take "
                        "waits for a later run",
                        ", ".join(m.folder.path.name for m in writing),
                        folder,
                    )
                else:
                    log.info("2P: no 2P data found for %s (yet)", folder)
                if not ctx.options.dry_run:
                    write_pending(folder, takes[folder], dest, target.source_root, mode)
                finish(folder, matches, None)
                continue
            if not any(m.folder.kind == "sync" for m in matches):
                episodes = [f for f in scan if f.kind == "sync"]
                ran = held_for([takes[folder]], episodes, index)
                log.warning(
                    "2P: no ThorSync recording for %s (ThorImage %s) \N{EM DASH} "
                    "%s No AirFlow; paired by time and aligned on the trigger board's "
                    "clock instead",
                    folder,
                    ", ".join(m.folder.path.name for m in matches),
                    f"{', '.join(p.name for p in ran)} ran then, but has no "
                    "capture with as many camera pulses as the take has frames."
                    if ran
                    else "was ThorSync ticked in ThorImage?",
                )
            paired = finish_pairing(folder, dest, matches, target.source_root, mode)
            failed += paired.failed
            if not paired.complete and not ctx.options.dry_run:
                # Pending again: a later run finishes the copy, and the delete
                # after transfer keeps the local folder (its note is not at the
                # destination) until then.
                write_pending(folder, takes[folder], dest, target.source_root, mode)
                if ctx.keep is not None:
                    ctx.keep.add(folder)
            index.refresh_take(dest)
            if paired.complete:
                self._renders.append(
                    _Render(dest, start_s(summary_of(folder)), settings)
                )
            finish(folder, matches, paired)
        return failed, claimed, unsure

    # ------------------------------------------------------------ renders

    def render(self, ctx: ProcessContext) -> int:
        if ctx.options.dry_run:
            return 0
        from octacam.plugins.twophoton.mip import find_zstacks, render_zstack_mips
        from octacam.plugins.twophoton.mip import options_from_config as mip_options
        from octacam.plugins.twophoton.render import (
            options_from_config,
            render_synced_video,
        )

        # Each job renders one output: a take's synced video, a Z-stack's MIPs.
        jobs: list[tuple[Path, Callable[[], object]]] = []
        for item in self._renders:
            synced = options_from_config(item.settings)
            if synced is not None:
                take = current_take_dest(item.dest, item.start)
                jobs.append(
                    (take, functools.partial(render_synced_video, take, synced))
                )
        for fly_dir, settings in self._flies.items():
            mips = mip_options(settings)
            if mips is not None and fly_dir.is_dir():
                jobs += [
                    (z, functools.partial(render_zstack_mips, z, mips))
                    for z in find_zstacks(fly_dir)
                ]
        if not jobs:
            return 0
        from octacam import process_jobs

        reporter = ctx.reporter
        reporter.begin_phase("render", len(jobs))
        failed = 0
        for i, (path, job) in enumerate(jobs, 1):
            process_jobs.pause_gate(
                reporter, unit="render", ignore_capture=ctx.options.ignore_capture
            )
            reporter.item_started(i, len(jobs), path)
            try:
                job()
            except Exception:
                log.exception("2P render of %s failed", path)
                failed += 1
            reporter.item_done()
        return failed
