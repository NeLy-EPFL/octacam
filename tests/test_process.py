"""`process.run`: which recordings it touches, in what order, and what it never
deletes.
"""

import json
import logging
import os
import threading
import time

import pytest
from helpers import wait_until

from octacam import process as process_mod
from octacam import transfer as transfer_mod
from octacam.process import ProcessOptions
from octacam.process_jobs import JobReporter, JobStatus, NullReporter
from octacam.recording_format import (
    being_recorded,
    hold_summary,
    recording_summary_path,
)
from octacam.transcode import DamagedCapture

START = time.time_ns() - 10 * 86400 * 10**9  # a take of ten days ago


@pytest.fixture(autouse=True)
def fakes(monkeypatch, caplog):
    """Transcodes write the source's bytes behind `mp4:`; grids write `grid`. A video
    has the take's 5 frames, or 3 when its bytes say `short`.
    """
    caplog.set_level(logging.INFO, logger="octacam")

    def transcode(source, output, **_kwargs):
        output.write_bytes(b"mp4:" + source.read_bytes())
        return output

    def grid(_folder, *, output, dry_run, **_kwargs):
        if not dry_run:
            output.write_bytes(b"grid")
        return output

    def frames(video):
        return 3 if b"short" in video.read_bytes() else 5

    monkeypatch.setattr(process_mod, "transcode_file", transcode)
    monkeypatch.setattr(process_mod, "build_grid_video", grid)
    monkeypatch.setattr(process_mod, "video_frames", frames)


def _recording(folder, cameras=("cam0",), *, start=START, toml="", **summary):
    """A recording of *cameras*' captures; *toml* is its config snapshot."""
    info = folder / "octacam_recording"
    info.mkdir(parents=True, exist_ok=True)
    for name in cameras:
        (folder / f"{name}.mkv").write_bytes(name.encode())
    entries = [{"name": n, "file": f"{n}.mkv", "frames": 5} for n in cameras]
    data = {
        "start_time_ns": start,
        "relative_directory": folder.name,
        "provisional": False,
        "cameras": entries,
    }
    (info / "recording_summary.json").write_text(json.dumps(data | summary))
    (info / "octacam_config.toml").write_text(toml)
    return folder


def _transfer(tmp_path, delete=False):
    toml = f'[transfer]\ndirectory = "{tmp_path / "dest"}"\n'
    return toml + ("delete_after_transfer = true\n" if delete else "")


def _run(*folders, reporter=None, **options):
    """`process.run`; returns its exit message, or None when all went well."""
    try:
        process_mod.run(
            list(folders), ProcessOptions(**options), reporter or NullReporter()
        )
    except SystemExit as e:
        return str(e.code)
    return None


def _names(folder):
    return sorted(p.name for p in folder.iterdir() if p.is_file())


# ------------------------------------------------------------ a take that runs


@pytest.mark.parametrize(
    ("by_file", "transcode"),
    [(False, True), (True, True), (False, False)],
    ids=["folder", "file", "no-transcode"],
)
def test_a_take_being_recorded_is_left_alone(tmp_path, caplog, transcode, by_file):
    # Another account (or cache folder) sees no capture marker: the lock the take
    # holds on its own summary is what says it runs. Its captures looked finished.
    folder = _recording(
        tmp_path / "rec", toml=_transfer(tmp_path, delete=True), provisional=True
    )
    named = folder / "cam0.mkv" if by_file else folder
    options = {"transcode": transcode, "delete_source": True}
    lock = hold_summary(folder)
    assert lock is not None
    assert _run(named, **options) is not None
    assert _names(folder) == ["cam0.mkv"]
    assert not (tmp_path / "dest").exists()
    assert "is being recorded right now" in caplog.text
    lock.close()
    assert _run(named) is None
    assert (folder / "cam0.mp4").exists()


def test_a_running_take_does_not_stop_the_others(tmp_path):
    running = _recording(tmp_path / "001", provisional=True)
    finished = _recording(tmp_path / "002")
    lock = hold_summary(running)
    assert _run(tmp_path, recursive=True) is None
    assert _names(running) == ["cam0.mkv"]
    assert _names(finished) == ["cam0.mkv", "cam0.mp4"]
    lock.close()


def test_where_locks_do_not_work_recent_files_tell_a_running_take(
    tmp_path, monkeypatch
):
    folder = _recording(tmp_path / "rec", provisional=True)
    monkeypatch.setattr("octacam.recording_format.flock_held", lambda _path: None)
    assert being_recorded(folder)
    old = time.time() - 600
    os.utime(folder / "cam0.mkv", (old, old))
    os.utime(folder / "octacam_recording", (old, old))
    assert not being_recorded(folder)


@pytest.mark.parametrize("how", ["provisional", "writer_failed"])
def test_a_capture_cut_short_is_transcoded_but_never_deleted(tmp_path, caplog, how):
    folder = _recording(tmp_path / "rec", toml=_transfer(tmp_path, delete=True))
    path = recording_summary_path(folder)
    summary = json.loads(path.read_text())
    if how == "provisional":
        summary["provisional"] = True
    else:
        summary["cameras"][0]["writer_failed"] = True
    path.write_text(json.dumps(summary))
    assert _run(folder, delete_source=True) is None
    assert _names(folder) == ["cam0.mkv", "cam0.mp4"]
    assert (tmp_path / "dest/rec/cam0.mp4").read_bytes() == b"mp4:cam0"
    assert "Keeping local" in caplog.text and "cut short" in caplog.text


def test_a_take_recorded_into_the_folder_during_the_run_is_kept(tmp_path, monkeypatch):
    # The run waits for hours between its steps; the operator records the same take
    # again meanwhile. Nothing of the new take may be processed as the old one's.
    toml = _transfer(tmp_path, delete=True) + "[transcode]\njobs = 1\n"
    folder = _recording(tmp_path / "rec", ["cam0", "cam1"], toml=toml)
    other = _recording(tmp_path / "other", toml=toml)
    transcoded = []

    def transcode(source, output, **_kwargs):
        transcoded.append(source.name)
        output.write_bytes(b"old take")
        if source.parent == folder:
            _recording(folder, ["cam0", "cam1"], start=START + 1, toml=toml)
        return output

    monkeypatch.setattr(process_mod, "transcode_file", transcode)
    message = _run(folder, other, delete_source=True)
    assert message == "1 recording(s) replaced by a new take"
    assert "cam1.mkv" not in transcoded
    assert {"cam0.mkv", "cam1.mkv"} <= set(_names(folder))
    assert not (tmp_path / "dest/rec").exists()
    assert not other.exists()  # unaffected: transferred, then deleted


def test_a_file_that_changes_after_its_copy_is_not_deleted(tmp_path, monkeypatch):
    folder = _recording(tmp_path / "rec", toml=_transfer(tmp_path, delete=True))
    real = process_mod.transfer_folder

    def transfer(source, *args, **kwargs):
        result = real(source, *args, **kwargs)
        (source / "cam0.mp4").write_bytes(b"edited afterwards")
        return result

    monkeypatch.setattr(process_mod, "transfer_folder", transfer)
    assert _run(folder) is None
    assert (folder / "cam0.mp4").read_bytes() == b"edited afterwards"


# ------------------------------------------------------------- finished work


@pytest.mark.parametrize("damage", ["during the copy", "before"])
def test_only_a_copy_with_the_same_content_replaces_the_local_one(
    tmp_path, monkeypatch, damage
):
    # Also when the config asks for no checksum: the size alone is no proof.
    toml = _transfer(tmp_path, delete=True) + "checksum = false\n"
    folder = _recording(tmp_path / "rec", toml=toml)
    copy = tmp_path / "dest" / "rec" / "cam0.mp4"
    if damage == "before":
        _recording(copy.parent, [])  # an earlier transfer of this take
        copy.write_bytes(b"mp4:????")
        assert _run(folder) is None
        assert copy.read_bytes() == b"mp4:cam0" and not folder.exists()
    else:
        stream_copy = transfer_mod._stream_copy

        def damaging(source, part, *args, **kwargs):
            digest = stream_copy(source, part, *args, **kwargs)
            part.write_bytes(b"?" * part.stat().st_size)
            return digest

        monkeypatch.setattr(transfer_mod, "_stream_copy", damaging)
        assert "failed to transfer" in (_run(folder) or "")
        assert (folder / "cam0.mp4").read_bytes() == b"mp4:cam0"


def test_a_failed_plugin_step_keeps_the_local_recording(tmp_path, monkeypatch):
    class Failing(process_mod.ProcessSteps):
        def after_transfer(self, ctx):
            return 1

    folder = _recording(tmp_path / "rec", toml=_transfer(tmp_path, delete=True))
    monkeypatch.setattr(
        process_mod, "_plugin_steps", lambda configs: [(Failing(), list(configs))]
    )
    assert _run(folder) == "1 file(s) failed to transfer"
    assert (tmp_path / "dest" / "rec" / "cam0.mp4").exists()
    assert (folder / "cam0.mkv").exists()


def test_no_transcode_refuses_a_video_of_an_earlier_take(tmp_path, caplog):
    toml = _transfer(tmp_path, delete=True)
    folder = _recording(tmp_path / "rec", ["cam0", "cam1"], toml=toml)
    (folder / "cam0.mp4").write_bytes(b"this take")
    (folder / "cam1.mp4").write_bytes(b"earlier take")
    os.utime(folder / "cam1.mp4", ns=(START - 10**9, START - 10**9))
    assert _run(folder, transcode=False) == "1 video(s) of an earlier take refused"
    assert (tmp_path / "dest/rec/cam0.mp4").exists()
    assert not (tmp_path / "dest/rec/cam1.mp4").exists()
    assert (folder / "cam1.mp4").exists() and "Keeping local" in caplog.text


def test_a_rerun_after_delete_source_still_builds_grids_and_transfers(tmp_path):
    # --delete-source removed the captures and then the transfer failed: the run
    # that finishes the job finds only the videos.
    toml = _transfer(tmp_path)
    toml += '[[visualization]]\nname = "grid.mp4"\nlayout = [["cam0"]]\n'
    folder = _recording(tmp_path / "rec", toml=toml)
    assert _run(folder, delete_source=True, transfer=False, grid=False) is None
    assert _names(folder) == ["cam0.mp4"]
    assert _run(folder, force=True) is None
    assert _names(tmp_path / "dest/rec") == ["cam0.mp4", "grid.mp4"]


def test_a_missing_capture_with_an_old_video_is_not_finished(tmp_path, caplog):
    folder = _recording(tmp_path / "rec", toml=_transfer(tmp_path))
    (folder / "cam0.mkv").unlink()
    (folder / "cam0.mp4").write_bytes(b"earlier take, short")
    os.utime(folder / "cam0.mp4", ns=(START - 10**9, START - 10**9))
    assert _run(folder) == "1 video(s) missing"
    assert "but it is missing" in caplog.text
    assert not (tmp_path / "dest").exists()


@pytest.mark.parametrize("transcode", [True, False])
def test_a_video_that_lacks_frames_never_replaces_its_capture(
    tmp_path, caplog, transcode
):
    # octacam up to 0.3.3 kept what a failed ffmpeg had written.
    toml = _transfer(tmp_path, delete=True)
    folder = _recording(tmp_path / "rec", ["cam0", "cam1"], toml=toml)
    (folder / "cam0.mp4").write_bytes(b"short")
    (folder / "cam1.mp4").write_bytes(b"whole")
    message = "1 video(s) that lack frames"
    assert _run(folder, transcode=transcode) == message
    assert "cam0.mp4 has 3 of the take's 5 frames" in caplog.text
    assert {"cam0.mkv", "cam1.mkv"} <= set(_names(folder))
    assert _run(folder, force=True) is None
    assert not folder.exists()
    assert (tmp_path / "dest/rec/cam0.mp4").read_bytes() == b"mp4:cam0"


def test_a_damaged_capture_converted_by_hand_is_kept(tmp_path, monkeypatch, caplog):
    # ffmpeg repeats frames for those it cannot read, so the hand-made video has as
    # many as the take. The guide promises that the capture stays.
    toml = _transfer(tmp_path, delete=True)
    folder = _recording(tmp_path / "rec", toml=toml)
    deleted = _recording(tmp_path / "deleted", toml=toml)

    def damaged(src, *args, **kwargs):
        raise DamagedCapture(f"ffmpeg could not read all of {src}")

    with monkeypatch.context() as patch:
        patch.setattr(process_mod, "transcode_file", damaged)
        assert _run(folder, deleted) == "2 file(s) failed to transcode"
    for take in (folder, deleted):
        (take / "cam0.mp4").write_bytes(b"short")
    (deleted / "cam0.mkv").unlink()  # as the message says
    assert _run(deleted) is None
    assert not deleted.exists()
    (folder / "cam0.mp4").write_bytes(b"whole")
    assert _run(folder) is None
    assert (folder / "cam0.mkv").exists()
    assert "cam0.mkv is damaged" in caplog.text
    assert _run(folder, force=True) is None  # it could be read after all
    assert not folder.exists()


def test_a_capture_the_summary_does_not_list_is_kept(tmp_path, caplog):
    # A `.raw` from before the rig's video format changed, beside the `.mkv` whose
    # `.mp4` has the name that its own would have.
    folder = _recording(tmp_path / "rec", toml=_transfer(tmp_path, delete=True))
    (folder / "cam0.raw").write_bytes(b"another capture")
    os.utime(folder / "cam0.raw", ns=(START, START))
    assert _run(folder) is None
    assert (folder / "cam0.raw").read_bytes() == b"another capture"
    assert "not known to be at" in caplog.text


def test_a_capture_newer_than_its_video_is_kept(tmp_path, monkeypatch):
    folder = _recording(tmp_path / "rec", toml=_transfer(tmp_path, delete=True))
    real = process_mod.transfer_folder

    def transfer(source, *args, **kwargs):
        result = real(source, *args, **kwargs)
        (source / "cam0.mkv").write_bytes(b"recorded meanwhile")
        later = time.time() + 60
        os.utime(source / "cam0.mkv", (later, later))
        return result

    monkeypatch.setattr(process_mod, "transfer_folder", transfer)
    assert _run(folder) is None
    assert (folder / "cam0.mkv").read_bytes() == b"recorded meanwhile"


@pytest.mark.parametrize("new_start", [1, 0], ids=["recorded", "being recorded"])
def test_a_take_recorded_during_the_last_comparison_is_kept(
    tmp_path, monkeypatch, new_start
):
    toml = _transfer(tmp_path, delete=True)
    folder = _recording(tmp_path / "rec", toml=toml)

    locks = []

    def compare(*_args):
        running = not new_start
        _recording(folder, start=START + new_start, toml=toml, provisional=running)
        if running:
            locks.append(hold_summary(folder))
        return []

    monkeypatch.setattr(process_mod, "unaccounted_files", compare)
    assert _run(folder) == "1 recording(s) replaced by a new take"
    assert (folder / "cam0.mkv").exists()
    for lock in locks:
        lock.close()


def test_a_folder_that_cannot_be_deleted_fails_the_run(tmp_path, monkeypatch, caplog):
    folder = _recording(tmp_path / "rec", toml=_transfer(tmp_path, delete=True))

    def rmtree(_path):
        raise PermissionError("read-only")

    monkeypatch.setattr(process_mod.shutil, "rmtree", rmtree)
    assert _run(folder) == "1 local recording(s) not removed"
    assert "is on the same disk as the recording" in caplog.text  # no share there


def test_with_a_wrong_clock_the_only_copy_is_still_used(tmp_path, caplog):
    # The computer's clock was corrected after the take: its `.mp4` looks older than
    # the take, and its capture is gone.
    toml = _transfer(tmp_path)
    folder = _recording(tmp_path / "rec", ["cam0", "cam1"], toml=toml)
    for name, content in (("cam0", b"whole"), ("cam1", b"short")):
        (folder / f"{name}.mkv").unlink()
        (folder / f"{name}.mp4").write_bytes(content)
        os.utime(folder / f"{name}.mp4", ns=(START - 10**9, START - 10**9))
    message = "1 video(s) missing; 1 video(s) of an earlier take refused"
    assert _run(folder, transcode=False) == message
    assert _names(tmp_path / "dest/rec") == ["cam0.mp4"]
    assert "look at it before you delete it" in caplog.text


# ------------------------------------------------------- one bad recording


def test_a_broken_config_fails_its_recording_only(tmp_path, caplog):
    broken = _recording(tmp_path / "001", toml="[transfer\n")
    latin = _recording(tmp_path / "002")
    (latin / "octacam_recording/octacam_config.toml").write_bytes(b'user = "\xe9"\n')
    fine = _recording(tmp_path / "003", toml=_transfer(tmp_path))
    message = _run(broken, latin, fine, delete_after_transfer=True)
    assert message == "2 recording(s) with an unreadable config"
    assert str(broken) in caplog.text
    assert _names(broken) == _names(latin) == ["cam0.mkv"]
    assert (tmp_path / "dest/003/cam0.mp4").exists()


def test_a_failed_grid_fails_the_run_and_keeps_the_recording(tmp_path, monkeypatch):
    toml = _transfer(tmp_path, delete=True)
    toml += '[[visualization]]\nname = "grid.mp4"\nlayout = [["cam0"]]\n'
    toml += '[[visualization]]\nname = "none.mp4"\nlayout = [["cam9"]]\n'
    folder = _recording(tmp_path / "rec", toml=toml)
    monkeypatch.setattr(process_mod, "build_grid_video", lambda *_a, **_k: None)
    # A grid of cameras this recording does not have is not a failure.
    assert _run(folder) == "1 grid(s) failed"
    assert (folder / "cam0.mkv").exists()
    assert (tmp_path / "dest/rec/cam0.mp4").exists()


# ------------------------------------------------------------- destinations


@pytest.mark.parametrize("whose", ["ours", "theirs", "theirs is unreadable"])
def test_a_recording_without_a_start_never_replaces_another(tmp_path, caplog, whose):
    # A folder without a summary goes to its bare name, which many takes have.
    toml = _transfer(tmp_path, delete=True)
    folder = _recording(tmp_path / "001", toml=toml)
    dest = _recording(tmp_path / "dest" / "001")
    (dest / "cam0.mkv").unlink()
    (dest / "cam0.mp4").write_bytes(b"another take")
    bad = recording_summary_path(folder if whose == "ours" else dest)
    if whose.endswith("unreadable"):
        bad.write_text("{")
    else:
        bad.unlink()
    assert _run(folder) == "1 file(s) failed to transfer"
    assert "already holds a different recording" in caplog.text
    assert (dest / "cam0.mp4").read_bytes() == b"another take"
    assert (folder / "cam0.mkv").exists()
    (dest / "cam0.mp4").write_bytes(b"mp4:cam0")  # the same one
    if whose != "theirs is unreadable":
        (dest / "octacam_recording/octacam_config.toml").write_text(toml)
        assert _run(folder) is None


@pytest.mark.parametrize("relative", ["/abs/elsewhere/rec", "../../rec"])
def test_a_relative_directory_never_leads_out_of_the_destination(tmp_path, relative):
    folder = _recording(
        tmp_path / "rec", toml=_transfer(tmp_path), relative_directory=relative
    )
    assert _run(folder) is None
    assert (tmp_path / "dest/rec/cam0.mp4").exists()


def test_a_dated_destination_is_the_take_s_day(tmp_path):
    dest = tmp_path / "dest" / "%y%m%d"
    folder = _recording(
        tmp_path / "rec", toml=f'[transfer]\ndirectory = "{dest}"\n', start=START
    )
    assert _run(folder) is None
    day = time.strftime("%y%m%d", time.localtime(START / 1e9))
    assert (tmp_path / "dest" / day / "rec/cam0.mp4").exists()


# ------------------------------------------------------------------- folders


@pytest.mark.parametrize("transcode", [True, False])
def test_a_parent_folder_names_the_recursive_option(tmp_path, transcode):
    _recording(tmp_path / "001")
    assert "-r/--recursive" in _run(tmp_path, transcode=transcode)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert "in: " + str(empty) in _run(empty, transcode=transcode)
    assert _names(tmp_path / "001") == ["cam0.mkv"]


def test_a_recording_with_nothing_left_to_do_succeeds(tmp_path):
    folder = _recording(tmp_path / "rec")
    path = recording_summary_path(folder)
    summary = json.loads(path.read_text())
    summary["cameras"][0]["frames"] = 0
    path.write_text(json.dumps(summary))
    assert _run(folder) is None


# ------------------------------------------------------------ parallel encodes


class _Encodes:
    """A fake `transcode_file` whose encodes last until `release(name)`."""

    def __init__(self, monkeypatch):
        self.running = set()
        self.most = 0
        self._events = {}
        self._lock = threading.Lock()
        monkeypatch.setattr(process_mod, "transcode_file", self._encode)

    def _event(self, name):
        with self._lock:
            return self._events.setdefault(name, threading.Event())

    def release(self, *names):
        for name in names:
            self._event(name).set()

    def _encode(self, source, output, **_kwargs):
        with self._lock:
            self.running.add(source.stem)
            self.most = max(self.most, len(self.running))
        assert self._event(source.stem).wait(20)
        with self._lock:
            self.running.discard(source.stem)
        if source.stem == "bad":
            raise RuntimeError("no such encoder")
        output.write_bytes(b"mp4")
        return output


def _in_thread(*args, **kwargs):
    result = []
    thread = threading.Thread(
        target=lambda: result.append(_run(*args, **kwargs)), daemon=True
    )
    thread.start()
    return thread, result


@pytest.mark.parametrize(
    ("toml", "raw_output", "at_once"),
    [("", False, 2), ("[transcode]\njobs = 3\n", False, 3), ("", True, 1)],
)
def test_transcodes_run_side_by_side(tmp_path, monkeypatch, toml, raw_output, at_once):
    encodes = _Encodes(monkeypatch)
    names = ["a", "bad", "c", "d"]
    folder = _recording(tmp_path / "rec", names, toml=toml)
    thread, result = _in_thread(folder, raw_output=raw_output, delete_source=True)
    wait_until(lambda: len(encodes.running) == at_once)
    time.sleep(0.05)
    assert encodes.running == set(names[:at_once])
    encodes.release(*reversed(names))
    thread.join(20)
    assert encodes.most == at_once
    assert result == ["1 file(s) failed to transcode"]  # and only its source stays
    assert _names(folder) == ["a.mp4", "bad.mkv", "c.mp4", "d.mp4"]


def test_two_captures_of_one_name_never_both_go(tmp_path, monkeypatch):
    # Both would become a.mp4: only the one that did may be deleted.
    encodes = _Encodes(monkeypatch)
    for name in ("a.mkv", "a.raw"):
        (tmp_path / name).write_bytes(b"x")
    thread, result = _in_thread(tmp_path, delete_source=True)
    wait_until(lambda: encodes.running)
    time.sleep(0.1)
    encodes.release("a")
    thread.join(20)
    assert result == [None]
    assert _names(tmp_path) == ["a.mp4", "a.raw"]


def test_a_pause_waits_for_every_running_encode(tmp_path, monkeypatch):
    # The GUI and `jobs list` say "paused" once the machine is free, not before.
    encodes = _Encodes(monkeypatch)
    folder = _recording(tmp_path / "rec", ["a", "b", "c"])
    capturing = threading.Event()
    monkeypatch.setattr(
        process_mod.process_jobs.session_cache, "capture_active", capturing.is_set
    )
    paused = []

    class Reporter(NullReporter):
        def set_paused(self, flag, reason):
            paused.append((flag, set(encodes.running)))
            capturing.clear()

    thread, result = _in_thread(folder, reporter=Reporter())
    wait_until(lambda: encodes.running == {"a", "b"})
    capturing.set()
    encodes.release("a", "c")
    wait_until(lambda: encodes.running == {"b"})
    time.sleep(1.2)  # the gate looks once a second
    assert not paused and encodes.running == {"b"}
    encodes.release("b")
    thread.join(20)
    assert result == [None]
    assert paused == [(True, set()), (False, set())]


def test_an_interrupt_kills_until_no_encode_is_left(tmp_path, monkeypatch):
    # One may only be about to start its ffmpeg at the first kill.
    encodes = _Encodes(monkeypatch)
    folder = _recording(tmp_path / "rec", ["a", "b", "c"])
    kills = []

    def kill():
        kills.append(1)
        if len(kills) == 3:
            encodes.release("a", "b")

    class Reporter(NullReporter):
        def item_started(self, index, total, path):
            if index == 2:
                raise KeyboardInterrupt

    monkeypatch.setattr(process_mod, "kill_encodes", kill)
    with pytest.raises(KeyboardInterrupt):
        _run(folder, reporter=Reporter())
    assert len(kills) >= 3 and not encodes.running


def test_a_job_shows_the_encode_started_last(tmp_path):
    from types import SimpleNamespace

    status = JobStatus("j")
    reporter = JobReporter(tmp_path, status)
    reporter.begin_phase("transcode", 4)
    progress = {}
    for i in (1, 2):
        reporter.item_started(i, 4, tmp_path / f"rec/{i}.mkv")
        progress[i] = reporter.transcode_progress(i, 4)
    progress[2](SimpleNamespace(frame=20, total_frames=100))
    progress[1](SimpleNamespace(frame=60, total_frames=100))
    assert (status.current_file, status.item_percent) == ("rec/2.mkv", 20.0)
    assert status.percent == 20.0  # (0.6 + 0.2) of 4
    reporter.item_done(2)
    assert (status.current_file, status.item_percent) == ("rec/1.mkv", 60.0)
    assert (status.files_done, status.percent) == (1, 40.0)
    progress[2](SimpleNamespace(frame=99, total_frames=100))  # its last words
    assert (status.current_file, status.percent) == ("rec/1.mkv", 40.0)
