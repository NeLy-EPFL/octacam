"""Copy processed recordings to a destination directory, often a network share.

The caller resolves the destination (`octacam process`: `transfer.directory`
joined with the summary's `relative_directory`). Each file is copied to a
unique sibling temp, checked (by digest, or by size) and only then renamed onto
its name, so an interrupted copy never leaves a complete-looking partial, and a
rerun skips what is already there (videos by size, metadata by content). A digest
of the copy is read past this computer's cache (`file_digest`), from the server. The
recording's metadata always goes along, in the layout it has here (the
`octacam_recording` subfolder, or flat), so the copy can relaunch the same
setup.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import hashlib
import logging
import mmap
import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from octacam.files import partial_glob, partial_path
from octacam.recording_format import (
    CONFIG_SNAPSHOT_FILENAME,
    PARAM_FILE_EXTENSIONS,
    RECORDING_SUMMARY_FILENAME,
    TIMESTAMPS_FILENAME,
    recording_info_dir,
)

log = logging.getLogger("octacam")

_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB

# Only a temp this old is an orphan: a concurrent run's live copy keeps its
# temp's mtime fresh.
_STALE_TEMP_AGE_S = 24 * 3600


@dataclasses.dataclass(frozen=True)
class TransferProgress:
    """Progress snapshot for one file-copy chunk."""

    file_index: int  # 1-based, within this folder's files
    file_count: int
    filename: str
    bytes_done: int  # written ("copy") or read back to hash ("verify")
    file_size: int
    elapsed_s: float  # since this phase started
    phase: str = "copy"

    @property
    def speed_mbs(self) -> float:
        if self.elapsed_s <= 0 or self.bytes_done <= 0:
            return 0.0
        return self.bytes_done / self.elapsed_s / 1_000_000

    @property
    def done(self) -> bool:
        return self.bytes_done >= self.file_size


TransferCallback = Callable[[TransferProgress], None]


@dataclasses.dataclass
class TransferResult:
    """Outcome of transferring one folder to its destination."""

    dest: Path
    copied: list[str] = dataclasses.field(default_factory=list)
    skipped: list[str] = dataclasses.field(default_factory=list)
    failed: list[str] = dataclasses.field(default_factory=list)


def file_digest(
    path: Path,
    on_chunk: Callable[[int], None] | None = None,
    *,
    uncached: bool = False,
) -> str:
    """blake2b hex digest of *path*; *on_chunk* gets the bytes read so far.

    *uncached* reads what the disk or the file server holds. A file just copied
    is still in this computer's memory, and an ordinary read returns that, so
    only an uncached digest checks a copy.
    """
    h = hashlib.blake2b()
    read = 0
    for chunk in _uncached_chunks(path) if uncached else _chunks(path):
        h.update(chunk)
        read += len(chunk)
        if on_chunk is not None:
            on_chunk(read)
    return h.hexdigest()


def _chunks(path: Path, offset: int = 0) -> Iterator[bytes]:
    with open(path, "rb") as f:
        f.seek(offset)
        while chunk := f.read(_CHUNK_SIZE):
            yield chunk


def _uncached_chunks(path: Path) -> Iterator[bytes | memoryview]:
    """*path* by direct I/O, or on a filesystem that has none (from where it
    refuses), by ordinary reads after dropping the cached pages.
    """
    offset = 0
    try:
        for chunk in _direct_chunks(path):
            yield chunk
            offset += len(chunk)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.EOPNOTSUPP):
            raise
        drop_cached(path)
        yield from _chunks(path, offset)


def _direct_chunks(path: Path) -> Iterator[memoryview]:
    """*path* by direct I/O, each chunk valid until the next. Raises EINVAL where
    that cannot be done.
    """
    if not hasattr(os, "O_DIRECT"):
        raise OSError(errno.EINVAL, "no direct I/O on this system")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECT)
    try:
        size = os.fstat(fd).st_size
        # Direct I/O needs an aligned buffer, and an mmap starts on a page.
        view = memoryview(mmap.mmap(-1, _CHUNK_SIZE))
        offset = 0
        while offset < size and (n := os.preadv(fd, [view], offset)):
            yield view[:n]
            offset += n
    finally:
        os.close(fd)


def drop_cached(path: Path) -> None:
    """Write *path* out and drop its pages from this computer's cache, so the next
    read comes from the disk or the file server (best effort).
    """
    with contextlib.suppress(OSError, AttributeError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)  # a page not written yet cannot be dropped
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


def _stream_copy(
    src: Path,
    tmp: Path,
    size: int,
    file_index: int,
    file_count: int,
    on_progress: TransferCallback | None,
    *,
    hash_src: bool,
) -> str | None:
    """Stream *src* into *tmp* and fsync it (durable before the rename);
    returns the source digest when *hash_src*.
    """
    h = hashlib.blake2b() if hash_src else None
    bytes_done = 0
    start = time.monotonic()
    with open(src, "rb") as fsrc, open(tmp, "wb") as fdst:
        while chunk := fsrc.read(_CHUNK_SIZE):
            fdst.write(chunk)
            if h is not None:
                h.update(chunk)
            bytes_done += len(chunk)
            if on_progress is not None:
                on_progress(
                    TransferProgress(
                        file_index=file_index,
                        file_count=file_count,
                        filename=src.name,
                        bytes_done=bytes_done,
                        file_size=size,
                        elapsed_s=time.monotonic() - start,
                    )
                )
        fdst.flush()
        os.fsync(fdst.fileno())
    # An empty file reads no chunk; one tick keeps it on the progress bar.
    if size == 0 and on_progress is not None:
        on_progress(
            TransferProgress(
                file_index=file_index,
                file_count=file_count,
                filename=src.name,
                bytes_done=0,
                file_size=0,
                elapsed_s=time.monotonic() - start,
            )
        )
    return h.hexdigest() if h is not None else None


def _sweep_stale_temps(final: Path) -> None:
    """Remove *final*'s orphaned temps (see `_STALE_TEMP_AGE_S`)."""
    cutoff = time.time() - _STALE_TEMP_AGE_S
    for stale in final.parent.glob(partial_glob(final)):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
        except OSError:
            pass


def _copy_one(
    src: Path,
    final: Path,
    file_index: int,
    file_count: int,
    *,
    verify: bool,
    on_progress: TransferCallback | None,
) -> bool:
    """Copy *src* onto *final* through a temp that is verified (or size-checked)
    before the rename; False on a mismatch. Any exception, Ctrl-C included,
    removes the temp and leaves *final* untouched.
    """
    size = src.stat().st_size
    _sweep_stale_temps(final)
    tmp = partial_path(final)
    try:
        if verify or on_progress is not None:
            src_digest = _stream_copy(
                src, tmp, size, file_index, file_count, on_progress, hash_src=verify
            )
        else:
            # Bytes only: copy2's copystat raises on a share that rejects utime.
            shutil.copyfile(str(src), str(tmp))
            src_digest = None

        if verify:
            on_chunk: Callable[[int], None] | None = None
            if on_progress is not None:
                emit = on_progress
                start = time.monotonic()

                def _emit_verify(read: int) -> None:
                    emit(
                        TransferProgress(
                            file_index=file_index,
                            file_count=file_count,
                            filename=src.name,
                            bytes_done=read,
                            file_size=size,
                            elapsed_s=time.monotonic() - start,
                            phase="verify",
                        )
                    )

                on_chunk = _emit_verify
            if file_digest(tmp, on_chunk, uncached=True) != src_digest:
                tmp.unlink(missing_ok=True)
                return False
        elif tmp.stat().st_size != size:
            tmp.unlink(missing_ok=True)
            return False

        # Best effort: SMB/CIFS/NFS often reject utime, and no skip reads mtime.
        try:
            shutil.copystat(str(src), str(tmp))
        except OSError:
            pass
        os.replace(tmp, final)
        return True
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _should_skip(src: Path, final: Path, *, by_content: bool) -> bool:
    """Whether *final* already matches *src*: by size (an interrupted copy is
    short; mtime is unreliable on network shares), and with *by_content* by
    digest too (the metadata: an edited config is often the same size).
    """
    if not final.exists():
        return False
    if final.stat().st_size != src.stat().st_size:
        return False
    if by_content:
        return file_digest(final, uncached=True) == file_digest(src)
    return True


def _metadata_files(folder: Path) -> list[Path]:
    """The recording's metadata, from `recording_info_dir` only (a folder
    recorded into again carries the new take's, not an older flat take's
    leftovers): every file of its `octacam_recording` subfolder, plugins'
    included (the twophoton plugin's twophoton.json); for an older flat
    recording, the summary, timestamps, config snapshot and camera parameter
    files beside its videos.
    """
    info = recording_info_dir(folder)
    names = [RECORDING_SUMMARY_FILENAME, TIMESTAMPS_FILENAME, CONFIG_SNAPSHOT_FILENAME]
    files = [info / name for name in names]
    for ext in PARAM_FILE_EXTENSIONS:
        files.extend(sorted(info.glob(f"*.{ext}")))
    if info != folder:  # the rest of the metadata folder too
        files += sorted(p for p in info.iterdir() if p.is_file() and p not in files)
    # Hidden files (the "._name" forks a Mac leaves on a share) are not metadata.
    return [f for f in files if f.is_file() and not f.name.startswith(".")]


def _target(folder: Path, dest: Path, src: Path, *, metadata: bool) -> tuple[Path, str]:
    """Where *src* lands under *dest*, and the name the result reports it by:
    metadata keeps its path relative to *folder*, videos land in *dest*.
    """
    rel = Path(src.name)
    if metadata:
        try:
            rel = src.relative_to(folder)
        except ValueError:
            pass
    return dest / rel, rel.as_posix()


def transfer_folder(
    folder: Path,
    dest: Path,
    files_only: list[Path],
    dry_run: bool = False,
    verify: bool = True,
    on_progress: TransferCallback | None = None,
    metadata: bool = True,
    by_content: bool = False,
) -> TransferResult:
    """Copy *files_only* (the processed videos) and, with *metadata*, the
    recording's metadata from *folder* into *dest*.

    *dry_run* touches nothing and reports a file already matching at *dest* as
    skipped, any other (even an output not produced yet) as copied. *verify*
    reads each copy back from the destination (`file_digest`, uncached) and
    compares its digest with the source's before the rename; without it only the
    size is compared. *by_content* skips a file already at *dest* only when its
    digest matches too (before deleting the source). *on_progress* gets a
    `TransferProgress` per chunk.
    """
    candidates = list(files_only)
    meta_files = _metadata_files(folder) if metadata else []
    candidates += [f for f in meta_files if f not in candidates]
    compared = set(candidates) if by_content else set(meta_files)

    result = TransferResult(dest=dest)

    if not candidates:
        log.warning("Nothing to transfer from %s", folder)
        return result
    # (source, destination path, the name the result reports it by)
    plan = [
        (f, *_target(folder, dest, f, metadata=f in meta_files)) for f in candidates
    ]

    if dry_run:
        for f, target, label in plan:
            if f.exists() and _should_skip(f, target, by_content=f in compared):
                result.skipped.append(label)
            else:
                log.info("[dry-run] transfer: %s \N{RIGHTWARDS ARROW} %s", f, target)
                result.copied.append(label)
        return result

    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log.error("Could not create destination directory %s: %s", dest, e)
        result.failed.extend(label for _f, _target_path, label in plan)
        return result

    n = len(plan)
    for idx, (f, target, label) in enumerate(plan, 1):
        try:
            if _should_skip(f, target, by_content=f in compared):
                result.skipped.append(label)  # counted, not logged per file
                continue
            # The metadata subfolder, when the recording has one.
            target.parent.mkdir(parents=True, exist_ok=True)
            size, start = f.stat().st_size, time.monotonic()
            if _copy_one(f, target, idx, n, verify=verify, on_progress=on_progress):
                log.info(
                    "Transfer: %s \N{RIGHTWARDS ARROW} %s (%.1f MB in %.0f s)",
                    label,
                    dest,
                    size / 1e6,
                    time.monotonic() - start,
                )
                result.copied.append(label)
            else:
                log.error(
                    "Transfer: %s failed verification \N{EM DASH} not copied", label
                )
                result.failed.append(label)
        except OSError as e:
            log.error("Failed to transfer %s: %s", f, e)
            result.failed.append(label)

    return result


def transfer_tree(
    src_dir: Path,
    dest_dir: Path,
    *,
    dry_run: bool = False,
    verify: bool = True,
    by_content: bool = False,
    on_progress: TransferCallback | None = None,
    exclude: frozenset[Path] = frozenset(),
) -> TransferResult:
    """Copy every file under *src_dir* (but *exclude*) to the same relative
    path under *dest_dir*, as `transfer_folder` copies one (atomic, verified,
    skipped when already there): for a whole acquisition folder a plugin's
    processing step transfers, such as a microscope's.
    """
    files = sorted(p for p in src_dir.rglob("*") if p.is_file() and p not in exclude)
    result = TransferResult(dest=dest_dir)
    if not files:
        log.warning("Nothing to transfer from %s", src_dir)
        return result
    n = len(files)
    for idx, f in enumerate(files, 1):
        label = f.relative_to(src_dir).as_posix()
        target = dest_dir / label
        try:
            if _should_skip(f, target, by_content=by_content):
                result.skipped.append(label)
            elif dry_run:
                log.info("[dry-run] transfer: %s \N{RIGHTWARDS ARROW} %s", f, target)
                result.copied.append(label)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                if _copy_one(f, target, idx, n, verify=verify, on_progress=on_progress):
                    result.copied.append(label)
                else:
                    log.error(
                        "Transfer: %s failed verification \N{EM DASH} not copied",
                        label,
                    )
                    result.failed.append(label)
        except OSError as e:
            log.error("Failed to transfer %s: %s", f, e)
            result.failed.append(label)
    if result.copied and not dry_run:
        log.info(
            "Transfer: %s \N{RIGHTWARDS ARROW} %s (%d file(s))",
            src_dir.name,
            dest_dir,
            len(result.copied),
        )
    return result
