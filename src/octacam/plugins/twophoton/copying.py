"""Copying 2P folders to the destination: a ThorImage folder's per-frame TIFFs
become one verified stack per channel (and FastZ plane), everything else is
copied as is (`transfer.transfer_tree`). Also what a paired take records about
its 2P data, and the share-side cleanup after a verified copy.

The images exist once, so what may be deleted follows one rule: a share folder
goes only when every file it holds at that moment is one a copy was compared with
(`FolderCopy.verified`, `remove_sources`).
"""

from __future__ import annotations

import logging
import shutil
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from octacam.plugins.twophoton.layout import (
    DELETING_SUFFIX,
    MATCH_FILENAME,
    PENDING_FILENAME,
    TWOPHOTON_2P_ONLY_SOURCE_FILENAME,
    TWOPHOTON_DIRNAME,
    is_temp,
    list_files,
)
from octacam.plugins.twophoton.matching import (
    EXPERIMENT_XML_FILENAME,
    TakeInfo,
    TwoPhotonFolder,
    TwoPhotonMatch,
    build_match_record,
    twophoton_identity,
)
from octacam.plugins.twophoton.takes import read_json, sidecar, write_json
from octacam.recording_format import recording_summary_path
from octacam.transfer import (
    TransferResult,
    drop_cached,
    file_digest,
    transfer_folder,
    transfer_tree,
)

if TYPE_CHECKING:
    from octacam.plugins.twophoton.tiff import ChannelPlan

log = logging.getLogger("octacam")


@dataclass(frozen=True)
class CopyMode:
    """How a run copies: *verify* each copy's content (`[transfer].checksum`, or
    a delete depends on it), compare files already there *by_content* (a delete
    depends on it), or only list (*dry_run*).
    """

    verify: bool
    by_content: bool
    dry_run: bool
    assemble: bool = True


def log_assembly_preview(folder: Path) -> None:
    """A dry run's one line per channel (never per frame)."""
    from octacam.plugins.twophoton.tiff import plan_assembly

    plan = plan_assembly(folder)
    for ch in plan.ready:
        log.info(
            "[dry-run] 2P stacks: %s %s: would assemble %d frame(s) -> %s",
            folder,
            ch.channel,
            len(ch.source_files),
            ch.dest_name,
        )
    for ch in plan.problems:
        log.warning(
            "[dry-run] 2P stacks: %s %s: %s \N{EM DASH} would copy %d frame file(s)",
            folder,
            ch.channel,
            ch.reason,
            len(ch.source_files),
        )


def verify_stack(stack: Path, source_files: list[Path]) -> str | None:
    """Pixel-compare an assembled *stack* with the frames it was built from:
    page i must equal source_files[i]. The problem, or None when identical.
    """
    import numpy as np
    import tifffile

    from octacam.plugins.twophoton.tiff import _read_single_page

    drop_cached(stack)
    try:
        with tifffile.TiffFile(stack) as tf:
            pages = tf.pages
            if len(pages) != len(source_files):
                return (
                    f"stack {stack.name}: {len(pages)} page(s) for "
                    f"{len(source_files)} source frame(s)"
                )
            bad = 0
            for i, src in enumerate(source_files):
                got = tf.asarray(key=i)  # page i alone, never imread()
                want = _read_single_page(src)
                if (
                    got.shape != want.shape
                    or got.dtype != want.dtype
                    or not np.array_equal(got, want)
                ):
                    bad += 1
    except Exception as e:  # unreadable is not verified
        return f"stack {stack.name}: unreadable ({e})"
    if bad:
        return f"stack {stack.name}: {bad} of {len(source_files)} frame(s) differ"
    return None


def _stack_is_complete(stack: Path, source_files: list[Path], *, recheck: bool) -> bool:
    """Whether an already-assembled *stack* holds every frame: its page count,
    and with *recheck* (a delete depends on it) every page's pixels.
    """
    if not stack.is_file():
        return False
    if recheck:
        problem = verify_stack(stack, source_files)
        if problem:
            log.warning("2P stacks: rebuilding %s \N{EM DASH} %s", stack, problem)
        return problem is None
    return stack_pages(stack) == len(source_files)


def stack_pages(stack: Path) -> int | None:
    """How many frames an assembled *stack* holds; None: absent or unreadable."""
    try:
        import tifffile

        with tifffile.TiffFile(stack) as tf:
            return len(tf.pages)
    except Exception:
        return None


# {relative path: [size, mtime_ns]} of a 2P folder's files (`listing`).
Listing = dict[str, list[int]]


@dataclass
class FolderCopy(TransferResult):
    """`copy_twophoton_folder`'s outcome. *verified*: the source's files as they
    were when all of them were compared with the copy by content; empty when they
    were not, or anything failed.
    """

    verified: Listing = field(default_factory=dict)


def copy_twophoton_folder(
    folder: TwoPhotonFolder, dest: Path, mode: CopyMode
) -> FolderCopy:
    """Copy *folder* to *dest*. A ThorImage folder's channels that can be
    stacked are (every page pixel-checked with `mode.verify`); a channel that
    cannot, or whose stacking fails, is copied frame by frame: every source
    frame lands one way or the other. A complete stack from an earlier run is
    kept (re-checked when a delete depends on it).

    A folder that is gone, empty or cannot be read has failed, never "nothing to
    copy", and nothing is written into a *dest* that holds another acquisition.
    """
    src = folder.path
    result = FolderCopy(dest=dest)
    try:
        source = listing(src)
        reason = None if source else "there is no file in it"
        if source and holds_another(src, dest):
            reason = (
                "other data is there under that name (the share reused it, or the copy "
                "is damaged). Rename the one there, then process again"
            )
    except OSError as e:
        source, reason = {}, f"it could not be read ({e})"
    if reason is not None:
        log.error("2P transfer: %s not copied to %s: %s", src, dest, reason)
        result.failed.append(src.name)
        return result
    if mode.dry_run:
        log.info("[dry-run] 2P transfer: %s -> %s", src, dest)
        if folder.kind == "image" and mode.assemble:
            log_assembly_preview(src)
        return result
    if _already_verified(dest, source, mode):
        result.skipped = sorted(source)
    else:
        _copy_files(folder, dest, source, mode, result)
        if result.failed:
            log.error("2P transfer: %d file(s) of %s failed", len(result.failed), src)
            return result
        if not _unchanged(src, source):
            log.error(
                "2P transfer: %s was written to while it was copied to %s: the next "
                "run copies the rest",
                src,
                dest,
            )
            result.failed.append(src.name)
            return result
        _mark_complete(dest, source, mode)
    if mode.verify and mode.by_content:
        result.verified = source
    return result


def _unchanged(src: Path, source: Listing) -> bool:
    try:
        return listing(src) == source
    except OSError:
        return False


def _copy_files(
    folder: TwoPhotonFolder,
    dest: Path,
    source: Listing,
    mode: CopyMode,
    result: FolderCopy,
) -> None:
    """`copy_twophoton_folder`'s copy itself: every file of *source* ends up in
    *result*, as copied, already there, stacked or failed.
    """
    from octacam.plugins.twophoton.tiff import (
        assemble_channel_stack,
        make_progress_logger,
        plan_assembly,
        tifffile_available,
    )

    src = folder.path
    plan = (
        plan_assembly(src)
        if folder.kind == "image" and mode.assemble and tifffile_available()
        else None
    )
    ready = plan.ready if plan else []

    def add(part: TransferResult) -> None:
        result.copied += part.copied
        result.skipped += part.skipped
        result.failed += part.failed

    experiment_xml = src / EXPERIMENT_XML_FILENAME
    exclude = {f for ch in ready for f in ch.source_files}
    if EXPERIMENT_XML_FILENAME in source:
        # First: it says which acquisition a copy cut short is a part of.
        add(
            transfer_folder(
                src,
                dest,
                [experiment_xml],
                verify=mode.verify,
                metadata=False,
                by_content=mode.by_content,
            )
        )
        if result.failed:
            return
        exclude.add(experiment_xml)
    kept: set[str] = set()  # frames a longer stack than theirs stands for

    def longer_stack(ch: ChannelPlan) -> bool:
        """Whether *dest* has more frames of *ch* than the share still does."""
        stack = dest / ch.dest_name
        pages = stack_pages(stack)
        if pages is None or pages <= len(ch.source_files):
            return False
        log.error(
            "2P stacks: keeping %s, which holds %d frame(s): %s has only %d of them "
            "left",
            stack,
            pages,
            src,
            len(ch.source_files),
        )
        result.failed.append(stack.name)
        kept.update(f.name for f in ch.source_files)
        return True

    for ch in plan.problems if plan else []:
        if ch.dest_name and longer_stack(ch):
            exclude.update(ch.source_files)
    if any(src / name not in exclude for name in source):
        add(
            transfer_tree(
                src,
                dest,
                verify=mode.verify,
                by_content=mode.by_content,
                exclude=frozenset(exclude),
            )
        )
    stacked: set[str] = set()
    for ch in ready:
        stack = dest / ch.dest_name
        if longer_stack(ch):
            continue
        if _stack_is_complete(stack, ch.source_files, recheck=mode.by_content):
            result.skipped.append(stack.name)
            stacked.update(f.name for f in ch.source_files)
            continue
        assembled = assemble_channel_stack(
            ch.source_files,
            stack,
            axis=ch.axis or "T",
            experiment_xml=experiment_xml if experiment_xml.is_file() else None,
            full_verify=mode.verify,
            on_progress=make_progress_logger(src, ch.channel),
            declared_count=ch.declared_count,
        )
        if assembled.ok:
            result.copied.append(stack.name)
            stacked.update(f.name for f in ch.source_files)
            log.info(
                "2P stacks: %s %s: %d frame(s) -> %s%s%s",
                src,
                ch.channel,
                assembled.frame_count,
                stack,
                " (every frame verified)" if mode.verify else "",
                f" \N{EM DASH} stopped early, {ch.declared_count} declared"
                if ch.declared_count is not None
                else "",
            )
        else:
            log.error(
                "2P stacks: %s %s: %s \N{EM DASH} copying its frames instead",
                src,
                ch.channel,
                assembled.error,
            )
            add(
                transfer_folder(
                    src,
                    dest,
                    ch.source_files,
                    verify=mode.verify,
                    metadata=False,
                    by_content=mode.by_content,
                )
            )
    _drop_stacked_frames(dest, stacked)
    accounted = {*result.copied, *result.skipped, *result.failed, *stacked, *kept}
    if missed := sorted(set(source) - accounted):
        log.error(
            "2P transfer: %d file(s) of %s could not be read: %s",
            len(missed),
            src,
            ", ".join(missed[:5]) + (", ..." if len(missed) > 5 else ""),
        )
        result.failed += missed


def _drop_stacked_frames(dest: Path, frames: set[str]) -> None:
    """Delete the *frames* an earlier run copied into *dest* one by one, after
    stacking had failed: the stack holds them now, and beside it they would count
    twice, or pass for a capture of their own.
    """
    if not frames:
        return
    try:
        for path in [p for p in dest.iterdir() if p.name in frames]:
            path.unlink()
    except OSError as e:
        log.warning("2P stacks: could not remove the loose frames in %s: %s", dest, e)


def holds_another(src: Path, dest: Path) -> bool:
    """Whether *dest* holds another acquisition than *src* (ThorImage and ThorSync
    reuse names once the share is cleared), or files that are not known to be
    part of a copy of it. Raises OSError when either cannot be read.
    """
    try:
        present = listing(dest)
    except FileNotFoundError:
        return False
    if not present:
        return False
    marker = read_json(dest / COMPLETE_MARKER)
    if marker and marker.get("source") == listing(src):
        return False  # its copy, damaged since or not
    identity = twophoton_identity(dest)[1]
    if identity:
        return identity != twophoton_identity(src)[1]

    # Nothing in it names the acquisition: a copy cut short before that file.
    def part_of_src(name: str) -> bool:
        try:
            return file_digest(src / name) == file_digest(dest / name)
        except FileNotFoundError:
            return False

    return not all(part_of_src(name) for name in present)


# Left in a 2P folder's copy once all of it was copied: without it, a copy at the
# destination may be cut short, and is finished by the next run. A re-run finding
# the same source files (names, sizes, mtimes) and the same copy (names, sizes)
# trusts the check it records instead of re-hashing gigabytes over the share and
# the NAS. `octacam twophoton verify` never uses it: it always compares afresh.
COMPLETE_MARKER = ".octacam_verified.json"


def listing(folder: Path) -> Listing:
    """{relative path: [size, mtime_ns]} of every file under *folder*, but
    octacam's own notes and what a killed copy left half-written. Raises OSError when
    any of it cannot be read.
    """
    return {
        name: [info.st_size, info.st_mtime_ns]
        for name, info in list_files(folder).items()
        if not name.rpartition("/")[2].startswith(".octacam_")
        and not is_temp(Path(name))
    }


def _copy_sizes(dest: Path) -> dict[str, int]:
    return {rel: size for rel, (size, _mtime) in listing(dest).items()}


def is_complete_copy(dest: Path, src: Path | None = None) -> bool:
    """Whether a run finished copying a 2P folder to *dest*: with *src*, every file
    which that folder holds now. Raises OSError when *src* cannot be read.
    """
    marker = read_json(dest / COMPLETE_MARKER)
    if marker is None or src is None:
        return marker is not None
    copied = marker.get("source") or {}
    return all(copied.get(name) == stamp for name, stamp in listing(src).items())


def _already_verified(dest: Path, source: Listing, mode: CopyMode) -> bool:
    marker = read_json(dest / COMPLETE_MARKER)
    if not marker or marker.get("source") != source:
        return False
    # A marker from before it said so was only ever left by a verified copy.
    if mode.verify and not marker.get("verified", True):
        return False
    if mode.by_content and not marker.get("by_content"):
        return False  # a delete needs the stronger check it never had
    try:
        return marker.get("copy") == _copy_sizes(dest)
    except OSError:
        return False


def _mark_complete(dest: Path, source: Listing, mode: CopyMode) -> None:
    try:
        for name in list_files(dest):
            if is_temp(Path(name)):  # gigabytes a killed run left
                (dest / name).unlink()
        sizes = _copy_sizes(dest)
    except OSError as e:
        log.warning("2P transfer: could not finish the copy %s: %s", dest, e)
        return
    write_json(
        dest / COMPLETE_MARKER,
        {
            "source": source,
            "copy": sizes,
            "verified": mode.verify,
            # Every file already there was compared by content too.
            "by_content": mode.by_content,
        },
    )


def copy_sidecar(take: Path, path: Path, dest: Path, mode: CopyMode) -> int:
    """Copy *take*'s sidecar *path* to the same place under *dest*; failures."""
    target_dir = dest / path.parent.relative_to(take)
    result = transfer_folder(
        path.parent, target_dir, [path], verify=mode.verify, metadata=False
    )
    return len(result.failed)


@dataclass
class Paired:
    """What finishing a take's pairing did: how many share folders it copied
    whole, those it also compared by content (`FolderCopy.verified`), how many
    files failed, and whether all of it landed.
    """

    copied: int
    verified: dict[Path, Listing]
    failed: int

    @property
    def complete(self) -> bool:
        return not self.failed


def finish_pairing(
    take: Path,
    dest: Path,
    matches: list[TwoPhotonMatch],
    source_root: Path,
    mode: CopyMode,
) -> Paired:
    """Copy each settled match to `<dest>/2P/<name>` (a ThorImage folder's
    Experiment.xml also beside the take), then record the pairing in the take's
    `twophoton_match.json`, here and at *dest*. A ThorSync episode cut short by
    its duration limit is warned about and noted in the record. A copy that
    failed marks the record incomplete and leaves the take pending, so a later
    run finishes it.
    """
    from octacam.plugins.twophoton.signals import describe_cut_off, episode_cut_off

    copied = failed = 0
    verified: dict[Path, Listing] = {}
    for m in matches:
        dest_2p = dest / TWOPHOTON_DIRNAME / m.folder.path.name
        result = copy_twophoton_folder(m.folder, dest_2p, mode)
        failed += len(result.failed)
        if not mode.dry_run and not result.failed:
            copied += 1
            if result.verified:
                verified[m.folder.path] = result.verified
            log.info("2P transfer: %s -> %s (%s)", m.folder.path, dest_2p, m.confidence)
        xml = m.folder.path / EXPERIMENT_XML_FILENAME
        if m.folder.kind == "image" and xml.is_file() and not mode.dry_run:
            failed += len(
                transfer_folder(
                    m.folder.path, dest, [xml], verify=mode.verify, metadata=False
                ).failed
            )
    record = build_match_record(matches, source_root)
    for entry, m in zip(record["matched"], matches, strict=True):
        if identity := twophoton_identity(m.folder.path)[1]:
            # The share reuses the folder's name: which acquisition it was.
            entry["identity"] = identity
        if m.folder.kind != "sync":
            continue
        cut = episode_cut_off(m.folder.path)
        if cut is not None:
            message = describe_cut_off(m.folder.path.name, cut)
            log.warning("2P transfer: %s (take %s)", message, take)
            entry["thorsync_cut_off"] = {
                "recorded_s": cut.recorded_s,
                "limit_s": cut.limit_s,
                "message": message,
            }
    if failed:
        # Its share folders stay claimed by name (`NasIndex.matched_sources`)
        # and held for the retry (`sweep`), never filed as unpaired data.
        record["complete"] = False
    if not mode.dry_run:
        path = sidecar(take, MATCH_FILENAME)
        if _still_there(take) and write_json(path, record):
            failed += copy_sidecar(take, path, dest, mode)
        else:
            failed += 1  # nothing else says what the take was paired with
        if not failed:
            clear_pending(take)
    return Paired(copied, verified, failed)


def _still_there(take: Path) -> bool:
    """Whether *take* is still here: another run may have finished and deleted it,
    and a note would make a folder of it again.
    """
    there = recording_summary_path(take).is_file()
    if not there:
        log.error("2P transfer: %s is gone: another run may have finished it", take)
    return there


def write_pending(
    take: Path, info: TakeInfo, dest: Path, source_root: Path, mode: CopyMode
) -> None:
    """Note an armed take transferred before its 2P data settled (or appeared),
    so a later run's sweep pairs it once it has: nothing else revisits a
    finished take.
    """
    if not _still_there(take):
        return
    write_json(
        sidecar(take, PENDING_FILENAME),
        {
            "start_time": info.start_time,
            "duration_s": info.duration_s,
            "camera_frame_counts": info.camera_frame_counts,
            "dest": str(dest),
            "source_root": str(source_root.resolve()),
            "verify": mode.verify,
            "by_content": mode.by_content,
        },
    )


def clear_pending(take: Path) -> None:
    try:
        sidecar(take, PENDING_FILENAME).unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("2P transfer: could not clear the pending note of %s: %s", take, e)


def write_source_marker(dest: Path, experiment: str) -> None:
    """Note which share experiment a fly's 2P-only folder came from: a fly
    with no behavior take has no other record of it, and later data of the same
    fly is attributed by it.
    """
    write_json(dest / TWOPHOTON_2P_ONLY_SOURCE_FILENAME, {"experiment": experiment})


class SharedSources:
    """The share folders a batch of takes matched, each deleted after the last of
    those takes: one ThorSync episode can span several. A folder in *keep*, or
    matched by a take that is not wholly at the destination or keeps its share
    data, stays.
    """

    def __init__(
        self, batch: Iterable[list[TwoPhotonMatch]], keep: Iterable[Path] = ()
    ) -> None:
        self._left = Counter(m.folder.path for matches in batch for m in matches)
        self._keep = set(keep)
        self._verified: dict[Path, Listing] = {}

    def finish(
        self, matches: list[TwoPhotonMatch], paired: Paired | None
    ) -> dict[Path, Listing]:
        """Note that a take is done with its *matches*: *paired*, or None when its
        share data stays. Returns the folders to delete now (`remove_sources`).
        """
        done: dict[Path, Listing] = {}
        for path in [m.folder.path for m in matches]:
            self._left[path] -= 1
            if paired is None or not paired.complete or path not in paired.verified:
                self._keep.add(path)
            else:
                self._verified[path] = paired.verified[path]
            if not self._left[path] and path not in self._keep:
                done[path] = self._verified[path]
        return done


def remove_sources(verified: dict[Path, Listing], root: Path | None) -> None:
    """Delete share folders whose copies were compared by content (*verified*:
    each one's files as they were then), only ones inside *root* (the user's 2P
    folder on the share; None deletes nothing): another person's data is never
    removed.

    A folder is listed again first, and stays when a file was added, changed or
    cannot be read. It is then renamed (`DELETING_SUFFIX`) before its files go: a
    file open on the 2P PC fails that as a whole, and a delete cut short later is
    finished by a later run. A refused delete (the share's account has no delete
    right: a `noperm` CIFS mount) is reported once for all.
    """
    denied: list[Path] = []
    for path, compared in verified.items():
        if not _inside(path, root):
            log.warning(
                "Not removing 2P source %s: it is outside the user's share folder %s",
                path,
                root,
            )
            continue
        try:
            now = listing(path)
        except OSError as e:
            log.error(
                "Not removing 2P source %s: it could not be read (%s). `octacam "
                "twophoton verify --delete` removes it later",
                path,
                e,
            )
            continue
        if not now or now != compared:
            log.error(
                "Not removing 2P source %s: its files changed since they were compared "
                "with the copy. `octacam twophoton verify` compares them again",
                path,
            )
            continue
        doomed = path.with_name(path.name + DELETING_SUFFIX)
        try:
            path.rename(doomed)
            shutil.rmtree(doomed)
            log.info("Removed 2P source %s (verified at the destination)", path)
        except PermissionError:
            denied.append(path)
        except OSError as e:
            log.error("Could not remove 2P source %s: %s", path, e)
    if denied:
        experiments = sorted({str(p.parent) for p in denied})
        log.warning(
            "No permission to delete %d verified 2P source folder(s) on the share "
            "(%s) \N{EM DASH} they are safe at the destination. A file of theirs may "
            "be open on the 2P PC; else give the share's account delete rights there. "
            "Then `octacam twophoton verify --delete %s` removes them (or delete them "
            "by hand there)",
            len(denied),
            ", ".join(p.name for p in denied),
            " ".join(experiments),
        )


def finish_deletes(root: Path, copies_named: Callable[[str], list[Path]]) -> None:
    """Finish the deletes an earlier run could not (`DELETING_SUFFIX`) in the
    experiment folders of *root*. One whose copy is not at the destination any more
    (*copies_named* gives those of a name) gets its name back instead.
    """
    for doomed in sorted(root.glob(f"*/*{DELETING_SUFFIX}")):
        name = doomed.name.removesuffix(DELETING_SUFFIX)
        try:
            if not any(_holds_all(copy, doomed) for copy in copies_named(name)):
                doomed.rename(doomed.with_name(name))
                log.error(
                    "2P: %s was being deleted, but its copy is not at the destination "
                    "any more, or not whole: what is left of it is %s again",
                    doomed,
                    name,
                )
                continue
            shutil.rmtree(doomed)
            log.info("Removed the rest of 2P source %s", doomed)
        except OSError as e:
            log.warning("Could not remove the rest of 2P source %s: %s", doomed, e)


def _holds_all(copy: Path, doomed: Path) -> bool:
    """Whether *copy* holds what is left of *doomed*: a finished copy of those files,
    and none of its own is missing.
    """
    marker = read_json(copy / COMPLETE_MARKER)
    if marker and is_complete_copy(copy, doomed):
        sizes = _copy_sizes(copy)
        if all(sizes.get(name) == n for name, n in marker.get("copy", {}).items()):
            return True
    from octacam.plugins.twophoton.verify import compare  # `verify --delete`'s check

    return not compare(doomed, copy, listing(doomed))


def _inside(path: Path, root: Path | None) -> bool:
    """Whether *path* is strictly inside *root* (never *root* itself)."""
    if root is None:
        return False
    try:
        a, b = path.resolve(), root.resolve()
    except OSError:
        return False
    return a != b and a.is_relative_to(b)
