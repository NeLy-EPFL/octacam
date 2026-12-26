"""The post-recording pipeline behind `octacam process`: transcode each
recording's videos, build its grids, transfer it.

Every step reads the recording's own config snapshot and skips work already
done, so a re-run resumes where the last one stopped. An output older than its
source, or than its take, is not done work (`is_stale`, `_left_over`).

A folder is not this run's alone: a take being recorded into it is left out
(`recording_format.being_recorded`), and one recorded into again meanwhile
(`Batch.recorded_again`) is neither transferred nor deleted.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from octacam import process_jobs, session_cache
from octacam.config import (
    ConfigError,
    OctacamConfig,
    TransferConfig,
    find_config_file,
    is_beneath,
    load_config_dir,
    resolve_dir_template,
)
from octacam.ffmpeg import find_ffmpeg, quiet_argv, video_frames
from octacam.files import atomic_write_text, file_stamp, is_partial
from octacam.grid import build_grid_video
from octacam.recording_format import (
    CAPTURE_SUFFIXES,
    DAMAGED_CAPTURES_FILENAME,
    RECORDING_SUMMARY_FILENAME,
    being_recorded,
    find_recordings,
    is_provisional,
    is_recording_dir,
    read_summary,
    recording_folder,
    recording_info_dir,
    recording_summary_path,
    start_time_ns,
    video_frame_count,
    walk_folders,
)
from octacam.transcode import (
    DamagedCapture,
    keeps_frame_count,
    kill_encodes,
    transcode_file,
)
from octacam.transfer import file_digest, transfer_folder

if TYPE_CHECKING:
    from octacam.cli.process import FileProgressBar
    from octacam.process_jobs import NullReporter

log = logging.getLogger("octacam")


@dataclass(frozen=True)
class ProcessOptions:
    """One run's choices, as `octacam process` takes them."""

    transcode: bool = True
    grid: bool = True
    transfer: bool = True
    force: bool = False  # redo transcodes and grids that exist
    recursive: bool = False
    delete_source: bool = False
    dry_run: bool = False
    ignore_capture: bool = False
    config_dir: Path | None = None  # for a recording with no config snapshot
    raw_output: bool = False  # stream ffmpeg's own output, not a progress bar
    # Remove each local recording once it is verified at its destination
    # (None: its config's `[transfer].delete_after_transfer`).
    delete_after_transfer: bool | None = None

    def argv(self, folders: list[Path]) -> list[str]:
        """The `process` arguments that rerun these options on *folders*, for
        a detached job: every path absolute (the child runs from $HOME), and
        ffmpeg's raw output left out so the job's log stays line-oriented.
        """
        flags = {
            "--no-transcode": not self.transcode,
            "--no-grid": not self.grid,
            "--no-transfer": not self.transfer,
            "--force": self.force,
            "--recursive": self.recursive,
            "--delete-source": self.delete_source,
            "--dry-run": self.dry_run,
            "--ignore-capture": self.ignore_capture,
        }
        argv = [flag for flag, on in flags.items() if on]
        if self.delete_after_transfer is not None:
            argv.append(
                "--delete-after-transfer"
                if self.delete_after_transfer
                else "--no-delete-after-transfer"
            )
        if self.config_dir is not None:
            argv += ["--config", str(self.config_dir.resolve())]
        return argv + [str(Path(f).resolve()) for f in folders]


@dataclass
class ProcessContext:
    """What a plugin's processing steps get: this run's recordings that enable
    the plugin, where each was transferred (None: not transferred), each one's
    config, the run's options and its reporter (phases, pause gate).
    """

    folders: list[Path]
    dests: dict[Path, Path | None]
    configs: dict[Path, OctacamConfig]
    options: ProcessOptions
    reporter: NullReporter
    # Those of *folders* whose local copy a failed step needs: all, unless it says so.
    keep: set[Path] | None = None


class ProcessSteps:
    """A plugin's post-processing (`Plugin.process_steps`), every step a no-op
    by default. `after_transfer` runs once the recordings' own data is on its
    destination and before the grids: the plugin's data steps (e.g. pairing and
    copying its own acquisition data), so the data is usable early; a step that
    moves a transferred recording updates `ctx.dests`, where the grids then go.
    `render` runs last, after the grids: slow presentation outputs. Each
    returns how many files failed; neither should raise.
    """

    def transfer_dest(self, folder: Path, dest: Path) -> Path:
        """Where *folder* goes instead of *dest*: the folder an earlier run's
        steps moved its copy to, so a re-run does not create a second one.
        """
        return dest

    def after_transfer(self, ctx: ProcessContext) -> int:
        return 0

    def render(self, ctx: ProcessContext) -> int:
        return 0


@dataclass
class TranscodeJob:
    """One source file to transcode. A `.raw` stream carries no geometry, so
    the summary supplies it; encoded inputs leave these None. *cut_short*: octacam
    or the capture's writer died, so it ends early and its frames are uncounted.
    """

    input_path: Path
    frames: int | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    pixel_format: str = "Mono8"
    cut_short: bool = False


@dataclass
class Batch:
    """One run's recordings, and what its steps did with them."""

    # The recordings whose config loads; each one's start when the run began.
    configs: dict[Path, OctacamConfig] = field(default_factory=dict)
    starts: dict[Path, int | None] = field(default_factory=dict)
    # Each folder's outputs; on a dry run also the planned ones.
    outputs: dict[Path, list[Path]] = field(default_factory=dict)
    # Outputs left from an earlier take or to be redone: their bytes are still the
    # old ones, so a dry run's grid preview plans around them.
    rewritten: set[Path] = field(default_factory=set)
    # Each folder's files that are at its destination (content-verified when the
    # folder is to be deleted), with their stamp from before the copy.
    verified: dict[Path, dict[Path, tuple[int, int] | None]] = field(
        default_factory=dict
    )
    completed: int = 0
    # What failed, in the exit message's words, and how often.
    failures: Counter[str] = field(default_factory=Counter)
    # The captures whose `.mp4` is known to hold every frame: made from it by this
    # run, or counted (`check_video`). Only these may go with their folder.
    whole: set[Path] = field(default_factory=set)
    # Why a folder's local copy stays, whatever the options say.
    keep: dict[Path, str] = field(default_factory=dict)
    replaced: set[Path] = field(default_factory=set)

    def open(self, folders: Iterable[Path], fallback: Path | None) -> None:
        """Take in *folders*, each with its config (`config_for_recording`). One
        whose config does not load is left out, as a failure: on defaults it
        would be encoded and sent to the wrong place.
        """
        for folder in dict.fromkeys(folders):
            try:
                self.configs[folder] = config_for_recording(folder, fallback)
            except (ConfigError, OSError) as e:
                log.error("Skipping %s: its config cannot be read (%s)", folder, e)
                self.fail(folder, "recording(s) with an unreadable config", str(e))
                continue
            summary = _summary_or_empty(folder)
            self.starts[folder] = start_time_ns(summary)
            if any(_cut_short(summary, e) for e in summary.get("cameras") or []):
                self.keep[folder] = (
                    "a capture was cut short (check the transcoded videos, then "
                    "delete it by hand)"
                )

    def fail(self, folder: Path, what: str, reason: str, count: int = 1) -> None:
        """Count *count* failures as *what* and keep *folder*'s local copy."""
        self.failures[what] += count
        self.keep.setdefault(folder, reason)

    def note_missing(self, captures: list[Path]) -> None:
        for capture in dict.fromkeys(captures):
            self.fail(capture.parent, "video(s) missing", f"{capture.name} is missing")

    def check_video(self, job: TranscodeJob, video: Path) -> None:
        """Whether *video*, not made by this run, holds every frame of *job*'s
        capture: an older octacam, or a conversion by hand, may have lost some. It is
        used either way, but one that lacks some is a failure and what is local stays.
        """
        folder = job.input_path.parent
        if job.cut_short:
            return  # its folder stays anyway, and how many there are is not known
        capture = job.input_path
        if capture.name in _damaged_captures(folder):
            # A conversion by hand repeats frames for those it cannot read. Without
            # the capture, whoever deleted it was content with the video.
            if capture.exists():
                self.keep.setdefault(
                    folder,
                    f"{capture.name} is damaged (check {video.name}, then delete "
                    f"{capture.name} by hand)",
                )
            return
        if not keeps_frame_count(self.configs[folder].transcode.ffmpeg_params):
            self.whole.add(job.input_path)
            return
        if job.frames is None:
            return
        count = video_frames(video)
        if count == job.frames:
            self.whole.add(job.input_path)
        elif count is None:
            self.keep.setdefault(folder, f"the frames of {video.name} are not known")
            log.warning(
                "Could not count the frames of %s (is ffprobe installed?)", video
            )
        else:
            self.fail(
                folder,
                "video(s) that lack frames",
                f"{video.name} has {count} of the take's {job.frames} frames",
            )
            log.error(
                "%s has %d of the take's %d frames.%s",
                video,
                count,
                job.frames,
                " Its capture is kept: --force transcodes it again"
                if job.input_path.exists()
                else "",
            )

    def recorded_again(self, folder: Path) -> bool:
        """Whether another take went into *folder* since the run began (a failure,
        reported once): its files are no longer the ones this run read.
        """
        if folder in self.replaced:
            return True
        if (
            not being_recorded(folder)
            and start_time_ns(_summary_or_empty(folder)) == self.starts[folder]
        ):
            return False
        self.replaced.add(folder)
        self.fail(
            folder, "recording(s) replaced by a new take", "a new take was recorded"
        )
        log.error(
            "A new take was recorded into %s during this run: its files are left "
            "alone. Process it again",
            folder,
        )
        return True


def run(
    folders: list[Path],
    options: ProcessOptions,
    reporter: NullReporter,
    bar: Callable[[int], FileProgressBar] | None = None,
) -> None:
    """Process *folders*: recordings, their parents with `recursive`, or
    video files. *bar* makes a phase's progress bar over n files (None: none).

    Exits (SystemExit) counting what failed, or when there is no recording to
    process. A Ctrl-C during the transcodes ends the batch once the running encodes
    are discarded, and re-raises KeyboardInterrupt without grids or transfers.
    """
    with (
        contextlib.nullcontext()
        if options.dry_run
        else process_jobs.encodes_held(reporter, options.ignore_capture)
    ):
        _run(folders, options, reporter, bar)


def _run(
    folders: list[Path],
    options: ProcessOptions,
    reporter: NullReporter,
    bar: Callable[[int], FileProgressBar] | None,
) -> None:
    batch = Batch()
    if options.transcode:
        jobs = transcode_jobs(folders, options.recursive, missing := [])
        batch.note_missing(missing)
        named = [recording_folder(f) for f in folders]
        if not options.recursive:
            sources = {job.input_path.parent.resolve() for job in jobs}
            _hint_recursive(
                [f for f in named if f.is_dir() and f.resolve() not in sources],
                exit_=not jobs,
            )
        if not jobs:
            nothing = "No videos to transcode in: " + ", ".join(map(str, folders))
            named = [f if f.is_dir() else f.parent for f in named]
            recordings = find_recordings(named, options.recursive)
            if all(being_recorded(folder) for folder in recordings):
                sys.exit(nothing)
            log.warning("%s", nothing)
        batch.open((job.input_path.parent for job in jobs), options.config_dir)
        jobs = [job for job in jobs if job.input_path.parent in batch.configs]
        if jobs:
            try:
                transcode_videos(jobs, options, batch, reporter, bar)
            except KeyboardInterrupt:
                log.warning(
                    "Interrupted \N{EM DASH} stopped after %d file(s); the "
                    "transcodes in progress were discarded.",
                    batch.completed,
                )
                raise
    else:
        found = find_recording_dirs(folders, options.recursive)
        if not found:
            sys.exit("No recordings in: " + ", ".join(map(str, folders)))
        batch.open(found, options.config_dir)
        for folder in batch.configs:
            batch.outputs[folder] = _finished_videos(folder, options, batch)

    # The data first, the presentation outputs last: transfer the videos and
    # metadata, run the plugins' data steps, then build and transfer the grids
    # (hours for a full day) and run the plugins' renders.
    if (options.grid or options.transfer) and batch.outputs:
        configs = {folder: batch.configs[folder] for folder in batch.outputs}
        steps = _plugin_steps(configs)

        def resolve_dest(folder: Path, dest: Path) -> Path:
            for plugin_steps, plugin_folders in steps:
                if folder in plugin_folders:
                    dest = plugin_steps.transfer_dest(folder, dest)
            return dest

        dests: dict[Path, Path | None] = {}
        if options.transfer:
            dests = transfer_outputs(
                batch.outputs,
                {},
                options,
                batch,
                reporter,
                bar,
                resolve_dest=resolve_dest,
            )
        for plugin_steps, plugin_folders in steps:
            ctx = ProcessContext(plugin_folders, dests, configs, options, reporter)
            failed = plugin_steps.after_transfer(ctx)
            batch.failures[_NOT_TRANSFERRED] += failed
            keep = plugin_folders if ctx.keep is None else ctx.keep
            for folder in keep if failed else ():
                batch.keep.setdefault(folder, f"{failed} {_NOT_TRANSFERRED}")
        grids: dict[Path, list[Path]] = {}
        if options.grid:
            grids, unbuilt = build_grids(
                {f: v for f, v in batch.outputs.items() if not batch.recorded_again(f)},
                batch.rewritten,
                options,
                configs,
                reporter,
                bar,
            )
            for folder, count in unbuilt.items():
                batch.fail(folder, "grid(s) failed", "a grid was not built", count)
        if options.transfer and any(grids.values()):
            transfer_outputs(
                {folder: [] for folder in grids},
                grids,
                options,
                batch,
                reporter,
                bar,
                metadata=False,
                label="Transfer (grids)",
                dests=dests,  # as the plugins' steps left them
            )
        if options.transfer:
            # After the grids, which are built from the local videos.
            delete_transferred(dests, options, batch)
        for plugin_steps, plugin_folders in steps:
            batch.failures[_NOT_TRANSFERRED] += plugin_steps.render(
                ProcessContext(plugin_folders, dests, configs, options, reporter)
            )

    problems = [f"{count} {what}" for what, count in batch.failures.items() if count]
    if problems:
        sys.exit("; ".join(problems))


def _damaged_captures(folder: Path) -> list[str]:
    """The captures in *folder* that an earlier run could not read to the end."""
    try:
        text = (recording_info_dir(folder) / DAMAGED_CAPTURES_FILENAME).read_text()
    except OSError:
        return []
    return text.splitlines()


def _note_damaged(capture: Path, damaged: bool) -> None:
    """Note in its folder that *capture* is *damaged*, or not any more."""
    names = _damaged_captures(capture.parent)
    if (capture.name in names) == damaged:
        return
    names = [n for n in names if n != capture.name] + [capture.name] * damaged
    path = recording_info_dir(capture.parent) / DAMAGED_CAPTURES_FILENAME
    try:
        if names:
            atomic_write_text(path, "\n".join(names) + "\n")
        else:
            path.unlink()
    except OSError as e:
        log.warning("Could not note in %s that %s is damaged: %s", path, capture, e)


# As the exit message counts them.
_NOT_TRANSCODED = "file(s) failed to transcode"
_NOT_TRANSFERRED = "file(s) failed to transfer"


def _finished_videos(folder: Path, options: ProcessOptions, batch: Batch) -> list[Path]:
    """The `.mp4`s in *folder*, minus orphaned partials from a hard kill. One left
    from an earlier take (`_left_over`) is refused as a failure, but a grid the
    grid step redoes, and those whose capture is gone (`_finished_output`).
    """
    jobs = transcode_jobs([folder], False, missing := [])
    batch.note_missing(missing)
    by_video = {job.input_path.with_suffix(".mp4"): job for job in reversed(jobs)}
    grids = {v.name for v in batch.configs[folder].visualization}
    videos = []
    for path in sorted(folder.glob("*.mp4")):
        if is_partial(path):
            continue
        job = by_video.get(path)
        if not _left_over(path, batch.starts[folder]) or (
            job is not None and not job.input_path.exists()
        ):
            videos.append(path)
            if job is not None:
                batch.check_video(job, path)
        elif options.grid and path.name in grids:
            batch.rewritten.add(path)
        else:
            log.error(
                "Not using %s: it is older than the take in this folder. %s",
                path,
                "Run without --no-transcode to redo it"
                if any(path.with_suffix(s).exists() for s in CAPTURE_SUFFIXES)
                else "Nothing here can redo it: look at it before you delete it "
                "(this computer's clock may have been wrong)",
            )
            batch.fail(
                folder,
                "video(s) of an earlier take refused",
                f"{path.name} is from an earlier take",
            )
    return videos


def transcode_videos(
    jobs: list[TranscodeJob],
    options: ProcessOptions,
    batch: Batch,
    reporter: NullReporter,
    bar: Callable[[int], FileProgressBar] | None,
) -> None:
    """Transcode each job to an `.mp4` beside it (on stdout, one per line),
    recording the outputs in *batch*. A file that fails is counted, not fatal.

    Up to `[transcode].jobs` encodes run at once, each on its own thread. All
    else (the pause gate, the counts, every deletion) stays on this one. No encode
    begins during a pause; `process_jobs.encodes_held` stops those that run.
    """
    skipped = planned = 0
    outputs: dict[int, Path] = {}  # by job: encodes end in any order
    running: dict[Future[Path], int] = {}  # to its job
    progress = bar(len(jobs)) if bar else None
    reporter.begin_phase("transcode", len(jobs))

    def collect(timeout: float | None = None) -> None:
        """Wait for an encode to end, and book every one that has."""
        for future in wait(running, timeout, FIRST_COMPLETED).done:
            index = running.pop(future)
            job = jobs[index - 1]
            source = job.input_path
            if progress is not None:
                progress.done(index)
            reporter.item_done(index)
            try:
                outputs[index] = future.result()
            except Exception as e:  # one bad file must not abort the batch
                batch.fail(source.parent, _NOT_TRANSCODED, "a file did not transcode")
                log.error("Failed to transcode %s: %s", source, e)
                if isinstance(e, DamagedCapture):
                    _note_damaged(source, True)
                continue
            _note_damaged(source, False)
            print(outputs[index], flush=True)
            batch.completed += 1
            batch.whole.add(source)
            if options.delete_source and not batch.recorded_again(source.parent):
                _delete_source(job)

    with (
        # A dry run encodes nothing: no transcode-active marker.
        contextlib.nullcontext()
        if options.dry_run
        else session_cache.mark_transcode_active(f"{len(jobs)} file(s)"),
        progress or contextlib.nullcontext(),
        ThreadPoolExecutor(len(jobs), thread_name_prefix="transcode") as pool,
    ):
        try:
            for index, job in enumerate(jobs, 1):
                source = job.input_path
                folder = source.parent
                output = source.with_suffix(".mp4")
                transcode = batch.configs[folder].transcode
                if not options.dry_run:  # a dry run (often mid-session) never waits
                    # ffmpeg's own output would mix with another's.
                    limit = 1 if options.raw_output else transcode.jobs
                    while running and (
                        len(running) >= limit
                        # A .raw beside a .mkv of the same name: the first one counts.
                        or any(
                            jobs[i - 1].input_path.with_suffix(".mp4") == output
                            for i in running.values()
                        )
                        or process_jobs.pause_reasons(reporter, options.ignore_capture)
                    ):
                        collect(timeout=1.0)
                    process_jobs.pause_gate(
                        reporter, unit="file", ignore_capture=options.ignore_capture
                    )
                reporter.item_started(index, len(jobs), source)
                stale = output.exists() and is_stale(output, source)
                if stale:
                    log.warning(
                        "%s is older than %s \N{EM DASH} it is left over from an "
                        "earlier recording in this folder; re-transcoding",
                        output.name,
                        source.name,
                    )
                    batch.rewritten.add(output)
                redo = options.force and source.exists()
                if output.resolve() == source.resolve():
                    log.warning("Skipping %s: already in target format (mp4)", source)
                elif output.exists() and not redo and not stale:
                    skipped += 1
                    batch.check_video(job, output)
                elif options.dry_run:
                    log.info(
                        "[dry-run] transcode: %s \N{RIGHTWARDS ARROW} %s",
                        source,
                        output.name,
                    )
                    if options.delete_source and not job.cut_short:
                        log.info("[dry-run] would delete source: %s", source)
                    planned += 1
                    batch.rewritten.add(output)
                    batch.whole.add(source)
                elif batch.recorded_again(folder):
                    reporter.item_done(index)
                    continue
                else:
                    encode = pool.submit(
                        transcode_file,
                        source,
                        output,
                        ffmpeg_params=transcode.ffmpeg_params,
                        width=job.width,
                        height=job.height,
                        fps=job.fps,
                        pixel_format=job.pixel_format,
                        frames=job.frames,
                        cut_short=job.cut_short,
                        on_progress=progress.file(index, source)
                        if progress
                        else reporter.transcode_progress(index, len(jobs)),
                        raw_output=options.raw_output,
                    )
                    running[encode] = index
                    continue
                outputs[index] = output
                reporter.item_done(index)
            while running:
                collect()
        except BaseException:
            # Kill until the pool is empty: *running* may lack the newest encode, and
            # one may be about to start its ffmpeg. Each drops its partial output.
            ending = threading.Thread(
                target=pool.shutdown, kwargs={"cancel_futures": True}
            )
            ending.start()
            while ending.is_alive():
                kill_encodes()
                ending.join(0.2)
            raise
    for _, output in sorted(outputs.items()):
        batch.outputs.setdefault(output.parent, []).append(output)
    if options.dry_run:
        log.info(
            "[dry-run] Transcode: %d to transcode, %d already done", planned, skipped
        )
    else:
        log.info(
            "Transcode: %d done, %d skipped, %d failed%s",
            batch.completed,
            skipped,
            batch.failures[_NOT_TRANSCODED],
            " (use --force to re-transcode existing)"
            if skipped and not options.force
            else "",
        )


def build_grids(
    outputs: dict[Path, list[Path]],
    rewritten: set[Path],
    options: ProcessOptions,
    configs: dict[Path, OctacamConfig],
    reporter: NullReporter,
    bar: Callable[[int], FileProgressBar] | None = None,
) -> tuple[dict[Path, list[Path]], dict[Path, int]]:
    """Build each folder's `[[visualization]]` grids from its *outputs*;
    return the grid files (built, present or planned) to transfer, and how many
    of each folder's failed. One that shows none of the folder's cameras is not a
    failure.

    On a dry run *outputs* may name videos the transcode step only planned, and
    *rewritten* those it will rewrite: a grid of either is listed as work to do
    instead of being probed.
    """
    targets = [folder for folder in outputs if configs[folder].visualization]
    if not targets:
        log.info(
            "Grid: no [[visualization]] entry in the config \N{EM DASH} skipping grid "
            "generation (add one to the rig config to build a composite)"
        )
        return {}, {}
    grids: dict[Path, list[Path]] = {}
    failed: dict[Path, int] = {}
    skipped = todo = 0
    progress = bar(len(targets)) if bar else None
    reporter.begin_phase("grid", len(targets))
    with progress or contextlib.nullcontext():
        for i, folder in enumerate(targets, 1):
            if not options.dry_run:
                process_jobs.pause_gate(
                    reporter, unit="folder", ignore_capture=options.ignore_capture
                )
            reporter.item_started(i, len(targets), folder)
            cfg = configs[folder]
            planned = (
                [p for p in outputs[folder] if not p.exists() or p in rewritten]
                if options.dry_run
                else []
            )
            # A grid is never an input, not even of another grid: under
            # --no-transcode the outputs are every *.mp4, and two grids would
            # mark each other stale and rebuild on every run.
            grid_paths = {folder / v.name for v in cfg.visualization}
            inputs = [p for p in outputs[folder] if p.exists() and p not in grid_paths]
            built: list[Path] = []
            for visualization in cfg.visualization:
                out_path = folder / visualization.name
                stale = out_path.exists() and any(is_stale(out_path, p) for p in inputs)
                if stale:
                    log.warning(
                        "%s is older than the videos it composites \N{EM DASH} "
                        "rebuilding",
                        out_path.name,
                    )
                if out_path.exists() and not options.force and not stale:
                    # Built atomically, so a present grid is complete.
                    skipped += 1
                    built.append(out_path)
                    continue
                cells = {cell for row in visualization.layout for cell in row if cell}
                waiting = [p.name for p in planned if p.stem in cells]
                if waiting:
                    log.info(
                        "[dry-run] grid: %s (waits for: %s)",
                        out_path,
                        ", ".join(waiting),
                    )
                    todo += 1
                    built.append(out_path)
                    continue
                out = build_grid_video(
                    folder,
                    layout=visualization.layout,
                    output=out_path,
                    ffmpeg_params=visualization.ffmpeg_params
                    or cfg.transcode.ffmpeg_params,
                    dry_run=options.dry_run,
                    max_width=visualization.max_width,
                    # A detached job has no bar: report the encode's own
                    # progress, so the GUI can say how long is left.
                    on_progress=progress.file(i, folder, "grid: ")
                    if progress
                    else reporter.transcode_progress(i, len(targets)),
                )
                if out is not None:
                    todo += 1
                    built.append(out)
                elif any(p.stem in cells for p in inputs):
                    failed[folder] = failed.get(folder, 0) + 1
            grids[folder] = built
            if progress is not None:
                progress.done(i)
            reporter.item_done()
    if options.dry_run:
        log.info("[dry-run] Grid: %d to build, %d already exist", todo, skipped)
    elif skipped:
        log.info(
            "Grid: %d already exist \N{EM DASH} skipping (use --force to rebuild)",
            skipped,
        )
    return grids, failed


def _plugin_steps(
    configs: dict[Path, OctacamConfig],
) -> list[tuple[ProcessSteps, list[Path]]]:
    """Each enabled plugin's processing steps (`Plugin.process_steps`), with
    the recordings whose config enables it. A plugin that can't be imported is
    warned about and skipped: processing never needs its hardware.
    """
    from octacam.plugins import _ALIASES, plugin_class

    by_name: dict[str, list[Path]] = {}
    for folder, cfg in configs.items():
        for entry in cfg.plugins:
            name = _ALIASES.get(entry.name, entry.name)
            by_name.setdefault(name, [])
            if folder not in by_name[name]:
                by_name[name].append(folder)
    steps: list[tuple[ProcessSteps, list[Path]]] = []
    for name, folders in by_name.items():
        try:
            cls = plugin_class(name).process_steps
        except Exception as e:  # an unknown or unimportable plugin
            log.warning("Plugin %r: no processing steps (%s)", name, e)
            continue
        if cls is not None:
            steps.append((cls(), folders))
    return steps


def transfer_root(folder: Path, transfer: TransferConfig) -> Path:
    """The `[transfer].directory` *folder* goes under, its date codes expanded at
    the take's start: a take processed the next day still goes to its own day.
    """
    start = start_time_ns(_summary_or_empty(folder))
    when = time.localtime(start / 1e9) if start is not None else None
    return Path(resolve_dir_template(transfer.directory, when))


def transfer_outputs(
    outputs: dict[Path, list[Path]],
    grids: dict[Path, list[Path]],
    options: ProcessOptions,
    batch: Batch,
    reporter: NullReporter,
    bar: Callable[[int], FileProgressBar] | None = None,
    *,
    metadata: bool = True,
    label: str = "Transfer",
    dests: dict[Path, Path | None] | None = None,
    resolve_dest: Callable[[Path, Path], Path] | None = None,
) -> dict[Path, Path | None]:
    """Copy each folder's outputs, grids and (with *metadata*) metadata to its
    `[transfer]` destination, under its summary's `relative_directory`; return
    each folder's destination (None: not transferred), and note in *batch* what
    failed and what is there. *dests* gives the destinations instead (an earlier
    pass's); *resolve_dest* may move a computed one (`ProcessSteps.transfer_dest`).
    *label* names the pass in its log line. A folder to be deleted afterwards
    (`deletes_local`) is content-verified, already-present files included.

    A destination that holds a different recording (a take name reused, see
    `_other_recording`) is never written over: the folder counts as failed and is
    not transferred.
    """
    copied = skipped = failed = 0
    given = dests
    result_dests: dict[Path, Path | None] = {}
    progress = bar(0) if bar else None
    reporter.begin_phase("transfer", len(outputs))
    with progress or contextlib.nullcontext():
        on_bar = progress.transfer_callback() if progress else None
        for i, (folder, files) in enumerate(outputs.items(), 1):
            if not options.dry_run:
                process_jobs.pause_gate(
                    reporter, unit="folder", ignore_capture=options.ignore_capture
                )
            reporter.item_started(i, len(outputs), folder)
            transfer = batch.configs[folder].transfer
            dest = given.get(folder) if given is not None else None
            result_dests[folder] = None
            if transfer is None or not transfer.directory:
                log.warning(
                    "No [transfer].directory resolvable for %s; skipping transfer",
                    folder,
                )
            elif (given is None or dest is not None) and not (
                batch.recorded_again(folder)
            ):
                if dest is None:
                    relative = _summary_or_empty(folder).get("relative_directory")
                    if not relative or not is_beneath(relative):
                        relative = folder.name
                    dest = transfer_root(folder, transfer) / relative
                    if resolve_dest is not None:
                        dest = resolve_dest(folder, dest)
                # An earlier pass's destination was checked then.
                other = _other_recording(folder, dest, files, given is None)
                if other is not None:
                    log.error(
                        "Not transferring %s: %s already holds a different "
                        "recording (%s); move one of them, then re-run",
                        folder,
                        dest,
                        other,
                    )
                    failed += 1
                    batch.fail(
                        folder, _NOT_TRANSFERRED, f"{dest} holds another recording"
                    )
                    reporter.item_done()
                    continue
                result_dests[folder] = dest
                deleting = deletes_local(folder, options, batch.configs)
                stamps = {p: file_stamp(p) for p in folder.rglob("*")}
                result = transfer_folder(
                    folder,
                    dest,
                    files_only=files + grids.get(folder, []),
                    dry_run=options.dry_run,
                    verify=transfer.checksum or deleting,
                    on_progress=on_bar or reporter.transfer_progress(i, len(outputs)),
                    metadata=metadata,
                    by_content=deleting,
                )
                copied += len(result.copied)
                skipped += len(result.skipped)
                failed += len(result.failed)
                if result.failed:
                    count = len(result.failed)
                    batch.fail(
                        folder, _NOT_TRANSFERRED, f"{count} {_NOT_TRANSFERRED}", count
                    )
                # A result names each file by its path relative to the folder
                # (`transfer._target`).
                there = [folder / name for name in result.copied + result.skipped]
                batch.verified.setdefault(folder, {}).update(
                    (path, stamps.get(path)) for path in there
                )
            reporter.item_done()
    if options.dry_run:
        log.info(
            "[dry-run] %s: %d to copy, %d already up to date", label, copied, skipped
        )
    else:
        log.info("%s: %d copied, %d skipped, %d failed", label, copied, skipped, failed)
        if failed:
            log.error("%d %s", failed, _NOT_TRANSFERRED)
    return result_dests


def deletes_local(
    folder: Path, options: ProcessOptions, configs: dict[Path, OctacamConfig]
) -> bool:
    """Whether this run removes *folder* once it is on its destination: the
    `--delete-after-transfer` flag, else its config's setting.
    """
    if options.delete_after_transfer is not None:
        return options.delete_after_transfer
    transfer = configs[folder].transfer
    return bool(transfer and transfer.delete_after_transfer)


def delete_transferred(
    dests: dict[Path, Path | None], options: ProcessOptions, batch: Batch
) -> None:
    """Remove each local recording `deletes_local` names once every file in
    it is accounted for at its destination (`unaccounted_files`), and nothing
    speaks against it (`Batch.keep`: a failure, a capture cut short, a new take).
    A destination that is the folder itself (or inside it, or around it) is never
    trusted. A dry run lists what it would remove.
    """
    for folder, dest in dests.items():
        if dest is None or not deletes_local(folder, options, batch.configs):
            continue
        if _overlapping(folder, dest):
            reason = f"the destination {dest} is the recording itself"
        elif batch.recorded_again(folder) or folder in batch.keep:
            reason = batch.keep[folder]
        elif missing := unaccounted_files(
            folder,
            dest,
            batch.verified.get(folder, {}),
            batch.whole,
            options.dry_run,
        ):
            shown = ", ".join(p.as_posix() for p in missing[:5])
            more = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
            reason = f"{len(missing)} file(s) are not known to be at {dest}: "
            reason += shown + more
        elif batch.recorded_again(folder):  # comparing the rest can take a while
            reason = batch.keep[folder]
        else:
            reason = None
        if reason is not None:
            log.warning("Keeping local %s: %s", folder, reason)
        elif options.dry_run:
            log.info("[dry-run] would remove local %s (verified at %s)", folder, dest)
        else:
            if _same_disk(folder, dest):
                log.warning(
                    "%s is on the same disk as the recording: if it should be on a "
                    "server, its share is not mounted",
                    dest,
                )
            try:
                shutil.rmtree(folder)
            except OSError as e:
                batch.failures["local recording(s) not removed"] += 1
                log.error("Could not remove local %s: %s", folder, e)
            else:
                log.info("Removed local %s (verified at %s)", folder, dest)


def unaccounted_files(
    folder: Path,
    dest: Path,
    verified: dict[Path, tuple[int, int] | None],
    whole: set[Path],
    dry_run: bool = False,
) -> list[Path]:
    """The files of *folder* (relative to it) a delete would lose. Accounted for
    are those verified at *dest* by this run's transfer (*verified*, each with its
    stamp from before the copy) and unchanged since; a capture whose transcoded
    `.mp4` is and has all its frames (*whole*, see `Batch`; the transfer never copies
    captures); and any file with the same content at the same place under *dest* (a
    plugin's own copy). octacam's partial temps and a Mac's `._` forks are not data. A
    dry run compares no stamps: the `.mp4`s and copies are not made yet.
    """

    def there(path: Path) -> bool:
        return path in verified and (dry_run or verified[path] == file_stamp(path))

    missing: list[Path] = []
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        name = path.name
        if there(path) or is_partial(path) or name.startswith("._"):
            continue
        if name == ".DS_Store":
            continue
        video = path.with_suffix(".mp4")
        if path in whole and there(video) and (dry_run or not is_stale(video, path)):
            continue
        rel = path.relative_to(folder)
        if not _same_content(path, dest / rel):
            missing.append(rel)
    return missing


def _same_content(path: Path, other: Path) -> bool:
    """Whether the copy *other* holds the same bytes as *path* on its own disk or
    server.
    """
    try:
        if not other.is_file() or other.stat().st_size != path.stat().st_size:
            return False
        return file_digest(other, uncached=True) == file_digest(path)
    except OSError:
        return False


def _overlapping(folder: Path, dest: Path) -> bool:
    """Whether *dest* is *folder*, inside it or around it (a recording
    processed where it already is, on the destination).
    """
    try:
        if dest.exists() and folder.samefile(dest):
            return True
        a, b = folder.resolve(), dest.resolve()
    except OSError:
        return True  # unknowable: never trust it
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _same_disk(folder: Path, dest: Path) -> bool:
    try:
        return folder.stat().st_dev == dest.stat().st_dev
    except OSError:
        return False


def _other_recording(
    folder: Path, dest: Path, videos: list[Path], by_content: bool
) -> str | None:
    """Why *dest* holds a different recording than *folder*, else None: nothing is
    there, or both summaries give the same start. Where one gives none (a folder
    without a summary goes to its bare name, `001`), a file there that this transfer
    would replace by another, *videos* and the metadata, is a different recording's
    (with *by_content*).
    """
    if _overlapping(folder, dest) or not dest.is_dir():
        return None
    theirs = _summary_or_empty(dest)
    start, other = start_time_ns(_summary_or_empty(folder)), start_time_ns(theirs)
    if start is not None and other is not None:
        if start == other:
            return None
        return f"started {theirs.get('start_time') or other}"
    if not by_content:
        return None
    sent = [p for p in folder.rglob("*") if p.is_file() and _is_metadata(p)]
    for path in [*videos, *sent]:
        there = dest / path.relative_to(folder)
        if there.is_file() and path.is_file() and not _same_content(path, there):
            return f"it has another {there.name}, and one of them has no start time"
    return None


def _is_metadata(path: Path) -> bool:
    videos = {*CAPTURE_SUFFIXES, ".mp4"}
    return path.suffix not in videos and not is_partial(path)


def is_stale(output: Path, source: Path) -> bool:
    """Whether a derived file predates its source.

    A folder recorded into twice keeps the previous take's `.mp4`/`grid.mp4`,
    which would otherwise pass as finished and be transferred as this take's.
    Equal mtimes count as current, a stat error as not stale.
    """
    try:
        return output.stat().st_mtime_ns < source.stat().st_mtime_ns
    except OSError:
        return False


def _left_over(video: Path, start_ns: int | None) -> bool:
    """Whether *video* is from an earlier take in its folder: older than this
    take's start (*start_ns*, if known), or than its own capture beside it.
    """
    try:
        if start_ns is not None and video.stat().st_mtime_ns < start_ns:
            return True
    except OSError:
        return False
    return any(is_stale(video, video.with_suffix(s)) for s in CAPTURE_SUFFIXES)


def config_for_recording(folder: Path, fallback: Path | None) -> OctacamConfig:
    """The config governing one recording: its own snapshot (either layout),
    else the *fallback* config dir (`--config`), else built-in defaults.
    """
    info_dir = recording_info_dir(folder)
    if find_config_file(info_dir).exists():
        return load_config_dir(info_dir)
    if fallback is not None:
        log.warning(
            "%s has no embedded config; falling back to --config %s", folder, fallback
        )
        return load_config_dir(fallback)
    log.warning(
        "%s has no embedded config and no --config given; using built-in defaults",
        folder,
    )
    return OctacamConfig()


def transcode_jobs(
    paths: list[Path], recursive: bool, missing: list[Path] | None = None
) -> list[TranscodeJob]:
    """Resolve folders/files to a deduped list of `TranscodeJob`. *missing* gets the
    captures that a summary lists but that are gone, with no `.mp4` of them either.

    A recording's summary (in either layout) supplies each camera's geometry;
    loose .mkv/.raw without one are transcoded with defaults and a warning. An
    `octacam_recording` folder named directly means its recording, and a
    recursive walk never enters one. A folder being recorded into has no jobs.
    """
    jobs: dict[Path, TranscodeJob] = {}

    def add(job: TranscodeJob | None) -> None:
        if job is not None:
            jobs.setdefault(job.input_path.resolve(), job)

    def handle_dir(directory: Path) -> None:
        if _skip_running(directory):
            return
        summary = _summary_or_empty(directory)
        if summary:
            for entry in summary.get("cameras", []):
                name = entry.get("file")
                if not name:
                    continue
                video = directory / name
                if video.exists():
                    add(_job_for(video, entry, summary))
                elif _finished_output(job := _job_from_entry(video, entry, summary)):
                    add(job)  # its source was deleted
                else:
                    if entry.get("frames") != 0 and missing is not None:
                        missing.append(video)
                    log.warning(
                        "%s lists %s but it is missing",
                        recording_summary_path(directory),
                        name,
                    )
            return
        loose = sorted(
            p
            for p in directory.iterdir()
            if p.suffix in CAPTURE_SUFFIXES and not is_partial(p)
        )
        if loose:
            log.warning(
                "No %s in %s; transcoding %d file(s) with defaults",
                RECORDING_SUMMARY_FILENAME,
                directory,
                len(loose),
            )
        for video in loose:
            add(TranscodeJob(input_path=video))

    for raw in paths:
        path = recording_folder(raw)
        if path != raw:
            log.info("%s is part of the recording in %s", raw, path)
        if path.is_dir():
            for directory in walk_folders(path) if recursive else [path]:
                handle_dir(directory)
        elif is_partial(path):  # an orphan from a hard kill
            log.warning("Skipping orphaned partial transcode: %s", path)
        elif not _skip_running(path.parent):
            summary = _summary_or_empty(path.parent)
            entries = summary.get("cameras", [])
            entry = next((e for e in entries if e.get("file") == path.name), None)
            if entry is not None:
                add(_job_for(path, entry, summary))
            else:
                log.warning(
                    "No %s entry for %s; transcoding with defaults",
                    RECORDING_SUMMARY_FILENAME,
                    path,
                )
                add(TranscodeJob(input_path=path))

    return list(jobs.values())


def _skip_running(folder: Path) -> bool:
    """Whether a take is being recorded into *folder*, said in a warning."""
    running = being_recorded(folder)
    if running:
        log.warning(
            "Skipping %s: it is being recorded right now. Process it once the "
            "recording has ended",
            folder,
        )
    return running


def _finished_output(job: TranscodeJob) -> bool:
    """Whether *job*'s capture, which is gone, was transcoded before it went. With as
    many frames as the take, an `.mp4` that looks older than it is this take's: the
    clock was wrong.
    """
    output = job.input_path.with_suffix(".mp4")
    if not output.exists():
        return False
    start = start_time_ns(_summary_or_empty(output.parent))
    if not _left_over(output, start):
        return True
    return job.frames is not None and video_frames(output) == job.frames


def find_recording_dirs(roots: list[Path], recursive: bool) -> list[Path]:
    """The recordings (either layout) at *roots*, or under them when
    *recursive*, deduped (see `find_recordings`), but those being recorded.

    A root that is not a recording is warned about and skipped, so a stray
    folder never aborts the batch; if nothing is left and recordings lie
    beneath, it exits suggesting `-r`.
    """
    found = find_recordings(roots, recursive)
    for root in roots:
        folder = recording_folder(root)
        if folder != root:
            log.info("%s is part of the recording in %s", root, folder)
    if not recursive:
        _hint_recursive([recording_folder(root) for root in roots], exit_=not found)
    return [folder for folder in found if not _skip_running(folder)]


def _hint_recursive(folders: list[Path], *, exit_: bool) -> None:
    """Warn about each of *folders* that is not a recording, and how many lie
    beneath it. With *exit_* (there is nothing else to do) exits when some do.
    """
    saw_nested = False
    for folder in folders:
        if is_recording_dir(folder):
            continue
        nested = find_recordings([folder], recursive=True)
        if nested:
            saw_nested = True
            log.warning(
                "%s is not a recording directory; %d recording(s) found beneath "
                "it \N{EM DASH} pass -r/--recursive to include them. Skipping.",
                folder,
                len(nested),
            )
        else:
            log.warning(
                "%s is not a recording directory (no %s). Skipping.",
                folder,
                RECORDING_SUMMARY_FILENAME,
            )
    if exit_ and saw_nested:
        sys.exit(
            "No recording directory given directly \N{EM DASH} re-run with "
            "-r/--recursive to process the recordings found beneath the path(s) above."
        )


def _job_for(video: Path, entry: dict, summary: dict) -> TranscodeJob | None:
    """The transcode of one camera's video from its *summary* entry, or None for
    a video that holds no frame.

    A take octacam died during (its provisional summary counts no frame) keeps
    what reached the disk: a raw file is sized by its bytes, and an encoded one is
    kept when it decodes a frame.
    """
    if entry.get("frames") != 0:
        return _job_from_entry(video, entry, summary)
    if is_provisional(summary) and (
        video.stat().st_size > 0 if video.suffix == ".raw" else _decodes_a_frame(video)
    ):
        log.warning(
            "%s: octacam stopped during this take (its summary is the provisional "
            "one), so its frames are uncounted; transcoding what is on disk",
            video,
        )
        return _job_from_entry(video, {**entry, "frames": None}, summary)
    _warn_zero_frames(video)
    return None


def _decodes_a_frame(video: Path) -> bool:
    """Whether ffmpeg decodes a frame from *video* (a header-only file fails)."""
    try:
        cmd = quiet_argv(find_ffmpeg(), "-v", "error", "-i", str(video))
        result = subprocess.run(
            [*cmd, "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except OSError, RuntimeError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def _job_from_entry(video: Path, entry: dict, summary: dict) -> TranscodeJob:
    # A raw stream plays at the rate the camera ran at; a video file's timestamps
    # were written for the rate that was set.
    rates = [entry.get("fps"), summary.get("fps_target")]
    if video.suffix != ".raw":
        rates.reverse()
    return TranscodeJob(
        input_path=video,
        frames=video_frame_count(entry, summary),
        width=entry.get("width"),
        height=entry.get("height"),
        fps=rates[0] or rates[1],
        pixel_format=entry.get("pixel_format") or "Mono8",
        cut_short=_cut_short(summary, entry),
    )


def _warn_zero_frames(video: Path) -> None:
    # A header-only file: ffmpeg would fail with a cryptic EBML error.
    log.warning(
        "Skipping %s: recording captured 0 frames (empty header-only file)", video
    )


def _cut_short(summary: dict, entry: dict) -> bool:
    """Whether the capture of *summary*'s camera *entry* ends before its take did:
    octacam died, or its writer.
    """
    return bool(is_provisional(summary) or entry.get("writer_failed"))


def _summary_or_empty(folder: Path) -> dict:
    """*folder*'s summary, or {} when it has none (a loose video) or is
    unreadable.
    """
    if not recording_summary_path(folder).is_file():
        return {}
    return _read_summary(folder) or {}


def _read_summary(folder: Path) -> dict | None:
    """*folder*'s summary, or None (with a warning) if unreadable."""
    try:
        return read_summary(folder)
    except (OSError, ValueError) as e:
        log.warning("Could not read %s: %s", recording_summary_path(folder), e)
        return None


def _delete_source(job: TranscodeJob) -> None:
    """Delete a source video that has transcoded: only that file goes (never the
    recording's metadata), and a failure is only logged. A capture cut short
    stays: ffmpeg may not have read all of it.
    """
    source = job.input_path
    if job.cut_short:
        log.warning(
            "Keeping %s: it was cut short. Check its .mp4, then delete it by hand",
            source,
        )
        return
    try:
        source.unlink(missing_ok=True)
    except OSError as e:
        log.warning("Could not remove %s: %s", source, e)
