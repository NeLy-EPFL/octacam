"""2P data on the share is deleted only once all of it is at the destination.

With `delete_share_data` on, the share holds the one copy of the images until a run
has made another: these cases run days of takes through `octacam process` and check
that every file (every frame, once stacked) still exists somewhere.
"""

import builtins
import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from octacam import session_cache
from octacam.cli import app
from octacam.plugins.twophoton import tiff
from octacam.plugins.twophoton.copying import (
    CopyMode,
    copy_twophoton_folder,
    listing,
    remove_sources,
)
from octacam.plugins.twophoton.layout import DELETING_SUFFIX
from octacam.plugins.twophoton.matching import (
    classify_twophoton_folder,
    discover_twophoton_folders,
)
from octacam.plugins.twophoton.verify import compare

h5py = pytest.importorskip("h5py")
tifffile = pytest.importorskip("tifffile")
import numpy as np

runner = CliRunner()

FPS = 100
RATE_HZ = 1000  # of the synthetic episodes
# Mid-morning of a day long settled: every take of a test falls on that date.
MORNING = time.mktime((2026, 10, 14, 9, 0, 0, 0, 0, -1))
DAY = "261014_exp"
DELETING = CopyMode(verify=True, by_content=True, dry_run=False)
VERIFY_ALL = ("verify", "--delete", "--all")


def _date(path: Path, start: float) -> None:
    for p in [*path.iterdir(), path]:
        os.utime(p, (start, start))


class Rig:
    """A 2P share, a destination and the takes recorded here, all with deletion
    on. Every frame and episode it writes has content of its own.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.share = tmp_path / "share"
        self.dest = tmp_path / "dest"
        self.rec = tmp_path / "rec"
        self.config = tmp_path / "rig"
        self.share.mkdir()
        self.config.mkdir()
        (self.config / "octacam_config.toml").write_text(self._toml())
        self._serial = 0
        # What was ever acquired: {content digest: where it was written}.
        self.acquired: dict[str, str] = {}

    def _toml(self) -> str:
        return (
            f'[transfer]\ndirectory = "{self.dest.as_posix()}"\n'
            "checksum = true\ndelete_after_transfer = true\n"
            '[[plugins]]\nname = "twophoton"\n[plugins.options]\n'
            f'source = "{self.share.as_posix()}"\ndelete_share_data = true\n'
            "settle_s = 60\nrender_synced_video = false\nrender_zstack_mip = false\n"
        )

    def take(self, name: str, start: float, frames: int = 500) -> Path:
        folder = self.rec / DAY / "Fly1" / name
        folder.mkdir(parents=True)
        (folder / "camera_LF.mp4").write_bytes(b"video of " + name.encode())
        (folder / "octacam_config.toml").write_text(self._toml())
        summary = {
            "start_time_ns": int(start * 1e9),
            "first_frame_time_ns": int(start * 1e9),
            "duration_s": frames / FPS,
            "completed": True,
            "relative_directory": f"{DAY}/Fly1/{name}",
            "plugins": {"twophoton": {"armed": True}},
            "cameras": [{"name": "camera_LF", "frames": frames, "fps": FPS}],
        }
        (folder / "recording_summary.json").write_text(json.dumps(summary))
        session_cache.record_recording(folder, name)
        return folder

    def sync(
        self, name: str, start: float, captures=((1.0, 500),), images: int = 20
    ) -> Path:
        """A ThorSync episode with a capture at each `(offset, camera pulses)`."""
        folder = self.share / "exp" / name
        folder.mkdir(parents=True)
        total = int((captures[-1][0] + captures[-1][1] / FPS + 1) * RATE_HZ)
        lines = {
            line: np.zeros((total, 1), np.uint32)
            for line in ("CaptureOn", "Cameras", "FrameOut")
        }
        for offset_s, pulses in captures:
            first, length = int(offset_s * RATE_HZ), pulses * RATE_HZ // FPS
            lines["CaptureOn"][first : first + length] = 1
            lines["Cameras"][first + 2 : first + length : RATE_HZ // FPS] = 1
            lines["FrameOut"][first + 3 : first + length : length // images] = 1
        with h5py.File(folder / "Episode001.h5", "w") as f:
            group = f.create_group("DI")
            for line, data in lines.items():
                group[line] = data
            self._serial += 1
            group["serial"] = self._serial
        (folder / "ThorRealTimeDataSettings.xml").write_text(
            f'<S n="{name}"><AcquireBoard active="1" duration="0">'
            f'<SampleRate enable="1" rate="{RATE_HZ}"/></AcquireBoard></S>'
        )
        _date(folder, start)
        written = start + total / RATE_HZ
        os.utime(folder / "Episode001.h5", (written, written))
        return self._acquire(folder)

    def images(self, name: str, start: float, frames: int = 20) -> Path:
        folder = self.share / "exp" / name
        folder.mkdir(parents=True)
        (folder / "Experiment.xml").write_text(
            f'<ThorImageExperiment><Date date="" uTime="{int(start)}" />'
            '<Wavelengths><Wavelength name="ChanA" /></Wavelengths>'
            '<ZStage steps="1" enable="0" />'
            f'<Timelapse timepoints="{frames}" /></ThorImageExperiment>'
        )
        for i in range(1, frames + 1):
            self._serial += 1
            tifffile.imwrite(
                folder / f"ChanA_001_001_001_{i:03d}.tif",
                np.full((16, 16), self._serial, np.uint16),
            )
        _date(folder, start)
        return self._acquire(folder)

    def _acquire(self, folder: Path) -> Path:
        for path in folder.iterdir():
            for digest in _contents(path):
                self.acquired[digest] = str(path.relative_to(self.share))
        return folder

    def process(self, *takes: Path | str):
        args = ["process", *map(str, takes), "--no-transcode", "--no-grid"]
        return runner.invoke(app, args)

    def command(self, name: str, *args: str):
        return runner.invoke(
            app, ["twophoton", name, "--config", str(self.config), *args]
        )

    def assert_nothing_lost(self) -> None:
        left = {
            digest
            for root in (self.share, self.dest)
            for path in root.rglob("*")
            if path.is_file()
            for digest in _contents(path)
        }
        lost = [where for digest, where in self.acquired.items() if digest not in left]
        assert not lost

    def on_share(self) -> set[str]:
        return {p.name for p in self.share.glob("*/*")}

    def pairs(self) -> dict[float, set[str]]:
        """{take start: the 2P folders in its `2P/`}, over the destination."""
        found = {}
        for path in self.dest.rglob("recording_summary.json"):
            start = json.loads(path.read_text())["start_time_ns"] / 1e9
            assert start not in found
            found[start] = {p.name for p in (path.parent / "2P").glob("*")}
        return found


def _contents(path: Path) -> list[str]:
    """Digests of what *path* holds: its pages for a TIFF, else its bytes."""
    if path.suffix == ".tif":
        with tifffile.TiffFile(path) as tf:
            pages = [page.asarray().tobytes() for page in tf.pages]
        return [hashlib.sha256(page).hexdigest() for page in pages]
    return [hashlib.sha256(path.read_bytes()).hexdigest()]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("OCTACAM_CACHE_DIR", str(tmp_path / "cache"))
    return Rig(tmp_path)


@contextlib.contextmanager
def _outage(root: Path, first: int, length: int = 3):
    """The share at *root* is down ("Host is down") for the calls *first* to
    *first* + *length* - 1 that list, stat or open something there. Yields the
    count of such calls so far.
    """
    calls = [0]
    prefix = str(root)

    def guarded(real):
        def call(path=".", *args, **kwargs):
            if isinstance(path, str | os.PathLike) and str(path).startswith(prefix):
                calls[0] += 1
                if first <= calls[0] < first + length:
                    raise OSError(errno.EHOSTDOWN, "Host is down", str(path))
            return real(path, *args, **kwargs)

        return call

    with pytest.MonkeyPatch.context() as patch:
        for name in ("scandir", "stat", "lstat", "listdir", "open"):
            patch.setattr(os, name, guarded(getattr(os, name)))
        patch.setattr(io, "open", guarded(io.open))
        patch.setattr(builtins, "open", guarded(builtins.open))
        yield calls


@pytest.mark.parametrize("fails_at", [None, 1, 40, 90, 150, 220, 300, 400, 500, 650])
def test_a_day_of_takes_loses_nothing(rig, fails_at):
    # ThorSync off for take 1, one episode for takes 2 and 3, an anatomical stack
    # without a take, a take recorded but not processed yet, a share that goes down
    # somewhere in the first run, and a name used again once the share was cleared.
    starts = [MORNING + k * 330 for k in range(5)]
    takes = [rig.take(f"{k + 1:03d}", start) for k, start in enumerate(starts[:4])]
    rig.images("Fly1_Zstack", MORNING - 900, frames=6)
    for k, start in enumerate(starts[:4], 1):
        rig.images(f"Fly1_{k:03d}", start)
    rig.sync("SyncData002", starts[1] - 1, captures=((1.0, 500), (331.0, 500)))
    rig.sync("SyncData004", starts[3] - 1)

    outage = contextlib.nullcontext()
    if fails_at is not None:
        outage = _outage(rig.share, fails_at)
    with outage as calls:
        first = rig.process(*takes[:3])
    assert calls is None or calls[0] >= fails_at, "the outage never came"
    rig.assert_nothing_lost()
    if fails_at is None:
        assert first.exit_code == 0, first.output
        assert rig.on_share() == {"Fly1_004", "SyncData004"}  # of the waiting take

    # The share is back: what is left is processed, the waiting take with it.
    again = rig.process(*(t for t in takes if t.exists()))
    assert again.exit_code == 0, again.output
    rig.assert_nothing_lost()
    # A folder that could not be read when it was to be deleted stayed.
    assert rig.command(*VERIFY_ALL).exit_code == 0
    rig.assert_nothing_lost()
    assert rig.on_share() == set()
    assert rig.pairs() == {
        starts[0]: {"Fly1_001"},
        starts[1]: {"Fly1_002", "SyncData002"},
        starts[2]: {"Fly1_003", "SyncData002"},
        starts[3]: {"Fly1_004", "SyncData004"},
    }
    assert not any(t.exists() for t in takes)

    # The cleared share gives the names out again.
    last = rig.take("005", starts[4])
    rig.images("Fly1_001", starts[4])
    rig.sync("SyncData002", starts[4] - 1)
    rig.images("Fly1_Zstack", MORNING + 3600, frames=6)
    result = rig.process(last)
    assert result.exit_code == 0, result.output
    rig.assert_nothing_lost()
    assert rig.on_share() == set()
    assert rig.pairs()[starts[4]] == {"Fly1_001", "SyncData002"}


@pytest.mark.parametrize("kind", ["images", "sync"])
@pytest.mark.parametrize("length", [1, 4])
def test_the_share_going_down_during_a_copy_never_passes_for_verified(
    rig, kind, length
):
    # Wherever it does: a folder that cannot be listed looked empty, and an empty one
    # was verified. The next run finishes the copy.
    source = (
        rig.images("Fly1", MORNING, frames=3)
        if kind == "images"
        else rig.sync("SyncData001", MORNING)
    )
    (source / "ROIs").mkdir()
    (source / "ROIs" / "mask.roi").write_text("a file one level down")
    folder = classify_twophoton_folder(source)
    assert folder is not None
    at, calls = 0, [0]
    while calls[0] >= at:
        at += 1
        dest = rig.dest / str(at)
        with _outage(rig.share, at, length) as calls:
            result = copy_twophoton_folder(folder, dest, DELETING)
        assert bool(result.verified) != bool(result.failed)
        if result.verified:
            assert compare(source, dest, listing(source)) == []
        result = copy_twophoton_folder(folder, dest, DELETING)
        assert result.verified == listing(source)
        assert not result.failed
        assert compare(source, dest, listing(source)) == []


@pytest.mark.parametrize("kind", ["images", "sync"])
def test_a_name_used_again_never_replaces_the_first_acquisition(rig, kind):
    # Filed in the generic bucket, deleted on the share, and acquired again under
    # the same name the same day: both must be kept, and found again.
    acquire = getattr(rig, kind)
    name = "Test_Zstack" if kind == "images" else "SyncData277"
    acquire(name, MORNING)
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == set()
    acquire(name, MORNING + 1800)
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == set()
    rig.assert_nothing_lost()
    copies = [p for p in rig.dest.glob("2p_only/exp/*/*") if p.name == name]
    assert [p.parent.name for p in sorted(copies)] == ["261014", "261014_093000"]


def test_the_share_going_down_while_verifying_deletes_nothing(rig):
    # `verify --delete` compares a new acquisition under a name the destination
    # has, while the share comes and goes.
    rig.sync("SyncData001", MORNING)
    rig.images("Fly1_Zstack", MORNING, frames=3)
    assert rig.command("sweep").exit_code == 0
    rig.sync("SyncData001", MORNING + 7200)
    rig.images("Fly1_Zstack", MORNING + 7200, frames=3)
    at = 1
    while True:
        with _outage(rig.share, at) as calls:
            rig.command(*VERIFY_ALL)
        assert rig.on_share() == {"SyncData001", "Fly1_Zstack"}
        if calls[0] < at:
            break
        at += 3
    assert at > 20  # it did go down everywhere


def test_a_copy_never_goes_into_another_acquisition(rig):
    first = classify_twophoton_folder(rig.images("Fly1", MORNING))
    assert first is not None
    dest = rig.dest / "Fly1"
    assert not copy_twophoton_folder(first, dest, DELETING).failed
    shutil.rmtree(first.path)
    # A folder that is gone has not been copied, whatever the destination holds.
    assert copy_twophoton_folder(first, dest, DELETING).failed == ["Fly1"]
    second = classify_twophoton_folder(rig.images("Fly1", MORNING + 60))
    assert second is not None
    result = copy_twophoton_folder(second, dest, DELETING)
    assert result.failed == ["Fly1"]
    assert not result.verified
    rig.assert_nothing_lost()


def test_a_folder_that_changed_since_it_was_compared_stays(rig, caplog):
    folder = rig.sync("SyncData001", MORNING)
    compared = listing(folder)
    (folder / "notes.txt").write_text("added while the copy was compared")
    remove_sources({folder: compared}, rig.share)
    assert folder.is_dir()
    assert "its files changed since" in caplog.text


def test_a_delete_cut_short_is_finished_by_the_next_sweep(rig, monkeypatch):
    # A file open on the 2P PC stops the delete halfway. The remainder is no
    # acquisition: a sweep that took it for one would copy it again.
    rig.images("Fly1_Zstack", MORNING)
    real = os.unlink

    def busy(path, *args, **kwargs):
        if str(path).endswith("_010.tif"):
            raise OSError(errno.EBUSY, "Device or resource busy", str(path))
        real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", busy)
    assert rig.command("sweep").exit_code == 0
    monkeypatch.undo()
    assert rig.on_share() == {f"Fly1_Zstack{DELETING_SUFFIX}"}
    assert discover_twophoton_folders(rig.share) == []
    result = rig.command("sweep")
    assert result.exit_code == 0
    assert "nothing new and settled" in result.output
    assert rig.on_share() == set()
    rig.assert_nothing_lost()


@pytest.mark.parametrize("command", [("sweep",), ("process",)])
def test_a_2p_only_copy_cut_short_is_finished(rig, monkeypatch, command):
    # Canceled while stacking: Experiment.xml alone at the destination made every
    # later run say there was nothing new.
    def canceled(*args, **kwargs):
        raise KeyboardInterrupt

    rig.images("Fly1_Zstack", MORNING)
    with monkeypatch.context() as patch:
        patch.setattr(tiff, "assemble_channel_stack", canceled)
        rig.command("sweep")
    (copy,) = rig.dest.glob("2p_only/exp/261014/*")
    assert [p.name for p in copy.iterdir()] == ["Experiment.xml"]
    if command == ("process",):
        result = rig.process(rig.take("001", MORNING + 5000))
    else:
        result = rig.command(*command)
    assert result.exit_code == 0, result.output
    assert rig.on_share() == set()
    assert (copy / "ChanA.tif").is_file()
    rig.assert_nothing_lost()


def test_the_frames_of_a_failed_fallback_do_not_stay_beside_the_stack(rig, monkeypatch):
    # Beside a finished stack they counted twice, and `reassemble` replaced the
    # stack by these few.
    folder = classify_twophoton_folder(rig.images("Fly1", MORNING))
    assert folder is not None
    dest = rig.dest / "Fly1"
    with monkeypatch.context() as patch:
        patch.setattr(
            tiff,
            "assemble_channel_stack",
            lambda *args, **kwargs: tiff.AssembleResult(ok=False, error="disk full"),
        )
        assert not copy_twophoton_folder(folder, dest, DELETING).failed
    assert len(list(dest.glob("ChanA_*.tif"))) == 20
    os.utime(folder.path / "Experiment.xml")  # the copy is made afresh
    assert not copy_twophoton_folder(folder, dest, DELETING).failed
    assert sorted(p.name for p in dest.glob("*.tif")) == ["ChanA.tif"]


def test_a_longer_stack_is_never_replaced(rig):
    # Frames deleted by hand on the share: the copy holds more than is left.
    source = rig.images("Fly1", MORNING)
    folder = classify_twophoton_folder(source)
    assert folder is not None
    dest = rig.dest / "Fly1"
    assert not copy_twophoton_folder(folder, dest, DELETING).failed
    for frame in sorted(source.glob("ChanA_*.tif"))[5:]:
        frame.unlink()
    result = copy_twophoton_folder(folder, dest, DELETING)
    assert result.failed == ["ChanA.tif"]
    assert not result.verified
    rig.assert_nothing_lost()


def test_a_pairing_that_failed_is_never_finished_in_part(rig, monkeypatch):
    # Its images failed to copy: the sweep of the same run, or of the next, must not
    # pair the take with the shared episode alone and forget them.
    from octacam.plugins.twophoton import copying

    first = rig.take("001", MORNING)
    second = rig.take("002", MORNING + 330)
    rig.images("Fly1_Zstack", MORNING - 900, frames=3)
    rig.sync("SyncData001", MORNING - 1, captures=((1.0, 500), (331.0, 500)))
    for k, start in ((1, MORNING), (2, MORNING + 330)):
        rig.images(f"Fly1_{k:03d}", start)
    real = copying.transfer_folder

    def failing(src, dest, *args, **kwargs):
        result = real(src, dest, *args, **kwargs)
        if src.name == "Fly1_002":
            result.failed.append("Experiment.xml")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(copying, "transfer_folder", failing)
        assert rig.process(first, second).exit_code == 1
    assert {"SyncData001", "Fly1_002"} <= rig.on_share()
    result = rig.process(first, second)
    assert result.exit_code == 0, result.output
    assert rig.on_share() == set()
    record = json.loads(
        next(
            p
            for p in rig.dest.rglob("twophoton_match.json")
            if "Fly1_002" in p.read_text()
        ).read_text()
    )
    assert {e["path"] for e in record["matched"]} == {
        "exp/SyncData001",
        "exp/Fly1_002",
    }
    assert "complete" not in record


def test_a_reused_name_is_not_taken_for_a_kept_take_s_data(rig):
    # A local take kept after its transfer claims the acquisition it was paired
    # with, not whatever has that name on the share by now.
    take = rig.take("001", MORNING)
    rig.sync("SyncData202", MORNING - 1)
    assert rig.process(take, "--no-delete-after-transfer").exit_code == 0
    shutil.rmtree(rig.share / "exp" / "SyncData202")
    rig.sync("SyncData202", MORNING + 9 * 86400)
    assert rig.command("sweep").exit_code == 0
    assert (rig.dest / "2p_only/exp/261023/SyncData202/Episode001.h5").is_file()
    rig.assert_nothing_lost()
