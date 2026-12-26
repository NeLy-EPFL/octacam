"""Something fails in the middle of a take: the operator hears it while recording, the
video ends where the camera did, and neither the summary nor `octacam check` passes it.
"""

import json
import threading
import time
from types import SimpleNamespace

import pytest
from helpers import camera_stats, wait_until
from test_pulse_accounting import FPS, INFO_DIR, PERIOD_NS, Board, fake_system

import octacam.controller as controller_module
import octacam.files as files_module
import octacam.take as take_module
import octacam.writer as writer_module
from octacam import disk_space
from octacam.cameras import BackendError
from octacam.cameras.base import LatestFrame
from octacam.cameras.take import FetchBackoff
from octacam.check import check_recording
from octacam.config import RecordingSettings
from octacam.controller import RecordingController, StartResult
from octacam.plugins.base import Plugin, PluginManager
from octacam.plugins.twophoton import TwoPhotonPlugin
from octacam.pulses import PulseClock
from octacam.recording_format import is_provisional
from octacam.take import Take, check_sync
from octacam.writer import AsyncFrameWriter

__all__ = ["fake_system"]  # the fixture

PULSES = 125  # 2.5 s


class FailingBoard(Board):
    """A board whose pulses stop reaching a camera (`until`: pulses by serial)."""

    def __init__(self, system, until, count=PULSES):
        super().__init__(system, count)
        self.until = until
        self.first_frames = 0

    def on_first_frame(self, params):
        self.first_frames += 1

    def on_recording_start(self, params):
        self._thread = threading.Thread(target=self._train)
        self._thread.start()

    def _train(self):
        for pulse in range(self.count):
            for camera in self.system:
                if pulse < self.until.get(camera.serial_number, self.count):
                    camera.trigger_once()
            time.sleep(self.period_s)


def _record(system, tmp_path, board, during=None, **overrides):
    """Record a managed take; `(folder, summary, check, errors)`, `errors` being the
    error events and when each came, in s before the end of the take.
    """
    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(
        fps=FPS,
        duration_s=board.count / FPS,
        save_dir=str(save_dir),
        **{
            "trigger_source": "managed",
            "save_method": "raw",
            "save_frame_timestamps": True,
            **overrides,
        },
    )
    controller = RecordingController(
        system, settings, plugins=PluginManager([board]), auto_preview=False
    )
    assert controller.start_recording(plugin_params={"board": {}}).ok
    if during is not None:
        wait_until(lambda: controller.state == "recording", timeout=10)
        during(controller)
    controller.join(timeout=30)
    ended = time.time()
    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    errors = [
        (ended - e["time"], e["message"])
        for e in controller.events
        if e["level"] == "error"
    ]
    return save_dir, summary, check_recording(save_dir), errors


def _frames(summary):
    return {c["name"]: c["frames"] for c in summary["cameras"]}


def test_a_trigger_that_stops_is_reported_and_never_padded(fake_system, tmp_path):
    board = FailingBoard(fake_system, {"FAKE-0": 40, "FAKE-1": 40})
    _dir, summary, check, errors = _record(fake_system, tmp_path, board)
    assert _frames(summary) == {"FAKE-0": 40, "FAKE-1": 40}
    before_end, message = errors[0]
    assert "the trigger stopped" in message
    assert before_end > 0.3
    assert summary["sync"]["ok"] is False
    assert not check.ok


def test_a_camera_that_dies_is_reported_and_never_padded(fake_system, tmp_path):
    board = FailingBoard(fake_system, {"FAKE-1": 40})
    _dir, summary, check, errors = _record(fake_system, tmp_path, board)
    assert _frames(summary)["FAKE-0"] == PULSES
    assert _frames(summary)["FAKE-1"] == 40
    before_end, message = errors[0]
    assert message.startswith("Camera FAKE-1 delivered no frame")
    assert before_end > 0.3
    assert summary["sync"]["ok"] is False
    assert not check.ok


def test_a_camera_that_never_delivers_does_not_hold_the_take(fake_system, tmp_path):
    board = FailingBoard(fake_system, {"FAKE-1": 0}, count=50)
    _dir, summary, check, errors = _record(fake_system, tmp_path, board)
    assert _frames(summary)["FAKE-0"] == 50
    assert any("No frame from FAKE-1 in the whole take" in m for _t, m in errors)
    # The train was over: starting the first-frame hooks (a motor) now is too late.
    assert board.first_frames == 0
    assert summary["aborted"] is False
    assert not check.ok


def test_a_dead_writer_fails_the_take(fake_system, tmp_path):
    def kill(controller):
        time.sleep(0.5)
        controller._take.camera_takes[1].writer._proc.kill()

    board = FailingBoard(fake_system, {})
    _dir, summary, check, errors = _record(
        fake_system, tmp_path, board, during=kill, save_method="ffmpeg"
    )
    before_end, message = errors[0]
    assert "FAKE-1 is no longer being saved" in message
    assert before_end > 0.5
    assert summary["sync"]["ok"] is False
    assert not check.ok


def test_a_failing_record_loop_still_closes_its_video(fake_system, tmp_path):
    backend = next(c for c in fake_system if c.serial_number == "FAKE-1").backend
    fetch, frames = backend.retrieve_external, []

    def failing(*args):
        frame = fetch(*args)
        if frame is not None:
            frames.append(frame)
        if len(frames) > 60:
            raise MemoryError("no memory")
        return frame

    backend.retrieve_external = failing
    board = FailingBoard(fake_system, {})
    _dir, summary, check, errors = _record(fake_system, tmp_path, board)
    assert any("FAKE-1 stopped recording: no memory" in m for _t, m in errors)
    assert 0 < _frames(summary)["FAKE-1"] < PULSES == _frames(summary)["FAKE-0"]
    assert not check.ok


def test_frames_that_are_not_mono8_are_refused(fake_system, tmp_path):
    # Two bytes per pixel would be written as two false frames.
    backend = next(c for c in fake_system if c.serial_number == "FAKE-1").backend
    fetch = backend.retrieve_external

    def mono16(*args):
        frame = fetch(*args)
        return frame and (frame[0].astype("uint16"), frame[1])

    backend.retrieve_external = mono16
    board = FailingBoard(fake_system, {})
    _dir, summary, check, errors = _record(fake_system, tmp_path, board)
    before_end, message = errors[0]
    assert message.startswith("Camera FAKE-1 stopped recording: its frames are uint16")
    assert before_end > 1
    assert _frames(summary) == {"FAKE-0": PULSES, "FAKE-1": 0}
    assert not check.ok


def test_an_overwritten_take_keeps_no_old_timestamps(fake_system, tmp_path):
    old = tmp_path / "rec" / "001" / INFO_DIR / "timestamps.npz"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    settings = RecordingSettings(
        fps=FPS,
        duration_s=0.2,
        save_dir=str(tmp_path / "rec" / "001"),
        save_method="raw",
        trigger_source="software",
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording(confirm_overwrite=True).ok
    controller.join(timeout=30)
    assert not old.exists()


def test_a_slow_arm_does_not_cut_the_take(fake_system, tmp_path, monkeypatch):
    monkeypatch.setattr(take_module, "STARTED_FAIL_AFTER_S", 0.2)
    monkeypatch.setattr(take_module, "START_HOOKS_TIMEOUT_S", 0.1)

    class SlowBoard(FailingBoard):
        def on_recording_start(self, params):
            time.sleep(2.5)  # past both limits and the priming
            super().on_recording_start(params)

    board = SlowBoard(fake_system, {}, count=50)
    _dir, summary, _check, errors = _record(fake_system, tmp_path, board)
    assert _frames(summary) == {"FAKE-0": 50, "FAKE-1": 50}
    assert not errors


def test_a_dead_camera_does_not_hold_a_take_a_plugin_ends(fake_system, tmp_path):
    class Microscope(FailingBoard):
        generates_trigger = False
        trigger_train = Plugin.trigger_train

        def take_ceiling_s(self, params):
            return 3600.0

        def _train(self):
            super()._train()
            self.controller.finish_recording("board", pulses=self.count)

    board = Microscope(fake_system, {"FAKE-1": 0}, count=20)
    _dir, summary, _check, errors = _record(
        fake_system, tmp_path, board, trigger_source="external"
    )
    assert _frames(summary) == {"FAKE-0": 20, "FAKE-1": 0}
    assert any("No frame from FAKE-1" in message for _t, message in errors)


# ----------------------------------------------------------------- silence


class _Monitored:
    """What `Take._report_silence` reads, at a time of the test's choosing."""

    def __init__(self, clock, ceiling=None):
        self.clock, self.ceiling, self._heard = clock, ceiling, {}
        self.settings = SimpleNamespace(fps=100.0)
        self.events, self.told = [], set()
        self.cameras = {
            name: SimpleNamespace(
                name=name,
                frames=0,
                last_frame_at=0.0,
                error=None,
                tracker=SimpleNamespace(complete=False),
            )
            for name in ("A", "B")
        }

    def _event(self, _level, message):
        self.events.append(message)

    def run(self, frames, polls):
        """Deliver `frames` (time, camera), polling at `polls`; the new messages."""

        def tell(kind, name, level, message):
            if (kind, name) not in self.told:
                self.told.add((kind, name))
                self._event(level, message)

        self.events.clear()
        frames = sorted(frames)
        for now in polls:
            while frames and frames[0][0] <= now:
                at, name = frames.pop(0)
                self.cameras[name].last_frame_at = at
                self.cameras[name].frames += 1
            Take._report_silence(
                self,  # type: ignore[arg-type]
                list(self.cameras.values()),
                now,
                self.told,
                tell,
            )
        return list(self.events)


def _train(start, stop, cameras=(("A", 0.0), ("B", 0.024))):
    count = round((stop - start) * 100)
    return [
        (start + i / 100 + lag, name) for i in range(count) for name, lag in cameras
    ]


def test_a_pausing_microscope_is_no_dead_camera():
    # Camera B's frames come 24 ms after A's (measured on the 2-photon rig).
    clock = PulseClock(PERIOD_NS, None, "external", fill=False)
    polls = [i / 100 for i in range(700)]  # every moment between the last frames too
    take = _Monitored(clock)
    assert take.run(_train(0, 2) + _train(5, 7), polls) == []


def test_every_outage_of_a_take_is_reported():
    take = _Monitored(PulseClock(10_000_000, 10_000, "managed"))
    polls = [i / 5 for i in range(5 * 9)]
    messages = take.run(_train(0, 1) + _train(4, 5), polls)
    assert [m.split(":")[0] for m in messages] == [
        "No camera delivered a frame for 1 s",
        "The trigger is back",
        "No camera delivered a frame for 1 s",
    ]
    # One camera does not come back.
    messages = take.run(_train(9, 12, [("A", 0.0)]), [9 + i / 5 for i in range(15)])
    assert [m.split(".")[0] for m in messages] == [
        "The trigger is back: the cameras deliver frames again",
        "Camera B delivered no frame for 1 s",
    ]
    messages = take.run(_train(12, 13), [12 + i / 5 for i in range(5)])
    assert messages == ["Camera B delivers frames again"]


# ------------------------------------------------------------------ verdict


def _sync(stats, clock, **kwargs):
    return check_sync(stats, [s.name for s in stats], clock, {}, True, **kwargs)


def test_many_filled_frames_are_not_in_sync():
    clock = PulseClock(PERIOD_NS, 200, "managed")

    def camera(missed):
        return camera_stats("cam1", frames=200, missed_pulses=list(range(missed)))

    assert _sync([camera_stats(frames=200), camera(8)], clock)["ok"]
    sync = _sync([camera_stats(frames=200), camera(85)], clock)
    assert not sync["ok"]
    assert any("42% of its video is repeated" in w for w in sync["warnings"])


def test_a_camera_that_stops_early_on_an_external_trigger():
    clock = PulseClock(PERIOD_NS, None, "external", fill=False)
    whole = camera_stats(frames=232)
    assert _sync([whole, camera_stats("cam1", frames=230)], clock)["ok"]
    sync = _sync([whole, camera_stats("cam1", frames=76)], clock)
    assert not sync["ok"]
    assert any("cam1 stopped before the others" in w for w in sync["warnings"])


def test_a_take_that_ran_to_its_end_cannot_be_aborted():
    take = SimpleNamespace(completed=True, aborted=False, _stop=threading.Event())
    Take.stop(take, abort=True)  # type: ignore[arg-type]
    assert take.aborted is False


# --------------------------------------------------------------------- disk


def test_a_disk_that_will_not_last_is_announced():
    free = {"now": 40e9}
    take = SimpleNamespace(
        countdown_started=100.0,
        deadline=700.0,
        ceiling=None,
        _free_at_start=50e9,
        settings=SimpleNamespace(save_dir="/data"),
        _free_space=SimpleNamespace(get=lambda _folder: free["now"]),
    )
    trouble = Take._disk_trouble
    assert trouble(take, 105.0) is None  # type: ignore[arg-type]  # too early
    # 10 GB in 100 s: the other 39 GB last 390 s of the 500 s left.
    message = trouble(take, 200.0)  # type: ignore[arg-type]
    assert message is not None and "full in about 6 min" in message
    take.deadline = 500.0
    assert trouble(take, 200.0) is None  # type: ignore[arg-type]


def test_a_take_without_a_known_end_is_warned_late():
    # ThorImage ends it: the hour of its ceiling is not its length.
    free = {"now": 90e9}
    take = SimpleNamespace(
        countdown_started=100.0,
        deadline=3700.0,
        ceiling=("twophoton", 3600.0),
        _free_at_start=100e9,
        settings=SimpleNamespace(save_dir="/data"),
        _free_space=SimpleNamespace(get=lambda _folder: free["now"]),
    )
    trouble = Take._disk_trouble
    assert trouble(take, 200.0) is None  # type: ignore[arg-type]  # 15 min left
    free["now"] = 20e9
    message = trouble(take, 900.0)  # type: ignore[arg-type]
    assert message is not None and message.endswith("about 3 min (20 GB free)")


def test_a_filling_disk_is_announced_during_a_take(fake_system, tmp_path, monkeypatch):
    left = {"bytes": 2_000_000_000}

    def shrinking(_path):
        left["bytes"] -= 100_000_000
        return left["bytes"]

    monkeypatch.setattr(disk_space, "free_bytes", shrinking)
    monkeypatch.setattr(disk_space.FreeSpace, "MAX_AGE_S", 0.0)
    monkeypatch.setattr(take_module, "DISK_RATE_AFTER_S", 0.3)
    board = FailingBoard(fake_system, {})
    _dir, summary, _check, errors = _record(fake_system, tmp_path, board)
    assert any("before this take ends" in message for _t, message in errors)
    assert summary["sync"]["ok"] is True


def test_a_hung_folder_does_not_block_the_free_space_readout(monkeypatch):
    mounted = threading.Event()

    def hung(_path):
        mounted.wait(10)
        return 7

    monkeypatch.setattr(disk_space, "free_bytes", hung)
    space = disk_space.FreeSpace()
    started = time.monotonic()
    assert space.get("/mnt/hung") is None
    assert time.monotonic() - started < 2
    # The operator moves on to another folder.
    monkeypatch.setattr(disk_space, "free_bytes", lambda _path: 8)
    assert space.get("/data") == 8
    mounted.set()
    wait_until(lambda: space.get("/mnt/hung") is not None)


def test_a_folder_that_does_not_answer_keeps_octacam_usable(
    fake_system, tmp_path, monkeypatch
):
    monkeypatch.setattr(controller_module, "answers", lambda _path: False)
    folder = str(tmp_path / "rec" / "001")
    controller = RecordingController(
        fake_system, RecordingSettings(save_dir=folder), auto_preview=False
    )
    controller.start_at_free_take()
    result = controller.start_recording()
    assert not result.ok and "does not answer" in result.message
    assert controller.state == "idle"


def test_a_folder_that_dies_during_a_take_does_not_hold_octacam(
    fake_system, tmp_path, monkeypatch
):
    unmounted = threading.Event()
    monkeypatch.setattr(take_module, "FILES_TIMEOUT_S", 0.3)
    monkeypatch.setattr(
        Take, "_write_timestamps", lambda _self, _stats: unmounted.wait(30)
    )
    try:
        board = FailingBoard(fake_system, {}, count=20)
        _dir, _summary, _check, errors = _record(fake_system, tmp_path, board)
    finally:
        unmounted.set()
    assert any("folder does not answer" in message for _t, message in errors)


class StoppingBoard(FailingBoard):
    """Lists when it was stopped and armed for the preview, and which cameras were
    still grabbing at the stop.
    """

    def __init__(self, system):
        super().__init__(system, {}, count=5000)
        self.calls = []
        self.over = False

    def on_recording_stop(self, aborted):
        self.over = True
        self.calls.append("stop")
        self.grabbing = [c.name for c in self.system if c.backend.is_grabbing()]

    def on_preview_start(self, params):
        self.calls.append("preview")

    def _train(self):
        while not self.over:
            for camera in self.system:
                camera.trigger_once()
            time.sleep(self.period_s)


@pytest.mark.parametrize("hangs", ["video", "summary", "camera"])
def test_a_stop_reaches_the_board_while_the_end_of_the_take_hangs(
    fake_system, tmp_path, monkeypatch, hangs
):
    # A network folder that is gone holds the end of a take for minutes. The lights,
    # the trigger and the motors ran on for as long after a Stop or an Abort.
    released = threading.Event()
    write_summary = Take._write_summary
    backend = fake_system.camera_at(0).backend
    stop_grab = backend.stop_grab

    def hung_write(self, stats, aborted, *, provisional=False):
        if not provisional:
            released.wait(30)
        write_summary(self, stats, aborted, provisional=provisional)

    def hung_stop():
        released.wait(30)
        stop_grab()

    if hangs == "video":
        monkeypatch.setattr(
            writer_module.RawVideoWriter, "_write_frame", lambda *_: released.wait(30)
        )
    elif hangs == "summary":
        monkeypatch.setattr(Take, "_write_summary", hung_write)
    else:
        monkeypatch.setattr(take_module, "GRAB_END_TIMEOUT_S", 0.3)
    board = StoppingBoard(fake_system)
    settings = RecordingSettings(
        fps=FPS,
        duration_s=100.0,
        save_dir=str(tmp_path / "rec" / "001"),
        save_method="raw",
        trigger_source="managed",
    )
    controller = RecordingController(fake_system, settings, PluginManager([board]))
    assert controller.start_recording(plugin_params={"board": {}}).ok
    try:
        wait_until(lambda: controller.state == "recording", timeout=10)
        if hangs == "camera":
            monkeypatch.setattr(backend, "stop_grab", hung_stop)
        controller.stop_recording()
        wait_until(lambda: board.calls, timeout=3)
        assert board.grabbing == (["FAKE-0"] if hangs == "camera" else [])
        # The take is not over: no other one may start, and no preview light.
        time.sleep(0.5)
        assert board.calls == ["stop"]
        again = controller.start_recording(confirm_overwrite=True)
        assert again.status == StartResult.BUSY
    finally:
        released.set()
        board.over = True
        controller.join(30)
    wait_until(lambda: controller.state == "preview")
    assert board.calls == ["stop", "preview"]


def test_a_crash_of_the_monitor_stops_the_plugins_once(
    fake_system, tmp_path, monkeypatch
):
    def crash(*_args, **_kwargs):
        raise RuntimeError

    monkeypatch.setattr(take_module, "check_sync", crash)
    board = StoppingBoard(fake_system)
    board.count = 10
    board.take_files = lambda: {"facts.json": "{}"}
    folder, _summary, _check, errors = _record(fake_system, tmp_path, board)
    assert controller_module.CRASHED in [message for _t, message in errors]
    assert board.calls == ["stop"]
    assert (folder / INFO_DIR / "facts.json").exists()


class HeldStart(Plugin):
    """A plugin whose start hook hangs until `answered`, as one does while its board
    is reset or its folder does not answer.
    """

    name = "held"

    def __init__(self, calls):
        self.calls = calls
        self.answered = threading.Event()

    def on_recording_start(self, params):
        self.calls.append("held starts")
        self.answered.wait(30)
        self.calls.append("held armed")

    def on_first_frame(self, params):
        self.calls.append("held moves")

    def on_recording_stop(self, aborted):
        self.calls.append("held stops")


@pytest.mark.parametrize("closed", [False, True], ids=["running", "closed"])
def test_a_start_that_outlasts_its_take_leaves_nothing_on(
    fake_system, tmp_path, monkeypatch, closed
):
    monkeypatch.setattr(take_module, "START_HOOKS_TIMEOUT_S", 0.1)
    calls = []

    class NextBoard(Board):
        def on_recording_start(self, params):
            calls.append("board starts")

        def on_recording_stop(self, aborted):
            calls.append("board stops")

        def on_preview_start(self, params):
            calls.append("preview")

    held = HeldStart(calls)
    settings = RecordingSettings(
        fps=FPS,
        duration_s=100.0,
        save_dir=str(tmp_path / "rec" / "001"),
        save_method="raw",
        trigger_source="managed",
    )
    plugins = PluginManager([held, NextBoard(fake_system, 5000)])
    controller = RecordingController(fake_system, settings, plugins)
    start = threading.Thread(
        target=controller.start_recording, kwargs={"plugin_params": {"board": {}}}
    )
    start.start()
    try:
        wait_until(lambda: calls, timeout=10)
        controller.stop_recording()
        controller.join(20)
        ended = ["held starts", "held stops", "board stops", "preview"]
        assert calls == ended
        # The hook still has the hardware: no other take may start.
        again = controller.start_recording(confirm_overwrite=True)
        assert again.status == StartResult.BUSY
        if closed:
            controller.close()
    finally:
        held.answered.set()
        start.join(10)
    # What it armed is stopped again, the next board was not armed at all, and the
    # preview has its trigger back, unless octacam was closed meanwhile.
    ended += ["held armed", "held stops", "board stops"]
    assert calls == (ended if closed else [*ended, "preview"])


def test_nothing_starts_moving_after_a_stop(fake_system, tmp_path):
    # The first frames were in, and the first-frame hooks (a motor) waited for the
    # start hooks to end.
    calls = []
    held = HeldStart(calls)
    settings = RecordingSettings(
        fps=FPS,
        duration_s=100.0,
        save_dir=str(tmp_path / "rec" / "001"),
        save_method="raw",
        trigger_source="software",
    )
    controller = RecordingController(
        fake_system, settings, PluginManager([held]), auto_preview=False
    )
    start = threading.Thread(target=controller.start_recording)
    start.start()
    try:
        wait_until(lambda: calls, timeout=10)
        takes = [camera.take for camera in fake_system]
        wait_until(lambda: all(take.started for take in takes), timeout=10)
        time.sleep(0.3)  # the monitor has seen them
        controller.stop_recording()
    finally:
        held.answered.set()
        start.join(10)
        controller.join(20)
    assert calls == ["held starts", "held armed", "held stops"]


@pytest.mark.parametrize("trouble", [None, "hangs", "fails"])
def test_a_plugin_s_file_is_written_as_the_take_s_own_are(
    fake_system, tmp_path, monkeypatch, trouble
):
    folder = tmp_path / "rec" / "001"
    facts = folder / INFO_DIR / "twophoton.json"
    answers = threading.Event()
    atomic_write, release_folder = files_module.atomic_write, Take.release_folder
    there = []

    def write(path, *args):
        if path == facts and trouble == "hangs":
            answers.wait(20)
        if path == facts and trouble == "fails":
            raise OSError("no space left")
        return atomic_write(path, *args)

    def release(self):
        there.append(facts.exists())
        release_folder(self)

    monkeypatch.setattr(files_module, "atomic_write", write)
    monkeypatch.setattr(Take, "release_folder", release)
    if trouble == "hangs":
        monkeypatch.setattr(take_module, "FILES_TIMEOUT_S", 0.3)
    settings = RecordingSettings(
        fps=FPS,
        duration_s=0.2,
        save_dir=str(folder),
        save_method="raw",
        trigger_source="software",
    )
    controller = RecordingController(
        fake_system, settings, PluginManager([TwoPhotonPlugin()]), auto_preview=False
    )
    params = {"twophoton": {"match_thorimage": False}}
    try:
        assert controller.start_recording(plugin_params=params).ok
        controller.join(10)
        assert controller.state == "idle"
        errors = [e["message"] for e in controller.events if e["level"] == "error"]
    finally:
        answers.set()
    if trouble is None:
        # `octacam process` pairs the take by it as soon as the folder is free.
        assert there == [True]
        assert json.loads(facts.read_text())["armed"] is True
        assert not errors
    else:
        assert len(errors) == 1 and "twophoton.json" in errors[0]
    if trouble == "fails":
        assert not is_provisional(
            json.loads((folder / INFO_DIR / "recording_summary.json").read_text())
        )


# ------------------------------------------------------------ hanging writer


def test_closing_a_hanging_writer_ends(monkeypatch):
    monkeypatch.setattr(writer_module, "FINALIZE_TIMEOUT_S", 0.3)
    killed = threading.Event()

    class Hanging(AsyncFrameWriter):
        def _open_sink(self, filename, fps, frame_size):
            pass

        def _write_frame(self, frame):
            killed.wait(20)
            raise BrokenPipeError

        def _close_sink(self):
            pass

        def _kill_sink(self):
            killed.set()

    writer = Hanging(max_queue_size=2)
    writer.open("x", 30.0, (4, 4))
    for _ in range(4):
        writer.write(b"")  # type: ignore[arg-type]
    started = time.monotonic()
    writer.close(fill_after=3)
    assert time.monotonic() - started < 5
    assert writer.failed


# ---------------------------------------------------------------- grab loops


def test_the_fps_readout_of_a_silent_camera_is_zero(monkeypatch):
    now = {"s": 100.0}
    monkeypatch.setattr("octacam.cameras.base.time.monotonic", lambda: now["s"])
    slot = LatestFrame()
    slot.note_delivery()
    slot.refresh_fps([0, 20_000_000, 40_000_000])
    assert slot.fps == pytest.approx(50.0)
    now["s"] += 1.5
    assert slot.fps == 0.0
    # A slow camera is not silent between two frames.
    slot.note_delivery()
    slot.refresh_fps([0, 4_000_000_000])
    now["s"] += 5
    assert slot.fps == pytest.approx(0.25)


def test_fetches_that_fail_at_once_are_slowed_down():
    stop = threading.Event()
    backoff = FetchBackoff("x", stop)

    def fetches(for_s, takes_s=0.0):
        calls, started = 0, time.monotonic()
        while time.monotonic() - started < for_s:
            backoff.before()
            time.sleep(takes_s)
            backoff.after(delivered=False)
            calls += 1
        return calls

    # A fast camera can deliver a burst of incomplete frames.
    assert fetches(0.15, takes_s=0.001) > 50
    fetches(0.5)
    assert fetches(0.5) < 15


@pytest.mark.parametrize("recording", [False, True])
def test_an_unplugged_camera_takes_no_whole_cpu(fake_system, tmp_path, recording):
    backend = next(c for c in fake_system if c.serial_number == "FAKE-1").backend
    calls = []

    def unplugged(*_args):
        calls.append(time.monotonic())

    if recording:
        backend.retrieve_external = unplugged
        _record(fake_system, tmp_path, FailingBoard(fake_system, {}, count=50))
    else:
        backend.retrieve_freerun = unplugged
        fake_system.start_preview("free_running", FPS)
        time.sleep(1)
        fake_system.stop()
    late = [t for t in calls if t > calls[0] + 0.5]
    assert 0 < len(late) < 30 * (late[-1] - late[0])


def test_one_unplugged_camera_does_not_end_the_preview(fake_system):
    broken = next(c for c in fake_system if c.serial_number == "FAKE-1")

    def unplugged(*_args):
        raise BackendError("device was removed")

    broken.start_preview = unplugged
    assert fake_system.start_preview("software") == {"FAKE-1": "device was removed"}
    broken.set_trigger_source = unplugged
    with pytest.raises(BackendError, match="camera FAKE-1 does not respond"):
        fake_system.set_trigger_source(True)


def test_a_running_take_has_a_provisional_summary(fake_system, tmp_path):
    # What stays when octacam dies in the middle: `process` and `check` go by it.
    seen = []

    def during(_controller):
        path = tmp_path / "rec" / "001" / INFO_DIR / "recording_summary.json"
        seen.append(json.loads(path.read_text()))

    _folder, summary, _check, _errors = _record(
        fake_system, tmp_path, Board(fake_system, 50), during
    )
    assert is_provisional(seen[0])
    assert not is_provisional(summary)
