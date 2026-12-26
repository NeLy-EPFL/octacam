"""RecordingController tests: pure-unit + emulator integration."""

import json

import pytest
from helpers import camera_stats, wait_until

from octacam.cameras import CameraSystem
from octacam.config import RecordingSettings
from octacam.controller import RecordingController, StartResult
from octacam.pulses import PulseClock
from octacam.take import DeliveryProfile, capture_frame_count, check_sync
from octacam.transform import DisplayTransform

EMULATED_SERIALS = ["0815-0000", "0815-0001"]
# Where a recording writes everything but its videos (recording_format.
# RECORDING_INFO_DIRNAME), spelled out so a rename of the on-disk layout is caught.
INFO_DIR = "octacam_recording"


# ------------------------------------------------------------------- units


def test_build_recording_summary():
    from octacam.recording_format import build_recording_summary

    cam = camera_stats(
        serial="S0",
        frame_size=(240, 320),
        frames=500,
        dropped=[k in (137, 411) for k in range(500)],
        transform=DisplayTransform(rotation_deg=90),
    )
    settings = RecordingSettings(
        fps=100.0, duration_s=5.0, save_method="ffmpeg", record_form="display"
    )
    summary = build_recording_summary(
        settings, [cam], start_wall_ns=1_700_000_000_000_000_000, aborted=False
    )
    assert summary["schema_version"] == 4
    assert summary["completed"] is None  # not given: unknown
    assert summary["fps_target"] == 100.0
    assert summary["save_method"] == "ffmpeg"
    assert summary["record_form"] == "display"
    assert "trigger pulse" in summary["dropped_frames_note"]
    assert summary["pulse_train"] is None  # no clock passed
    assert summary["sync"] == {"ok": True, "warnings": [], "notes": []}
    assert summary["start_time"].startswith("20")
    (entry,) = summary["cameras"]
    assert entry["file"] == "cam0.mkv"
    assert entry["pixel_format"] == "Mono8"
    assert entry["frames"] == 500 and entry["start_timestamp_ns"] == 1_000_000
    assert entry["dropped"] == 2 and entry["dropped_indices"] == [137, 411]
    assert entry["missed_pulses"] == 0 and entry["missed_pulse_indices"] == []
    assert entry["writer_dropped"] == 0 and entry["stream"] == {}
    assert entry["writer_skipped"] == 0 and entry["writer_skipped_pulse_indices"] == []
    # No fallbacks -> the series is entirely the camera's hardware timestamp.
    assert entry["timestamp_source"] == "hardware"
    assert entry["host_fallback_count"] == 0
    assert (entry["width"], entry["height"]) == (240, 320)
    assert entry["transform"] == {"rotation_deg": 90, "flip_h": False, "flip_v": False}
    assert entry["transform_applied"] is True

    # sensor form never flags the transform as baked in, even when non-identity.
    sensor_summary = build_recording_summary(
        dataclasses_replace(settings, record_form="sensor"), [cam], 0, aborted=False
    )
    assert sensor_summary["cameras"][0]["transform_applied"] is False
    assert sensor_summary["start_time"] is None


def test_a_plugin_ended_take_length_survives_a_timestamp_jump():
    # Tommy's review: a GS3's +128 s timestamp glitch made a 1 s take read 131 s
    # from its first-to-last timestamps. 100 pulses at 100 fps, one missed.
    from octacam.recording_format import _real_duration_s

    pulses = [p for p in range(100) if p != 40]
    stamps = [10**9 + 10_000_000 * p + (128 * 10**9 if p > 70 else 0) for p in pulses]
    cam = camera_stats(frames=99, timestamp_ns=stamps, pulse_index=pulses)
    settings = RecordingSettings(fps=100.0, duration_s=5.0)
    assert _real_duration_s(settings, [cam]) == 1.0


PERIOD_125_FPS = 8_000_000
BASLER = DeliveryProfile("BaslerBackend", "acA1920-150um", 1920, 1200, "Mono8", 2000)
GS3 = DeliveryProfile("FlirBackend", "GS3-U3-41C6NIR", 2048, 2048, "Mono8", 2000)


def _sync_camera(name, latency_ns, *, started_late=0, frames=16, **extra):
    """A finished camera as check_sync reads it: `frames` frames of a train at
    125 fps, each reaching the host `latency_ns` after its pulse, the whole
    video `started_late` pulses behind the train.
    """
    t0 = 1_700_000_000_000_000_000
    return camera_stats(
        name,
        frames=frames,
        arrival_ns=[
            t0 + (p + started_late) * PERIOD_125_FPS + latency_ns for p in range(frames)
        ],
        **extra,
    )


def _check(cameras, profiles):
    """check_sync of a completed 16-pulse managed train every camera recorded."""
    clock = PulseClock(PERIOD_125_FPS, 16, "managed")
    return check_sync(
        cameras, [c.name for c in cameras], clock, profiles, completed=True
    )


def test_check_sync_does_not_compare_unlike_cameras():
    # The rig at 125 fps: a 2048^2 GS3 frame reaches the host 6 ms (0.75 of a
    # period) after an acA1920 frame of the same pulse. Compared as if alike,
    # every GS3 read as "started 1 pulse late".
    cams = [
        _sync_camera("b0", 6_700_000),
        _sync_camera("b1", 6_800_000),
        _sync_camera("f0", 12_700_000),
        _sync_camera("f1", 12_600_000),
    ]
    sync = _check(cams, {"b0": BASLER, "b1": BASLER, "f0": GS3, "f1": GS3})
    assert sync["ok"], sync
    assert sync["start_offsets"] == {"b0": 0, "b1": 0, "f0": 0, "f1": 0}
    assert sync["warnings"] == []
    (note,) = sync["notes"]
    assert "[b0, b1]" in note and "[f0, f1]" in note, note
    assert not sync["start_checked"]
    alike = _check(cams[:2], {"b0": BASLER, "b1": BASLER})
    assert alike["start_checked"] and not alike["notes"]


def test_check_sync_note_names_what_differs():
    # The capillary rig: two GS3s alike but for their ROI. The note must read as
    # information and say why these two were not compared.
    top = GS3._replace(width=1024, height=2048)
    bottom = GS3._replace(width=2048, height=1024)
    cams = [_sync_camera("top", 12_700_000), _sync_camera("bottom", 7_500_000)]
    sync = _check(cams, {"top": top, "bottom": bottom})
    assert sync["ok"] and sync["warnings"] == [], sync
    (note,) = sync["notes"]
    assert "not an error" in note, note
    assert (
        "frame size (top 1024\N{MULTIPLICATION SIGN}2048, bottom "
        "2048\N{MULTIPLICATION SIGN}1024)" in note
    ), note
    for same in ("model", "pixel format", "exposure", "backend"):
        assert f"{same} (" not in note, note


def test_check_sync_note_names_each_differing_field_per_group():
    cams = [
        _sync_camera("b0", 6_700_000),
        _sync_camera("b1", 6_800_000),
        _sync_camera("f0", 12_700_000),
    ]
    sync = _check(cams, {"b0": BASLER, "b1": BASLER, "f0": GS3})
    (note,) = sync["notes"]
    assert f"model ([b0, b1] {BASLER.model}, f0 {GS3.model})" in note, note
    assert (
        "frame size ([b0, b1] 1920\N{MULTIPLICATION SIGN}1200, f0 "
        "2048\N{MULTIPLICATION SIGN}2048)" in note
    ), note
    assert "exposure (" not in note, note  # both 2000 us


def test_check_sync_still_catches_a_like_camera_a_pulse_late():
    cams = [
        _sync_camera("b0", 6_700_000),
        _sync_camera("f0", 12_700_000),
        _sync_camera("f1", 12_600_000, started_late=1),
    ]
    sync = _check(cams, {"b0": BASLER, "f0": GS3, "f1": GS3})
    assert not sync["ok"]
    assert sync["start_offsets"] == {"f0": 0, "f1": 1}
    assert any("f1 started 1 pulse(s) late" in w for w in sync["warnings"]), sync
    # b0 has no like camera: its start was not checked, and a note says so.
    (note,) = sync["notes"]
    assert "[b0]" in note and "[f0, f1]" in note, note


def _check_external(cameras, profiles, *, train_pulses):
    clock = PulseClock(PERIOD_125_FPS, None, "external", fill=False)
    return check_sync(
        cameras,
        [c.name for c in cameras],
        clock,
        profiles,
        completed=True,
        train_pulses=train_pulses,
    )


def test_check_sync_trusts_spans_of_the_pulses_the_source_reported():
    # The 2P rig (2026-10-16): six acA1920s on one USB bus, a board that stops
    # before the take ends. First frames arrived up to 2.4 periods apart, read
    # as "started N pulse(s) late" on every take, yet every camera recorded
    # every pulse. Spans of the reported count prove the common start, the
    # 960x480 one included.
    cams = [
        _sync_camera("b0", 6_700_000, frames=32),
        _sync_camera("b1", 6_700_000 + 19_000_000, frames=32),
        _sync_camera("b2", 6_700_000 + 4_500_000, frames=32),
        _sync_camera("f0", 12_700_000, frames=32),
    ]
    profiles = {"b0": BASLER, "b1": BASLER, "b2": BASLER, "f0": GS3}
    sync = _check_external(cams, profiles, train_pulses=32)
    assert sync["ok"] and sync["warnings"] == [], sync
    assert sync["start_offsets"] == {"b0": 0, "b1": 0, "b2": 0, "f0": 0}
    (note,) = sync["notes"]
    assert "32 pulses" in note and "frame count" in note, note
    # No count reported (an octacam Stop, a board too old to count): the
    # arrivals still decide.
    sync = _check_external(cams, profiles, train_pulses=None)
    assert not sync["ok"]
    assert sync["start_offsets"]["b1"] is None


def test_check_sync_equal_spans_short_of_the_train_prove_nothing():
    # Tommy's review: one camera misses the last pulse, the other the first;
    # both span 31 of 32. Equal spans alone read that as aligned; against the
    # reported 32 neither is proven, and the arrivals show B a pulse late.
    cams = [
        _sync_camera("a", 12_700_000, frames=31),
        _sync_camera("b", 12_600_000, frames=31, started_late=1),
    ]
    sync = _check_external(cams, {"a": GS3, "b": GS3}, train_pulses=32)
    assert not sync["ok"]
    assert sync["start_offsets"] == {"a": 0, "b": 1}


def test_check_sync_unequal_spans_fall_back_to_arrival():
    # A camera that missed the train's first pulse spans one pulse fewer.
    cams = [
        _sync_camera("f0", 12_700_000, frames=32),
        _sync_camera("f1", 12_600_000, frames=31, started_late=1),
    ]
    sync = _check_external(cams, {"f0": GS3, "f1": GS3}, train_pulses=32)
    assert not sync["ok"]
    assert sync["start_offsets"] == {"f0": 0, "f1": 1}


def test_check_sync_latency_is_the_floor_of_the_first_second():
    # A grab stall at the start delivers a burst late; the camera's latency is
    # its fastest delivery, not its median over the first frames.
    late = _sync_camera("f1", 12_600_000, frames=200)
    late.arrival_ns[:12] = [late.arrival_ns[11] + 50_000 * k for k in range(12)]
    cams = [_sync_camera("f0", 12_700_000, frames=200), late]
    sync = _check(cams, {"f0": GS3, "f1": GS3})
    assert sync["start_offsets"] == {"f0": 0, "f1": 0}, sync


def test_check_sync_latency_ignores_one_early_outlier():
    # Tommy's review: with the bare minimum one early frame decided the offset.
    # A frame stamped two periods early (a host clock step) must not read as the
    # other camera starting late.
    early = _sync_camera("f0", 12_700_000, frames=200)
    early.arrival_ns[40] -= 2 * PERIOD_125_FPS
    cams = [early, _sync_camera("f1", 12_600_000, frames=200)]
    sync = _check(cams, {"f0": GS3, "f1": GS3})
    assert sync["start_offsets"] == {"f0": 0, "f1": 0}, sync


def test_check_sync_compares_a_camera_without_a_profile_with_none():
    cams = [_sync_camera("f0", 12_700_000), _sync_camera("f1", 0, started_late=1)]
    sync = _check(cams, {"f0": GS3, "f1": None})
    assert sync["ok"] and sync["start_offsets"] == {}, sync
    assert len(sync["notes"]) == 1


def test_check_sync_flags_frames_the_writer_skipped():
    cams = [
        _sync_camera("f0", 12_700_000),
        _sync_camera("f1", 12_600_000, writer_skipped=[7, 8]),
    ]
    sync = _check(cams, {"f0": GS3, "f1": GS3})
    assert not sync["ok"]
    (warning,) = sync["warnings"]
    assert "f1" in warning and "2 frame(s)" in warning and "pulse_index" in warning
    from octacam.recording_format import build_recording_summary

    summary = build_recording_summary(
        RecordingSettings(fps=125.0), cams, 0, aborted=False, sync=sync
    )
    entry = summary["cameras"][1]
    assert entry["writer_skipped"] == 2 and entry["writer_skipped_pulse_indices"] == [
        7,
        8,
    ]
    assert summary["sync"]["ok"] is False


def test_check_sync_flags_a_camera_on_a_clock_of_its_own():
    cams = [
        _sync_camera("f0", 12_700_000),
        _sync_camera("f1", 12_600_000, clock_mismatch=True),
    ]
    sync = _check(cams, {"f0": GS3, "f1": GS3})
    assert not sync["ok"]
    (warning,) = sync["warnings"]
    assert "f1" in warning and "free-running" in warning


def test_check_sync_flags_a_recording_camera_with_no_frame():
    cams = [_sync_camera("f0", 12_700_000), _sync_camera("f1", 0, frames=0)]
    sync = _check(cams, {"f0": GS3, "f1": GS3})
    assert not sync["ok"]
    assert any("f1 recorded no frame" in w for w in sync["warnings"]), sync


def test_check_sync_flags_a_camera_that_did_not_start():
    cams = [_sync_camera("f0", 12_700_000), camera_stats("f1")]
    clock = PulseClock(PERIOD_125_FPS, 16, "managed")
    sync = check_sync(cams, ["f0"], clock, {"f0": GS3, "f1": GS3}, completed=True)
    assert not sync["ok"]
    assert any("f1 did not start recording" in w for w in sync["warnings"]), sync


def test_check_sync_trusts_the_software_trigger_sequence():
    # Frame 0 answers trigger 0 in every camera: one that merely delivers a
    # period later did not start late.
    cams = [
        _sync_camera("f0", 12_700_000),
        _sync_camera("f1", 12_600_000, started_late=1),
    ]
    clock = PulseClock(PERIOD_125_FPS, 16, "software")
    sync = check_sync(cams, ["f0", "f1"], clock, {"f0": GS3, "f1": GS3}, completed=True)
    assert sync["ok"] and sync["start_offsets"] == {"f0": 0, "f1": 0}, sync


def test_timestamp_source_derivation():
    from octacam.recording_format import _timestamp_source

    assert _timestamp_source(0, 0) is None  # no frames
    assert _timestamp_source(500, 0) == "hardware"  # never fell back
    assert _timestamp_source(500, 500) == "host"  # host-only backend
    assert _timestamp_source(500, 3) == "mixed"  # stray zeros


def test_build_timestamps_arrays():
    import numpy as np

    from octacam.recording_format import build_timestamps_arrays

    def camera(name, timestamps, dropped):
        n = len(timestamps)
        return camera_stats(
            name,
            timestamp_ns=timestamps,
            dropped=dropped,
            missed=dropped[:n],
            pulse_index=list(range(n)),
            arrival_ns=[t + 5 for t in timestamps],
        )

    cams = [
        camera("cam0", [10, 20, 30], [False, True, False]),
        # Different length (ragged) -- long format handles it naturally.
        camera("cam1", [100, 200], [False, False]),
        # Zero-frame camera contributes empty arrays.
        camera("cam2", [], []),
        # Defensive: a length skew truncates to the shared minimum, never raises.
        camera("cam3", [1, 2, 3], [True]),
    ]
    arrays = build_timestamps_arrays(cams)

    assert arrays["cam0/timestamp_ns"].dtype == np.int64
    assert arrays["cam0/dropped"].dtype == np.bool_
    assert arrays["cam0/missed"].dtype == np.bool_
    assert arrays["cam0/pulse_index"].dtype == np.int64
    assert arrays["cam0/arrival_ns"].dtype == np.int64
    assert list(arrays["cam0/timestamp_ns"]) == [10, 20, 30]
    assert list(arrays["cam0/dropped"]) == [False, True, False]
    assert list(arrays["cam0/pulse_index"]) == [0, 1, 2]
    assert list(arrays["cam0/arrival_ns"]) == [15, 25, 35]
    assert list(arrays["cam1/timestamp_ns"]) == [100, 200]
    assert len(arrays["cam2/timestamp_ns"]) == 0
    assert len(arrays["cam2/dropped"]) == 0
    assert list(arrays["cam3/timestamp_ns"]) == [1]  # truncated to len(dropped)
    assert list(arrays["cam3/dropped"]) == [True]


def dataclasses_replace(obj, **kw):
    import dataclasses

    return dataclasses.replace(obj, **kw)


def test_capture_frame_count():
    # octacam-clocked triggers cap at the intended pulse count round(fps*dur)...
    assert (
        capture_frame_count(
            RecordingSettings(fps=80.0, duration_s=10.0, trigger_source="software")
        )
        == 800
    )
    assert (
        capture_frame_count(
            RecordingSettings(fps=80.0, duration_s=10.0, trigger_source="managed")
        )
        == 800
    )
    assert (
        capture_frame_count(
            RecordingSettings(fps=30.0, duration_s=2.5, trigger_source="software")
        )
        == 75
    )
    # ...an external trigger's pulse count is unknown, so it stays uncapped.
    assert (
        capture_frame_count(
            RecordingSettings(fps=80.0, duration_s=10.0, trigger_source="external")
        )
        is None
    )
    # Defensive: never cap a recording to zero frames.
    assert (
        capture_frame_count(
            RecordingSettings(fps=0.0, duration_s=10.0, trigger_source="software")
        )
        is None
    )
    assert (
        capture_frame_count(
            RecordingSettings(fps=1.0, duration_s=0.1, trigger_source="software")
        )
        == 1
    )


def test_update_settings_validation(monkeypatch):
    system = CameraSystem.pending()
    rates: list[float] = []
    monkeypatch.setattr(system, "set_software_trigger_frequency", rates.append)
    controller = RecordingController(system, RecordingSettings(), auto_preview=False)
    with pytest.raises(ValueError):
        controller.update_settings(codec="vp9")
    with pytest.raises(ValueError):
        controller.update_settings(fps=0)
    with pytest.raises(ValueError):
        controller.update_settings(trigger_source="quantum")
    with pytest.raises(ValueError):
        controller.update_settings(no_such_field=1)
    # writer_queue_size must be a real int >= 1 (bool/float/sub-1 rejected).
    with pytest.raises(ValueError):
        controller.update_settings(writer_queue_size=0)
    with pytest.raises(ValueError):
        controller.update_settings(writer_queue_size=True)
    with pytest.raises(ValueError):
        controller.update_settings(writer_queue_size=3.5)
    assert controller.update_settings(writer_queue_size=100).writer_queue_size == 100
    # max_nvenc_sessions: None = auto-detect (accepted); a non-negative int caps it;
    # bool/negative are rejected.
    assert (
        controller.update_settings(max_nvenc_sessions=None).max_nvenc_sessions is None
    )
    assert controller.update_settings(max_nvenc_sessions=4).max_nvenc_sessions == 4
    with pytest.raises(ValueError):
        controller.update_settings(max_nvenc_sessions=-1)
    with pytest.raises(ValueError):
        controller.update_settings(max_nvenc_sessions=True)
    # Encoder args must be shlex-parseable (bad quoting rejected up front): the
    # writer splits them at open, so every camera's writer would fail to start.
    with pytest.raises(ValueError):
        controller.update_settings(nvenc_params='-c:v h264_nvenc "oops')
    with pytest.raises(ValueError):
        controller.update_settings(ffmpeg_params='-c:v libx264 "oops')
    assert (
        controller.update_settings(nvenc_params="-c:v hevc_nvenc -cq 20").nvenc_params
        == "-c:v hevc_nvenc -cq 20"
    )
    controller.update_settings(fps=42.0)
    assert rates == [42.0]
    with pytest.raises(ValueError, match=r"^Unknown settings: \['self'\]$"):
        controller.update_settings(self=1)


def test_settings_and_names_are_locked_while_recording(tmp_path):
    system = CameraSystem(["FAKE-0"], backend="fake")
    system.load_config(tmp_path)
    system.camera_at(0).set_geometry(width=64, height=48)
    settings = RecordingSettings(
        fps=50.0, duration_s=60.0, save_method="raw", save_dir=str(tmp_path / "rec")
    )
    controller = RecordingController(system, settings, auto_preview=False)
    try:
        assert controller.start_recording().ok
        assert controller.recording_active
        with pytest.raises(RuntimeError):
            controller.update_settings(fps=10.0)
        # A bad change is rejected as such in any state.
        with pytest.raises(ValueError):
            controller.update_settings(fps=0)
        with pytest.raises(ValueError, match=r"^Unknown settings: \['self'\]$"):
            controller.update_settings(self=1)
        with pytest.raises(RuntimeError):
            controller.set_camera_name(0, "other")
    finally:
        controller.close()
    assert controller.get_settings().fps == 50.0
    assert system.camera_at(0).name == "FAKE-0"


def test_update_settings_lone_save_dir_clears_split_halves():
    # Setting save_dir alone (no record_directory/relative_directory in the same
    # patch) must clear the stale split halves -- otherwise relative_save_dir
    # keeps preferring the old relative_directory and the post-recording increment
    # recomposes save_dir from it, discarding the explicitly set path.
    controller = RecordingController(
        CameraSystem.pending(),
        RecordingSettings(
            record_directory="/base",
            relative_directory="240101/001",
            save_dir="/base/240101/001",
        ),
        auto_preview=False,
    )

    merged = controller.update_settings(save_dir="/other/place")
    assert merged.save_dir.endswith("/other/place")
    assert merged.record_directory == ""
    assert merged.relative_directory == ""

    # Editing a split half still recomposes save_dir from the halves (unchanged
    # behaviour), taking precedence over a save_dir supplied in the same patch.
    merged = controller.update_settings(
        record_directory="/b", relative_directory="run/002", save_dir="/ignored"
    )
    assert merged.record_directory == "/b"
    assert merged.relative_directory == "run/002"
    assert merged.save_dir.endswith("/b/run/002")


def test_browse_directory(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "a").mkdir()
    (tmp_path / ".hidden").mkdir()
    # A recording's metadata subfolder is never a place to record into.
    (tmp_path / "octacam_recording").mkdir()
    (tmp_path / "f.txt").write_text("x")

    controller = RecordingController(
        CameraSystem.pending(),
        RecordingSettings(save_dir=str(tmp_path / "rec" / "001")),
        auto_preview=False,
    )

    listing = controller.browse_directory(str(tmp_path))
    assert listing["path"] == str(tmp_path)
    assert listing["entries"] == ["a", "b"]  # sorted, dirs only, no dotfiles/info dir
    assert listing["parent"] == str(tmp_path.parent)
    assert listing["writable"] is True

    # blank path -> the nearest existing ancestor of the current save_dir
    assert controller.browse_directory("")["path"] == str(tmp_path)
    # a not-yet-created path -> its nearest existing ancestor
    assert controller.browse_directory(str(tmp_path / "a" / "x" / "y"))["path"] == str(
        tmp_path / "a"
    )


# ------------------------------------------------- emulator integration


@pytest.fixture
def camera_system(tmp_path):
    from octacam.cameras import CameraSystem

    system = CameraSystem(EMULATED_SERIALS, backend="basler")
    assert len(system) == 2, "PYLON_CAMEMU=2 expected"
    system.load_config(tmp_path)  # no .pfs files: emulator defaults
    yield system
    system.close()


def collect_states(controller):
    states = []
    controller.add_listener(
        lambda kind, payload: (
            states.append(payload["state"]) if kind == "state" else None
        )
    )
    return states


def test_deferred_startup_ready_attach_and_fail(camera_system):
    from octacam.cameras import CameraSystem

    # The GUI starts the controller against a hardware-free placeholder so the
    # web server can serve before the cameras open.
    pending = CameraSystem.pending()
    assert len(pending) == 0
    controller = RecordingController(
        pending, RecordingSettings(), auto_preview=False, ready=False
    )
    assert controller.ready is False
    snap = controller.snapshot()
    assert (
        snap["ready"] is False and snap["cameras"] == [] and snap["init_error"] is None
    )

    # Attaching the real system (as the init thread does) flips ready and the
    # snapshot now reports the live cameras.
    controller.attach_system(camera_system)
    assert controller.ready is True
    snap = controller.snapshot()
    assert snap["ready"] is True
    assert [c["serial"] for c in snap["cameras"]] == EMULATED_SERIALS
    # Don't close(): the attached system is the fixture's, closed by its teardown.

    # A failed init leaves ready False, records the reason, and logs an event.
    broken = RecordingController(
        CameraSystem.pending(), RecordingSettings(), auto_preview=False, ready=False
    )
    events = []
    broken.add_listener(
        lambda kind, payload: events.append(payload) if kind == "event" else None
    )
    broken.fail_init("Could not open the cameras: boom")
    assert broken.ready is False
    assert broken.init_error == "Could not open the cameras: boom"
    assert broken.snapshot()["init_error"] == "Could not open the cameras: boom"
    assert any("boom" in e["message"] and e["level"] == "error" for e in events)
    broken.close()


def test_full_recording_cycle(camera_system, tmp_path):
    save_dir = tmp_path / "rec" / "001-trial"
    settings = RecordingSettings(fps=50.0, duration_s=1.5, save_dir=str(save_dir))
    controller = RecordingController(camera_system, settings, auto_preview=False)
    states = collect_states(controller)

    result = controller.start_recording()
    assert result.ok, result.message
    busy = controller.start_recording()
    assert busy.status == StartResult.BUSY

    controller.join(timeout=20)
    assert controller.state == "idle"
    assert states[0] == "waiting"
    assert "recording" in states and states[-1] == "idle"

    videos = sorted(save_dir.glob("*.mkv"))
    assert len(videos) == 2
    for video in videos:
        assert video.stat().st_size > 0
    # Timestamps are opt-in.
    assert not (save_dir / INFO_DIR / "timestamps.npz").exists()

    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    assert summary["record_form"] == "display"
    assert len(summary["cameras"]) == 2
    for cam in summary["cameras"]:
        assert 50 <= cam["frames"] <= 100  # ~75 frames at 50 fps x 1.5 s
        assert cam["transform_applied"] is False  # no display config -> identity
        assert cam["start_timestamp_ns"]

    # the save dir auto-incremented for the next trial
    assert controller.get_settings().save_dir.endswith("002-trial")

    snapshot = controller.snapshot()
    assert snapshot["state"] == "idle"
    assert len(snapshot["cameras"]) == 2
    assert all(c["frames"] > 0 for c in snapshot["cameras"])


def test_abort_recording(camera_system, tmp_path):
    save_dir = tmp_path / "abort" / "001"
    settings = RecordingSettings(fps=50.0, duration_s=60.0, save_dir=str(save_dir))
    controller = RecordingController(camera_system, settings, auto_preview=False)
    assert controller.start_recording().ok

    wait_until(lambda: controller.state == "recording", timeout=10, interval=0.05)
    assert controller.state == "recording"

    controller.stop_recording(abort=True)
    controller.join(timeout=20)
    assert controller.state == "idle"
    # an aborted recording does not increment the save dir
    assert controller.get_settings().save_dir.endswith("001")
    assert any(e["message"] == "Recording aborted" for e in controller.events)


def test_plugin_hooks_fire_during_recording(camera_system, tmp_path):
    from octacam.plugins.base import Plugin, PluginManager

    calls = []

    class Spy(Plugin):
        name = "spy"

        def on_recording_start(self, params):
            calls.append(("start", params))

        def on_first_frame(self, params):
            calls.append(("first_frame", params))

        def on_recording_stop(self, aborted):
            calls.append(("stop", aborted))

    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(tmp_path / "rec" / "001")
    )
    controller = RecordingController(
        camera_system, settings, PluginManager([Spy()]), auto_preview=False
    )
    params = {"spy": {"value": 1}, "other": {"value": 2}}
    assert controller.start_recording(plugin_params=params).ok
    controller.join(timeout=20)

    first_frames = [c for c in calls if c[0] == "first_frame"]
    assert len(first_frames) == 1, "on_first_frame must fire exactly once"
    assert first_frames[0][1] == {"value": 1}  # the plugin's own slice
    assert ("start", {"value": 1}) in calls
    assert ("stop", False) in calls  # completed, not aborted


def test_stop_waits_for_start_hooks_before_dispatching(camera_system, tmp_path):
    """Aborting in the window right after a recording starts must not let
    on_recording_stop overtake a still-running on_recording_start -- otherwise a
    hardware cancel could be sent before its arm (leaving the rig armed after the
    cameras stopped). The monitor waits for the off-lock start hooks to finish.
    """
    import threading as _t

    from octacam.plugins.base import Plugin, PluginManager

    start_entered = _t.Event()
    release_start = _t.Event()
    stop_called = _t.Event()
    order: list[str] = []

    class Gate(Plugin):
        name = "gate"

        def on_recording_start(self, params):
            order.append("start_enter")
            start_entered.set()
            release_start.wait(5)  # hold the start hook open
            order.append("start_exit")

        def on_recording_stop(self, aborted):
            order.append("stop")
            stop_called.set()

    settings = RecordingSettings(
        fps=50.0, duration_s=60.0, save_dir=str(tmp_path / "rec" / "001")
    )
    controller = RecordingController(
        camera_system, settings, PluginManager([Gate()]), auto_preview=False
    )
    # start_recording dispatches on_recording_start synchronously (off-lock), so
    # run it on its own thread while we abort from the main thread.
    starter = _t.Thread(
        target=lambda: controller.start_recording(plugin_params={"gate": {}})
    )
    starter.start()
    assert start_entered.wait(5), "on_recording_start should have been dispatched"

    controller.stop_recording(abort=True)  # abort while the start hook is held open
    # on_recording_stop must stay blocked until the start hook completes.
    assert not stop_called.wait(0.5), (
        "on_recording_stop fired before start hooks finished"
    )

    release_start.set()  # let on_recording_start return
    starter.join(timeout=10)
    controller.join(timeout=20)
    assert stop_called.wait(5)
    assert order.index("stop") > order.index("start_exit"), order


def test_needs_confirm_on_existing_dir(camera_system, tmp_path):
    save_dir = tmp_path / "exists"
    save_dir.mkdir()
    controller = RecordingController(
        camera_system,
        RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(save_dir)),
        auto_preview=False,
    )
    result = controller.start_recording()
    assert result.status == StartResult.NEEDS_CONFIRM
    assert controller.state == "idle"

    validation = controller.validate_save_dir(str(save_dir))
    assert validation["exists"] and validation["creatable"]
    assert validation["free_bytes"] > 0


def test_set_camera_name(camera_system):
    controller = RecordingController(
        camera_system, RecordingSettings(), auto_preview=False
    )

    result = controller.set_camera_name(0, "  left  ")
    assert result == {"index": 0, "serial": EMULATED_SERIALS[0], "name": "left"}
    assert camera_system.cameras[0].name == "left"

    # renaming a camera to its own name is a no-op success
    controller.set_camera_name(0, "left")

    # a name held by another camera, an unsafe name, and a bad index all raise
    with pytest.raises(ValueError):
        controller.set_camera_name(1, "left")
    with pytest.raises(ValueError):
        controller.set_camera_name(0, "a/b")
    with pytest.raises(IndexError):
        controller.set_camera_name(9, "x")
