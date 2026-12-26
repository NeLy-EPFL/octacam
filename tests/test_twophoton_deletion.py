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
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from octacam import session_cache
from octacam.cli import app
from octacam.plugins.twophoton import tiff
from octacam.plugins.twophoton.copying import (
    COMPLETE_MARKER,
    CopyMode,
    copy_twophoton_folder,
    finish_pairing,
    listing,
    remove_sources,
)
from octacam.plugins.twophoton.layout import DELETING_SUFFIX, share_clock_s
from octacam.plugins.twophoton.matching import (
    classify_twophoton_folder,
    discover_twophoton_folders,
)
from octacam.plugins.twophoton.sweep import one_run_at_a_time
from octacam.plugins.twophoton.verify import compare
from octacam.recording_format import hold_summary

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
        self.clock_s: float | None = 0.0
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

    def keep_share_data(self) -> None:
        """Turn `delete_share_data` off, for the takes to come too."""
        text = self._toml().replace("share_data = true", "share_data = false")
        self._toml = lambda: text
        (self.config / "octacam_config.toml").write_text(text)

    def set_clock(self, ahead_s: float | None) -> None:
        """The 2P PC's clock as octacam measures it. The dates it gives are up to
        each test.
        """
        self.clock_s = ahead_s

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
    rig = Rig(tmp_path)
    monkeypatch.setattr(
        "octacam.plugins.twophoton.nas.share_clock_s", lambda _share: rig.clock_s
    )
    return rig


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
    remove_sources({folder: (compared, rig.dest)}, rig.share)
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
    assert copy_twophoton_folder(folder, dest, DELETING).verified  # these are in it
    rig.assert_nothing_lost()
    tifffile.imwrite(source / "ChanA_001_001_001_003.tif", np.zeros((16, 16), "u2"))
    result = copy_twophoton_folder(folder, dest, DELETING)
    assert result.failed == ["ChanA.tif"]
    assert not result.verified
    with tifffile.TiffFile(dest / "ChanA.tif") as tf:
        assert len(tf.pages) == 20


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
    assert not first.exists()  # all of its data is there
    result = rig.process(second)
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


@pytest.mark.parametrize("ends", [False, True])
def test_a_take_being_recorded_keeps_its_2p_data(rig, monkeypatch, ends):
    # Take 2 was running when `process` of take 1 looked for takes that wait, and its
    # data was filed as nobody's, then deleted. It may also end while take 1 copies.
    from octacam.plugins.twophoton import copying

    first, second = rig.take("001", MORNING), rig.take("002", MORNING + 330)
    for k, start in enumerate((MORNING, MORNING + 330), 1):
        rig.sync(f"SyncData{k:03d}", start - 1)
        rig.images(f"Fly1_{k:03d}", start)
    path = second / "recording_summary.json"
    summary = {**json.loads(path.read_text()), "schema_version": 5}
    final = json.dumps(summary)
    running = {**summary, "provisional": True, "completed": None}
    del running["plugins"]  # written at the end
    path.write_text(json.dumps(running))
    held = hold_summary(second)
    assert held is not None

    def pair(*args, **kwargs):
        if ends:
            held.close()
            path.write_text(final)
        return finish_pairing(*args, **kwargs)

    with monkeypatch.context() as patch, held:
        patch.setattr(copying, "finish_pairing", pair)
        assert rig.process(first).exit_code == 0
    assert rig.on_share() == {"SyncData002", "Fly1_002"}
    path.write_text(final)
    assert rig.process(second).exit_code == 0
    assert rig.pairs()[MORNING + 330] == {"SyncData002", "Fly1_002"}
    rig.assert_nothing_lost()


def test_a_folder_written_to_during_its_copy_is_not_complete(rig, monkeypatch):
    # ThorImage was still writing: the copy of the first half passed for the whole.
    source = rig.images("Fly1_Zstack", MORNING, frames=20)
    later = {p: p.read_bytes() for p in sorted(source.glob("ChanA_*.tif"))[10:]}
    for frame in later:
        frame.unlink()
    real = tiff.assemble_channel_stack

    def assemble(*args, **kwargs):
        for frame, data in later.items():
            frame.write_bytes(data)
        return real(*args, **kwargs)

    folder = classify_twophoton_folder(source)
    assert folder is not None
    dest = rig.dest / "Fly1_Zstack"
    with monkeypatch.context() as patch:
        patch.setattr(tiff, "assemble_channel_stack", assemble)
        result = copy_twophoton_folder(folder, dest, DELETING)
    assert result.failed == ["Fly1_Zstack"]
    assert not result.verified
    assert not (dest / COMPLETE_MARKER).exists()
    assert copy_twophoton_folder(folder, dest, DELETING).verified
    shutil.rmtree(source)
    rig.assert_nothing_lost()


def test_a_copy_of_half_a_folder_is_finished_by_the_next_sweep(rig):
    # Such copies exist, with their marker: "nothing new" for every later sweep.
    rig.keep_share_data()
    source = rig.images("Fly1_Zstack", MORNING, frames=20)
    later = rig.share.parent / "later"
    later.mkdir()
    for frame in sorted(source.glob("ChanA_*.tif"))[10:]:
        frame.rename(later / frame.name)
    assert rig.command("sweep").exit_code == 0
    for frame in later.iterdir():
        frame.rename(source / frame.name)
    assert rig.command("sweep").exit_code == 0
    shutil.rmtree(source)
    rig.assert_nothing_lost()


def test_a_slow_clock_does_not_make_a_running_acquisition_look_settled(rig):
    # The 2P PC is 10 min behind: what it writes now looks 10 min old here.
    rig.set_clock(-600.0)
    now = time.time()
    rig.images("Fly1_Zstack", now - 600)
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == {"Fly1_Zstack"}
    takes = []
    for k, start in enumerate((now - 5000, now - 4000), 1):
        takes.append(rig.take(f"{k:03d}", start))
        rig.sync(f"SyncData{k:03d}", start - 601)
        rig.images(f"Fly1_{k:03d}", start - 600)
    result = rig.process(*takes)
    assert result.exit_code == 0, result.output
    assert rig.on_share() == {"Fly1_Zstack"}
    rig.set_clock(None)  # no file can be made there: the pairs tell
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == {"Fly1_Zstack"}


def test_a_killed_copy_of_an_episode_is_finished(rig):
    # What it left half-written made every later comparison fail.
    take = rig.take("001", MORNING)
    rig.sync("SyncData001", MORNING - 1)
    rig.images("Fly1", MORNING)
    left = rig.dest / DAY / "Fly1/001/2P/SyncData001"
    left.mkdir(parents=True)
    (left / ".Episode001.h5.octacam-part.41.0a1b").write_bytes(b"the first half")
    result = rig.process(take)
    assert result.exit_code == 0, result.output
    assert rig.on_share() == set()
    assert not list(rig.dest.rglob("*octacam-part*"))
    assert rig.pairs() == {MORNING: {"SyncData001", "Fly1"}}


def test_verify_delete_keeps_an_episode_another_take_waits_for(rig):
    first, second = rig.take("001", MORNING), rig.take("002", MORNING + 60)
    rig.sync("SyncData001", MORNING - 1, captures=((1.0, 500), (61.0, 500)))
    rig.images("Fly1", MORNING)
    rig.images("Fly1_001", MORNING + 60)
    assert rig.process(first).exit_code == 0
    result = rig.command(*VERIFY_ALL)
    assert result.exit_code == 0
    assert "which is not paired yet" in " ".join(result.output.split())
    assert "SyncData001" in rig.on_share()
    assert rig.process(second).exit_code == 0
    assert rig.pairs()[MORNING + 60] == {"SyncData001", "Fly1_001"}
    assert rig.on_share() == set()


def test_an_episode_that_does_not_fit_a_take_is_named(rig):
    # Take 2's capture has 4 pulses more than its frames: it is paired by time, and was
    # told that ThorSync was not ticked. The episode is with take 1.
    takes = [rig.take("001", MORNING), rig.take("002", MORNING + 60)]
    rig.sync("SyncData001", MORNING - 1, captures=((1.0, 500), (61.0, 504)))
    rig.images("Fly1", MORNING)
    rig.images("Fly1_001", MORNING + 60)
    result = rig.process(*takes)
    assert result.exit_code == 0
    assert "SyncData001 ran then, but has no" in " ".join(result.output.split())
    assert rig.pairs() == {
        MORNING: {"SyncData001", "Fly1"},
        MORNING + 60: {"Fly1_001"},
    }
    assert rig.on_share() == set()


def test_an_episode_kept_for_a_deleted_take_goes_with_the_next_run(rig):
    first, second = rig.take("001", MORNING), rig.take("002", MORNING + 60)
    rig.sync("SyncData001", MORNING - 1, captures=((1.0, 500), (61.0, 500)))
    rig.images("Fly1", MORNING)
    assert rig.process(first).exit_code == 0
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == {"SyncData001"}
    shutil.rmtree(second)
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == set()
    rig.assert_nothing_lost()


def test_an_episode_a_take_recorded_meanwhile_needs_stays(rig, monkeypatch):
    # Take 2 was recorded while the data of an earlier one was copied, and the list
    # of takes that wait was from before.
    from octacam.plugins.twophoton import copying

    zero = rig.take("000", MORNING - 900)
    rig.sync("SyncData000", MORNING - 901)
    first = rig.take("001", MORNING)
    rig.images("Fly1_001", MORNING)
    rig.sync("SyncData001", MORNING - 1, captures=((1.0, 500), (601.0, 500)))
    later = []

    def pair(take, *args, **kwargs):
        if take == zero:
            later.append(rig.take("002", MORNING + 600))
            rig.images("Fly1_002", MORNING + 600)
        return finish_pairing(take, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(copying, "finish_pairing", pair)
        assert rig.process(zero, first).exit_code == 0
    assert rig.on_share() == {"SyncData001", "Fly1_002"}
    assert rig.process(*later).exit_code == 0
    assert rig.pairs()[MORNING + 600] == {"SyncData001", "Fly1_002"}
    assert rig.on_share() == set()


@pytest.mark.parametrize("clock_s", [None, 0.0, 600.0])
def test_takes_processed_one_by_one_get_their_own_data(rig, clock_s):
    # The 2P PC is 10 min ahead. The clock is not known, was set right since, or is
    # known. Each take's data went to the next one ("100 s earlier").
    rig.set_clock(clock_s)
    starts = [MORNING + k * 700 for k in range(3)]
    for k, start in enumerate(starts, 1):
        take = rig.take(f"{k:03d}", start, 39_400)
        rig.sync(f"SyncData{k:03d}", start + 599, captures=((1.0, 39_400),))
        rig.images(f"Fly1_{k:03d}", start + 600)
        assert rig.process(take).exit_code == 0
        if clock_s or k > 1:
            assert rig.on_share() == set()
    assert rig.pairs() == {
        start: {f"SyncData{k:03d}", f"Fly1_{k:03d}"}
        for k, start in enumerate(starts, 1)
    }


def test_the_data_of_a_take_that_waits_is_known_by_the_other_clock(rig):
    # A minute apart: take 2's data was nobody's, and filed.
    rig.set_clock(60.0)
    takes = [rig.take(f"{k:03d}", MORNING + k * 700) for k in (1, 2)]
    for k in (1, 2):
        rig.sync(f"SyncData{k:03d}", MORNING + k * 700 + 59)
        rig.images(f"Fly1_{k:03d}", MORNING + k * 700 + 60)
    assert rig.process(takes[0]).exit_code == 0
    assert rig.on_share() == {"SyncData002", "Fly1_002"}
    assert rig.process(takes[1]).exit_code == 0
    assert rig.pairs()[MORNING + 1400] == {"SyncData002", "Fly1_002"}


@pytest.mark.parametrize("thorsync", [True, False])
def test_takes_after_the_clock_was_set_right_get_their_data(rig, thorsync):
    # The pair from before says that it is a minute ahead, which octacam asked to
    # change. Take 3's data was held for nobody, and filed without it.
    rig.set_clock(60.0)
    first = rig.take("001", MORNING)
    rig.sync("SyncData001", MORNING + 59)
    rig.images("Fly1_001", MORNING + 60)
    assert rig.process(first).exit_code == 0
    rig.set_clock(0.0)
    starts = {k: MORNING + 1000 + k * 200 for k in (2, 3)}
    takes = {k: rig.take(f"00{k}", start) for k, start in starts.items()}
    for k, start in starts.items():
        if thorsync:
            rig.sync(f"SyncData00{k}", start - 1)
        rig.images(f"Fly1_00{k}", start)
    for k, start in starts.items():
        assert rig.process(takes[k]).exit_code == 0
        episode = {f"SyncData00{k}"} if thorsync else set()
        assert rig.pairs()[start] == {f"Fly1_00{k}"} | episode
    assert rig.on_share() == set()


def test_a_folder_of_no_take_whose_delete_failed_goes_with_the_next_run(
    rig, monkeypatch
):
    from octacam.plugins.twophoton import sweep

    rig.images("Fly1_Zstack", MORNING)
    with monkeypatch.context() as patch:  # a file of it is open on the 2P PC
        patch.setattr(sweep, "remove_sources", lambda *args: None)
        assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == {"Fly1_Zstack"}
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == set()
    rig.assert_nothing_lost()


def test_a_take_without_thorsync_gets_its_images_by_the_other_clock(rig):
    # 11 s is too far for the start times alone (5 s).
    rig.set_clock(-11.0)
    take = rig.take("001", MORNING)
    rig.images("Fly1", MORNING - 11)
    assert rig.process(take).exit_code == 0
    assert rig.pairs() == {MORNING: {"Fly1"}}


def test_the_share_s_clock_is_measured_by_a_file_that_is_gone_again(tmp_path):
    ahead_s = share_clock_s(tmp_path)
    assert ahead_s is not None
    assert abs(ahead_s) < 1
    assert not list(tmp_path.iterdir())
    assert share_clock_s(tmp_path / "not mounted") is None


def test_a_pairing_that_cannot_be_recorded_has_failed(rig, monkeypatch):
    # The recording disk is full. Without its record the take is nobody's, and its
    # 2P data at the destination nobody's too: nothing may be deleted.
    from octacam.plugins.twophoton import takes

    take = rig.take("001", MORNING)
    rig.sync("SyncData001", MORNING - 1)
    rig.images("Fly1", MORNING)

    def full(path, text):
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(takes, "atomic_write_text", full)
        assert rig.process(take).exit_code == 1
    assert take.is_dir()
    assert rig.on_share() == {"SyncData001", "Fly1"}
    assert rig.process(take).exit_code == 0
    assert rig.pairs() == {MORNING: {"SyncData001", "Fly1"}}
    assert rig.on_share() == set()


def test_two_runs_never_copy_2p_data_at_once(rig, monkeypatch):
    from octacam.plugins.twophoton import copying

    take = rig.take("001", MORNING)
    rig.sync("SyncData001", MORNING - 1)
    run = threading.Thread(target=rig.process, args=(take,))
    with one_run_at_a_time():
        run.start()
        run.join(1.5)
        assert run.is_alive()
        assert rig.on_share() == {"SyncData001"}
    run.join(30)
    assert rig.on_share() == set()

    # On another computer it can still happen: the other run finished the take. A
    # note written now would make a recording folder of it again.
    take = rig.take("002", MORNING + 330)
    rig.sync("SyncData002", MORNING + 329)

    def finished_elsewhere(*args, **kwargs):
        shutil.rmtree(take)
        return finish_pairing(*args, **kwargs)

    monkeypatch.setattr(copying, "finish_pairing", finished_elsewhere)
    assert rig.process(take).exit_code == 1
    assert not take.exists()


def test_a_delete_is_not_finished_when_the_copy_is_gone(rig, monkeypatch):
    # The share went down right after the rename, and the copy was removed by hand.
    from octacam.plugins.twophoton import copying

    def down(path):
        raise OSError(errno.EHOSTDOWN, "Host is down", str(path))

    folder = rig.images("Fly1_Zstack", MORNING)
    with monkeypatch.context() as patch:
        patch.setattr(copying, "_delete", down)
        rig.command("sweep")
    doomed = folder.with_name(f"Fly1_Zstack{DELETING_SUFFIX}")
    assert rig.on_share() == {doomed.name}
    shutil.rmtree(rig.dest / "2p_only")
    result = rig.command("sweep")
    assert result.exit_code == 0
    assert "rename it to Fly1_Zstack" in " ".join(result.output.split())
    rig.assert_nothing_lost()
    doomed.rename(folder)
    _date(folder, MORNING)
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == set()
    rig.assert_nothing_lost()


def test_a_delete_is_finished_when_the_copy_got_its_number_elsewhere(rig, monkeypatch):
    # A dated destination: the next day's run does not see the copy, and the take was
    # renumbered after the delete.
    text = rig._toml().replace(rig.dest.as_posix(), f"{rig.dest.as_posix()}/%y%m%d")
    rig._toml = lambda: text
    real = os.unlink

    def busy(path, *args, **kwargs):
        if str(path).endswith("_010.tif"):
            raise OSError(errno.EBUSY, "Device or resource busy", str(path))
        real(path, *args, **kwargs)

    for k in (1, 2):
        start = MORNING + k * 86400
        rig.sync(f"SyncData00{k}", start - 1)
        rig.images(f"Fly1_00{k}", start)
        with monkeypatch.context() as patch:
            if k == 1:
                patch.setattr(os, "unlink", busy)
            assert rig.process(rig.take(f"00{k}", start)).exit_code == 0
        left = {f"Fly1_001{DELETING_SUFFIX}"} if k == 1 else set()
        assert rig.on_share() == left
    rig.assert_nothing_lost()


def test_a_take_renumbered_while_its_run_waits_stays_whole(rig, monkeypatch):
    # The run before gave the transferred take its number: the 2P data went to a new
    # folder under the old name, and both the share's and the local copy were deleted.
    from octacam.plugins.twophoton import sweep

    first, second = rig.take("001", MORNING), rig.take("002", MORNING + 700)
    for k, start in ((1, MORNING), (2, MORNING + 700)):
        rig.sync(f"SyncData00{k}", start - 1)
        rig.images(f"Fly1_00{k}", start)
    waits = [first]

    def lock(*args):
        if waits:
            assert rig.process(waits.pop()).exit_code == 0
        return one_run_at_a_time(*args)

    monkeypatch.setattr(sweep, "one_run_at_a_time", lock)
    assert rig.process(second).exit_code == 0
    assert rig.pairs() == {
        MORNING: {"SyncData001", "Fly1_001"},
        MORNING + 700: {"SyncData002", "Fly1_002"},
    }


def test_a_pairing_whose_record_did_not_arrive_is_finished(rig, monkeypatch):
    # The server went away for its record alone: the next run took the images for
    # copied already, and paired the take with the episode only.
    from octacam.plugins.twophoton import copying

    take = rig.take("001", MORNING)
    rig.sync("SyncData001", MORNING - 1)
    rig.images("Fly1", MORNING)
    with monkeypatch.context() as patch:
        patch.setattr(copying, "copy_sidecar", lambda *args: 1)
        assert rig.process(take).exit_code == 1
    assert rig.command("sweep").exit_code == 0
    (record,) = rig.dest.rglob("twophoton_match.json")
    assert len(json.loads(record.read_text())["matched"]) == 2
    assert rig.on_share() == set()


def test_a_dry_run_never_waits_for_another_run(rig):
    rig.sync("SyncData001", MORNING - 1)
    take = rig.take("001", MORNING)
    with one_run_at_a_time():
        run = threading.Thread(target=rig.process, args=(take, "--dry-run"))
        run.start()
        run.join(30)
        assert not run.is_alive()
        assert rig.command("sweep", "--dry-run").exit_code == 0


def test_a_destination_that_does_not_answer_is_not_an_empty_one(rig):
    # Take 1's data, kept on the share, was filed again as nobody's.
    rig.keep_share_data()
    rig.sync("SyncData001", MORNING - 1)
    rig.images("Fly1", MORNING)
    assert rig.process(rig.take("001", MORNING)).exit_code == 0
    real = os.stat

    def stat(path, *args, **kwargs):
        if str(path) == str(rig.dest):
            raise OSError(errno.EHOSTDOWN, "Host is down", str(path))
        return real(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "stat", stat)
        assert rig.command("sweep").exit_code != 0
    assert not (rig.dest / "2p_only").exists()


def test_a_half_deleted_folder_does_not_stop_the_later_runs(rig):
    # An older version's delete was cut short: scattered frames are left on the share.
    # They were put beside the whole stack, and then failed every run.
    source = rig.images("Fly1_Zstack", MORNING - 900)
    assert rig.command("sweep").exit_code == 0
    assert rig.on_share() == set()
    (copy,) = rig.dest.glob("2p_only/exp/261014/*")
    (copy / COMPLETE_MARKER).unlink()
    source.mkdir()
    shutil.copy2(copy / "Experiment.xml", source)
    for page in (3, 4, 9):
        tifffile.imwrite(
            source / f"ChanA_001_001_001_{page:03d}.tif",
            tifffile.imread(copy / "ChanA.tif", key=page - 1),
        )
    _date(source, MORNING - 900)
    take = rig.take("001", MORNING)
    rig.images("Fly1", MORNING)
    result = rig.process(take)
    assert result.exit_code == 0, result.output
    assert rig.on_share() == set()
    assert [p.name for p in copy.glob("*.tif")] == ["ChanA.tif"]
    rig.assert_nothing_lost()


def test_data_of_no_take_that_fails_keeps_no_recording_here(rig):
    # A frame that is not in the longer stack fails each run, until someone looks.
    source = rig.images("Fly1_Zstack", MORNING - 900)
    folder = classify_twophoton_folder(source)
    assert folder is not None
    copy = rig.dest / "2p_only/exp/261014/Fly1_Zstack"
    assert not copy_twophoton_folder(folder, copy, DELETING).failed
    (copy / COMPLETE_MARKER).unlink()
    for frame in sorted(source.glob("ChanA_*.tif"))[:15]:
        frame.unlink()
    tifffile.imwrite(source / "ChanA_001_001_001_020.tif", np.zeros((16, 16), "u2"))
    _date(source, MORNING - 900)
    take = rig.take("001", MORNING)
    rig.images("Fly1", MORNING)
    assert rig.process(take).exit_code == 1
    assert not take.exists()
    assert rig.on_share() == {"Fly1_Zstack"}


def test_reassemble_never_replaces_another_acquisition_s_stack(rig):
    folder = rig.dest / DAY / "Fly1/2P_only/Fly1"
    shutil.copytree(rig.images("Fly1", MORNING, frames=10), folder)
    frames = [tifffile.imread(p) for p in sorted(folder.glob("ChanA_*.tif"))[:5]]
    others = np.full((5, 16, 16), 7777, np.uint16)
    for pages, code in ((others, 1), (np.stack(frames), 0)):
        tifffile.imwrite(folder / "ChanA.tif", pages, metadata={"axes": "TYX"})
        assert rig.command("reassemble", str(folder)).exit_code == code
        with tifffile.TiffFile(folder / "ChanA.tif") as tf:
            assert len(tf.pages) == (5 if code else 10)


def test_two_days_in_one_run_are_filed_once_each(rig):
    # A dated destination makes one target per day; each filed what the other had
    # paired, or had to file, as nobody's.
    text = rig._toml().replace(rig.dest.as_posix(), f"{rig.dest.as_posix()}/%y%m%d")
    rig._toml = lambda: text
    days = [MORNING, MORNING + 86400]
    takes = [rig.take(f"{k + 1:03d}", start) for k, start in enumerate(days)]
    for k, start in enumerate(days, 1):
        rig.sync(f"SyncData00{k}", start - 1)
        rig.images(f"Fly1_00{k}", start)
        rig.images(f"Fly1_Zstack_00{k}", start + 3600, frames=3)
    result = rig.process(*takes, "--no-delete-after-transfer")
    assert result.exit_code == 0, result.output
    filed = sorted(
        (path.relative_to(rig.dest).parts[0], path.parent.name)
        for name in ("Experiment.xml", "Episode001.h5")
        for path in rig.dest.rglob(name)
        if path.parent.name.startswith(("Fly1_", "Sync"))
    )
    assert filed == [
        (f"26101{3 + k}", name)
        for k in (1, 2)
        for name in (f"Fly1_00{k}", f"Fly1_Zstack_00{k}", f"SyncData00{k}")
    ]
