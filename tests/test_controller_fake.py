"""Full RecordingController record cycle on the fake backend (no hardware/SDK).

Proves the shared controller/grab-loop/writer/timestamps path works end to end
without PYLON_CAMEMU, driven by the same software-trigger timer as the real rig.
"""

import datetime
import json

import pytest
from helpers import wait_until

from octacam import controller as controller_module
from octacam import session_cache
from octacam.cameras import CameraSystem
from octacam.config import RecordingSettings
from octacam.controller import RecordingController, StartResult
from octacam.transform import DisplayTransform

FAKE_SERIALS = ["FAKE-0", "FAKE-1"]
# Where a recording writes everything but its videos (transform.
# RECORDING_INFO_DIRNAME), spelled out so a rename of the on-disk layout is caught.
INFO_DIR = "octacam_recording"


@pytest.fixture
def fake_system(tmp_path):
    system = CameraSystem(FAKE_SERIALS, backend="fake")
    assert len(system) == 2
    system.load_config(tmp_path)
    # Shrink the sensor so x264 encodes trivially fast in CI.
    for camera in system:
        camera.set_geometry(width=320, height=240)
    yield system
    system.close()


def test_fake_full_recording_cycle(fake_system, tmp_path):
    save_dir = tmp_path / "rec" / "001-trial"
    settings = RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(save_dir))
    controller = RecordingController(fake_system, settings, auto_preview=False)

    result = controller.start_recording()
    assert result.ok, result.message
    assert controller.start_recording().status == StartResult.BUSY

    controller.join(timeout=20)
    assert controller.state == "idle"

    videos = sorted(save_dir.glob("*.mkv"))
    assert len(videos) == 2
    for video in videos:
        assert video.stat().st_size > 0
    # Timestamps are opt-in.
    assert not (save_dir / INFO_DIR / "timestamps.npz").exists()

    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    assert len(summary["cameras"]) == 2
    # frames flowed via the software trigger (be lenient on the exact count)
    assert all(c["frames"] >= 20 for c in summary["cameras"])

    assert controller.get_settings().save_dir.endswith("002-trial")
    # No config dir (a bare controller): no config snapshot, no camera files.
    assert not (save_dir / INFO_DIR / "octacam_config.toml").exists()
    assert not list(save_dir.rglob("*.fake"))
    # The folder shows the videos; the summary is in the subfolder.
    assert {p.name for p in save_dir.iterdir()} == {
        "FAKE-0.mkv",
        "FAKE-1.mkv",
        "octacam_recording",
    }
    snapshot = controller.snapshot()
    assert all(c["frames"] > 0 for c in snapshot["cameras"])


def test_all_cameras_capture_the_same_frame_count(fake_system, tmp_path):
    # A software-clocked recording caps each grab loop at round(fps*duration), so
    # the independent per-camera grab loops can't end a frame apart (the teardown
    # race that produced e.g. 801 vs 800 on the real rig).
    save_dir = tmp_path / "rec" / "001-trial"
    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(save_dir), trigger_source="software"
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok
    controller.join(timeout=20)

    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    counts = [c["frames"] for c in summary["cameras"]]
    assert len(counts) == 2
    # Every camera captured the same number, and none exceeded the intended cap.
    assert len(set(counts)) == 1, counts
    assert counts[0] == 50, counts  # round(50 fps * 1.0 s)


def _settings(directory, relative):
    return RecordingSettings(
        fps=50.0,
        duration_s=0.2,
        save_dir=str(directory / relative),
        record_directory=str(directory),
        relative_directory=relative,
        save_method="raw",
    )


def test_a_launch_starts_at_the_first_take_not_recorded_yet(fake_system, tmp_path):
    (tmp_path / "Fly1" / "001").mkdir(parents=True)
    (tmp_path / "Fly1" / "001" / "camera.mp4").touch()
    # `process` moved this one to the server.
    session_cache.record_recording(tmp_path / "Fly1" / "002", "s")
    (tmp_path / "Fly1" / "003").mkdir()  # empty: nothing to lose
    controller = RecordingController(
        fake_system, _settings(tmp_path, "Fly1/001"), auto_preview=False
    )
    controller.start_at_free_take()
    assert controller.snapshot()["settings"]["relative_directory"] == "Fly1/003"


def test_a_running_take_keeps_its_number(fake_system, tmp_path):
    """Choosing a user in another browser looks for a free take; the running one's
    folder is taken, and its end counts up.
    """
    controller = RecordingController(
        fake_system, _settings(tmp_path, "Fly1/001"), auto_preview=False
    )
    assert controller.start_recording().ok
    controller.start_at_free_take()
    assert controller.get_settings().relative_directory == "Fly1/001"
    controller.join(timeout=20)
    assert controller.get_settings().relative_directory == "Fly1/002"


def test_a_take_that_crashed_is_not_reported_as_the_one_before(
    fake_system, tmp_path, monkeypatch
):
    controller = RecordingController(
        fake_system, _settings(tmp_path, "Fly1/001"), auto_preview=False
    )
    assert controller.start_recording().ok
    controller.join(timeout=20)
    assert controller.snapshot()["last_take"]["in_sync"]

    def crash(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(controller_module.Take, "teardown", crash)
    assert controller.start_recording().ok
    controller.join(timeout=20)
    last = controller.snapshot()["last_take"]
    assert last["save_dir"].endswith("Fly1/002") and not last["in_sync"]
    assert "crashed" in last["warnings"][0]


def test_an_overwrite_is_confirmed_for_one_folder(fake_system, tmp_path):
    (tmp_path / "Fly1" / "001").mkdir(parents=True)
    (tmp_path / "Fly1" / "007").mkdir()
    controller = RecordingController(
        fake_system, _settings(tmp_path, "Fly1/001"), auto_preview=False
    )
    asked = controller.start_recording()
    assert asked.save_dir == str(tmp_path / "Fly1" / "001")
    # Another browser changes the folder while the question is open.
    controller.update_settings(relative_directory="Fly1/007")
    again = controller.start_recording(confirm_overwrite=asked.save_dir)
    assert again.status == again.NEEDS_CONFIRM
    assert again.save_dir == str(tmp_path / "Fly1" / "007")
    assert controller.start_recording(confirm_overwrite=again.save_dir).ok
    controller.join(timeout=20)


def test_a_take_after_midnight_warns_about_yesterdays_folder(
    fake_system, tmp_path, monkeypatch
):
    launched, today = datetime.date(2026, 12, 10), datetime.date(2026, 12, 11)
    monkeypatch.setattr(controller_module, "_today", lambda: launched)
    controller = RecordingController(
        fake_system, _settings(tmp_path, "261210/Fly1/001"), auto_preview=False
    )
    warnings = []
    controller.add_listener(
        lambda kind, payload: (
            warnings.append(payload["message"])
            if kind == "event" and payload["level"] == "warning"
            else None
        )
    )
    monkeypatch.setattr(controller_module, "_today", lambda: today)
    assert controller.start_recording().ok
    controller.join(timeout=20)
    (warning,) = [w for w in warnings if "261210" in w]
    assert "today is 261211" in warning


def test_process_leaves_a_running_take_alone_and_keeps_its_every_frame(
    fake_system, tmp_path, monkeypatch, cache_dir
):
    # Another account, with another cache folder, sees no capture marker: it must
    # still tell the running take, whose growing captures transcode without error.
    from octacam import session_cache
    from octacam.process import ProcessOptions, run
    from octacam.process_jobs import NullReporter
    from octacam.recording_format import being_recorded

    folder = tmp_path / "rec" / "001"
    settings = RecordingSettings(fps=50.0, duration_s=3.0, save_dir=str(folder))
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok
    # Listed from the start: octacam may die during the take.
    assert session_cache.all_folders() == [folder.resolve()]
    monkeypatch.setenv("OCTACAM_CACHE_DIR", str(tmp_path / "other-cache"))
    options = ProcessOptions(delete_source=True)
    wait_until(lambda: len(list(folder.glob("*.mkv"))) == 2)
    assert being_recorded(folder)
    with pytest.raises(SystemExit):
        run([folder], options, NullReporter())
    assert controller.recording_active
    assert len(list(folder.glob("*.mkv"))) == 2 and not list(folder.glob("*.mp4"))
    controller.join(timeout=20)

    assert not being_recorded(folder)
    # The transcode refuses any other frame count than the summary's.
    run([folder], options, NullReporter())
    assert len(list(folder.glob("*.mp4"))) == 2 and not list(folder.glob("*.mkv"))


def test_writer_queue_size_reaches_each_writer(fake_system, tmp_path):
    # The config knob must flow settings -> CameraSystem -> Camera -> writer so a
    # deeper queue actually absorbs transient encoder stalls at record time.
    save_dir = tmp_path / "rec" / "001-trial"
    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(save_dir), writer_queue_size=7
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok
    # Writers are open the moment start_recording() returns ok (created under the
    # controller lock), before the countdown ends -- inspect them now.
    for camera in fake_system:
        assert camera.take.writer.max_queue_size == 7
    controller.join(timeout=20)


def test_fake_recording_bakes_process_params_into_snapshot(fake_system, tmp_path):
    import tomllib

    from octacam.config_writer import write_config

    # A rig config the GUI has *not* edited on disk, but whose transcode/transfer
    # the operator overrode live in the Process section.
    config_dir = tmp_path / "cfg"
    write_config(
        config_dir,
        {
            "record": {"fps": 50.0, "directory": "~/data/%y%m%d"},
            "transcode": {"ffmpeg_params": "-c:v libx264 -crf 20"},
            "visualization": [{"name": "grid.mp4", "layout": [["FAKE-0", "FAKE-1"]]}],
            "transfer": {"directory": "~/store", "checksum": True},
        },
    )

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(
        fps=50.0,
        duration_s=1.0,
        save_dir=str(save_dir),
        transcode_ffmpeg_params="-c:v ffv1 -level 3",
        transfer_directory="~/other-store",
        transfer_checksum=False,
    )
    controller = RecordingController(
        fake_system, settings, auto_preview=False, config_dir=config_dir
    )
    assert controller.start_recording().ok
    controller.join(timeout=20)

    # The live Process values land in the recording folder's config snapshot...
    snap = tomllib.loads((save_dir / INFO_DIR / "octacam_config.toml").read_text())
    assert snap["transcode"]["ffmpeg_params"] == "-c:v ffv1 -level 3"
    assert snap["transfer"] == {"directory": "~/other-store", "checksum": False}
    # ...while the untouched sections survive the patched re-emit and the
    # directory template stays unexpanded (a `~`/strftime path, not a date).
    assert snap["visualization"] == [
        {"name": "grid.mp4", "layout": [["FAKE-0", "FAKE-1"]]}
    ]
    assert snap["record"]["directory"] == "~/data/%y%m%d"


def test_fake_recording_snapshot_reproduces_the_live_setup(fake_system, tmp_path):
    from octacam.config import load_config_dir, resolve_config_dir
    from octacam.config_writer import write_config
    from octacam.plugins import PluginManager
    from octacam.plugins.base import Plugin

    # The rig config as loaded. The operator then changes the Record tab, a
    # plugin setting and a camera's exposure live, and saves none of it.
    config_dir = tmp_path / "cfg"
    write_config(
        config_dir,
        {
            "record": {
                "fps": 80.0,
                "duration": 5.0,
                "duration_unit": "minutes",
                "directory": "~/data/%y%m%d",
                "relative_directory": "Fly1/001",
            },
            "plugins": [
                {"name": "lamp", "options": {"device": "/dev/null", "level": 1}}
            ],
        },
    )
    (config_dir / "AUX.fake").write_text("helper\n")  # e.g. a tracking camera's file

    class Lamp(Plugin):
        name = "lamp"

        def snapshot_options(self, params):
            return {"level": params["level"]}

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(
        fps=50.0,
        duration_s=1.0,
        save_dir=str(save_dir),
        record_form="sensor",
        save_frame_timestamps=True,
        writer_queue_size=12,
    )
    controller = RecordingController(
        fake_system,
        settings,
        PluginManager([Lamp()]),
        auto_preview=False,
        config_dir=config_dir,
    )
    controller.set_camera_feature(0, "ExposureTime", 1234.0)
    assert controller.start_recording(plugin_params={"lamp": {"level": 7}}).ok
    controller.join(timeout=20)

    # The recording folder loads back (through its octacam_recording
    # subfolder) as the setup that was recorded, not the rig file's values, and
    # keeps the path templates for a fresh folder...
    config = load_config_dir(resolve_config_dir(save_dir))
    reloaded = RecordingSettings.from_config(config)
    assert reloaded.record_config_values() == settings.record_config_values()
    assert config.record.directory == "~/data/%y%m%d"
    assert config.record.relative_directory == "Fly1/001"
    assert [(p.name, p.options) for p in config.plugins] == [
        ("lamp", {"device": "/dev/null", "level": 7})
    ]
    # ...with each camera's live parameters beside it, plus the rig's other files.
    params = {p.stem: p.read_text() for p in (save_dir / INFO_DIR).glob("*.fake")}
    assert set(params) == {"FAKE-0", "FAKE-1", "AUX"}
    assert "ExposureTime\t1234\n" in params["FAKE-0"]
    assert "ExposureTime\t1234\n" not in params["FAKE-1"]
    # The rig's own config is untouched.
    assert load_config_dir(config_dir).record.fps == 80.0


def test_fake_recording_snapshot_carries_the_live_view_transforms(
    fake_system, tmp_path
):
    from octacam.config import load_config_dir, resolve_config_dir
    from octacam.config_writer import write_config
    from octacam.transform import from_camera_config

    # The View tab rotates one camera and un-flips the other live, unsaved; the
    # recording bakes both in, so a relaunch from it must apply them too.
    config_dir = tmp_path / "cfg"
    write_config(
        config_dir,
        {
            "record": {"fps": 50.0, "duration": 1.0},
            "cameras": [
                {"serial_number": "FAKE-0", "name": "cam0"},
                {"serial_number": "FAKE-1", "name": "cam1", "scale_x": -1.0},
            ],
        },
    )
    fake_system.apply_display_config(load_config_dir(config_dir).cameras)
    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(save_dir))
    controller = RecordingController(
        fake_system, settings, auto_preview=False, config_dir=config_dir
    )
    controller.set_camera_transform(0, 1.0, 1.0, 90)
    controller.set_camera_transform(1, 1.0, 1.0, 0)
    assert controller.start_recording().ok
    controller.join(timeout=20)

    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    recorded = {c["serial"]: c["transform"] for c in summary["cameras"]}
    reloaded = {
        c.serial_number: from_camera_config(c).to_dict()
        for c in load_config_dir(resolve_config_dir(save_dir)).cameras
    }
    assert reloaded == recorded
    assert recorded["FAKE-0"]["rotation_deg"] == 90 and not recorded["FAKE-1"]["flip_h"]
    # The rig's own config is untouched.
    assert load_config_dir(config_dir).cameras[1].scale_x == -1.0


def test_fake_recording_snapshot_is_verbatim_when_nothing_changed(
    fake_system, tmp_path
):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    text = "# rig notes survive\n[record]\nfps = 50.0\nduration = 1.0\n"
    (config_dir / "octacam_config.toml").write_text(text)

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(save_dir))
    controller = RecordingController(
        fake_system, settings, auto_preview=False, config_dir=config_dir
    )
    assert controller.start_recording().ok
    controller.join(timeout=20)

    info_dir = save_dir / INFO_DIR
    assert (info_dir / "octacam_config.toml").read_text() == text
    # The camera files are the live camera state, so they are always written.
    assert {p.name for p in info_dir.glob("*.fake")} == {"FAKE-0.fake", "FAKE-1.fake"}


def test_recording_into_the_config_dir_leaves_the_rig_files_alone(
    fake_system, tmp_path
):
    from octacam.config import load_config_dir

    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "octacam_config.toml").write_text("[record]\nfps = 10.0\n")
    (config_dir / "FAKE-0.fake").write_text("rig\n")

    settings = RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(config_dir))
    controller = RecordingController(
        fake_system, settings, auto_preview=False, config_dir=config_dir
    )
    assert controller.start_recording(confirm_overwrite=True).ok
    controller.join(timeout=20)

    assert (config_dir / "octacam_config.toml").read_text() == "[record]\nfps = 10.0\n"
    assert (config_dir / "FAKE-0.fake").read_text() == "rig\n"
    assert not (config_dir / "FAKE-1.fake").exists()
    # The recording's own snapshot went to its subfolder, clear of the rig's.
    info_dir = config_dir / INFO_DIR
    assert load_config_dir(info_dir).record.fps == 50.0  # the live value
    assert {p.name for p in info_dir.glob("*.fake")} == {"FAKE-0.fake", "FAKE-1.fake"}


def test_recording_layout_keeps_only_videos_at_the_top(fake_system, tmp_path):
    import numpy as np

    from octacam.config import load_config_dir, resolve_config_dir
    from octacam.recording_format import recording_info_dir, recording_summary_path

    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "octacam_config.toml").write_text("[record]\nfps = 50.0\n")
    (config_dir / "AUX.fake").write_text("helper\n")

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(save_dir), save_frame_timestamps=True
    )
    controller = RecordingController(
        fake_system, settings, auto_preview=False, config_dir=config_dir
    )
    assert controller.start_recording().ok
    controller.join(timeout=20)

    # Exactly the videos at the top level; everything else in the subfolder.
    info_dir = save_dir / INFO_DIR
    assert {p.name for p in save_dir.iterdir()} == {
        "FAKE-0.mkv",
        "FAKE-1.mkv",
        "octacam_recording",
    }
    assert {p.name for p in info_dir.iterdir()} == {
        "recording_summary.json",
        "timestamps.npz",
        "octacam_config.toml",
        "FAKE-0.fake",
        "FAKE-1.fake",
        "AUX.fake",
    }
    assert recording_info_dir(save_dir) == info_dir
    # The summary's per-camera files are named in the recording folder.
    summary = json.loads(recording_summary_path(save_dir).read_text())
    assert {c["file"] for c in summary["cameras"]} == {"FAKE-0.mkv", "FAKE-1.mkv"}
    assert all((save_dir / c["file"]).is_file() for c in summary["cameras"])
    with np.load(info_dir / "timestamps.npz") as data:
        assert "FAKE-0/timestamp_ns" in data.files
    # The subfolder is a config dir the recording folder relaunches from.
    assert resolve_config_dir(save_dir) == info_dir
    assert load_config_dir(resolve_config_dir(save_dir)).record.fps == 50.0


def test_recording_over_an_older_flat_take_leaves_its_files_alone(
    fake_system, tmp_path
):
    from octacam.config import load_config_dir
    from octacam.recording_format import recording_info_dir, recording_summary_path

    # A folder holding a take recorded before the subfolder existed.
    save_dir = tmp_path / "rec" / "001"
    save_dir.mkdir(parents=True)
    old = {
        "recording_summary.json": '{"old": true}\n',
        "timestamps.npz": "old npz",
        "octacam_config.toml": "[record]\nfps = 1.0\n",
        "FAKE-0.fake": "old params\n",
    }
    for name, text in old.items():
        (save_dir / name).write_text(text)
    assert recording_info_dir(save_dir) == save_dir

    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "octacam_config.toml").write_text("[record]\nfps = 50.0\n")
    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(save_dir), save_frame_timestamps=True
    )
    controller = RecordingController(
        fake_system, settings, auto_preview=False, config_dir=config_dir
    )
    assert controller.start_recording(confirm_overwrite=True).ok
    controller.join(timeout=20)

    # The new take is in the subfolder, which readers now prefer...
    info_dir = save_dir / INFO_DIR
    assert recording_info_dir(save_dir) == info_dir
    summary = json.loads(recording_summary_path(save_dir).read_text())
    assert len(summary["cameras"]) == 2
    assert (info_dir / "timestamps.npz").is_file()
    assert load_config_dir(info_dir).record.fps == 50.0
    assert {p.name for p in info_dir.glob("*.fake")} == {"FAKE-0.fake", "FAKE-1.fake"}
    # ...and the older take's flat files are untouched.
    for name, text in old.items():
        assert (save_dir / name).read_text() == text


def test_recording_relaunched_from_a_recording_into_it_leaves_its_config(
    fake_system, tmp_path
):
    from octacam.config import resolve_config_dir

    # `octacam gui <recording>` runs from the recording's subfolder; recording
    # into that same folder again must not rewrite the config it runs from.
    save_dir = tmp_path / "rec" / "001"
    info_dir = save_dir / INFO_DIR
    info_dir.mkdir(parents=True)
    (info_dir / "octacam_config.toml").write_text("[record]\nfps = 10.0\n")
    (info_dir / "FAKE-0.fake").write_text("rig\n")
    config_dir = resolve_config_dir(save_dir)
    assert config_dir == info_dir

    settings = RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(save_dir))
    controller = RecordingController(
        fake_system, settings, auto_preview=False, config_dir=config_dir
    )
    assert controller.start_recording(confirm_overwrite=True).ok
    controller.join(timeout=20)

    assert (info_dir / "octacam_config.toml").read_text() == "[record]\nfps = 10.0\n"
    assert (info_dir / "FAKE-0.fake").read_text() == "rig\n"
    assert not (info_dir / "FAKE-1.fake").exists()
    # The take's summary is still written.
    assert (info_dir / "recording_summary.json").is_file()


def test_fake_recording_writes_timestamps_when_enabled(fake_system, tmp_path):
    import numpy as np

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(save_dir), save_frame_timestamps=True
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok
    controller.join(timeout=20)

    # One compressed file for the whole recording (no per-camera CSVs).
    assert not any(save_dir.glob("*.csv"))
    with np.load(save_dir / INFO_DIR / "timestamps.npz") as data:
        for serial in FAKE_SERIALS:
            timestamps = data[f"{serial}/timestamp_ns"]
            dropped = data[f"{serial}/dropped"]
            assert timestamps.dtype == np.int64
            assert dropped.dtype == np.bool_
            assert len(timestamps) == len(dropped) >= 20
            # Software-trigger cadence is monotonic non-decreasing.
            assert np.all(np.diff(timestamps) >= 0)

    # The fake backend supplies a (nonzero) timestamp for every frame, so nothing
    # falls back to host time -- the summary records that provenance. The 0 -> host
    # fallback path (pycameleon) is covered by test_timestamp_source_derivation.
    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    for cam in summary["cameras"]:
        assert cam["timestamp_source"] == "hardware"
        assert cam["host_fallback_count"] == 0


def test_fake_recording_bakes_display_transform(fake_system, tmp_path):
    import cv2

    # A 90 deg rotation must swap the recorded video's width/height and be flagged
    # in the summary so transcode never re-applies it.
    for camera in fake_system:
        camera.display_transform = DisplayTransform(rotation_deg=90)

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(save_dir), record_form="display"
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok
    controller.join(timeout=20)

    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    for cam in summary["cameras"]:
        assert cam["transform_applied"] is True
        assert cam["transform"]["rotation_deg"] == 90
        # sensor was 320x240; a 90 deg rotation records 240x320.
        assert (cam["width"], cam["height"]) == (240, 320)

    for video in sorted(save_dir.glob("*.mkv")):
        cap = cv2.VideoCapture(str(video))
        ok, frame = cap.read()
        cap.release()
        assert ok
        assert frame.shape[:2] == (320, 240)  # (height, width) after rotation


def test_fake_recording_notes_folder_in_session_cache(fake_system, tmp_path):
    # With a session id, each finished recording's folder is noted in the cache
    # so `octacam process --last session` can rediscover the batch.
    from octacam import session_cache

    save_dir = tmp_path / "rec" / "001-bhv"
    settings = RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(save_dir))
    controller = RecordingController(
        fake_system, settings, auto_preview=False, session_id="sess-test"
    )
    assert controller.start_recording().ok
    controller.join(timeout=20)
    assert session_cache.session_folders("sess-test") == [save_dir.resolve()]


def test_fake_recording_without_session_id_gets_its_own_session(fake_system, tmp_path):
    # A controller given no session id makes its own: its recordings are still
    # noted, as one session.
    from octacam import session_cache

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(fps=50.0, duration_s=1.0, save_dir=str(save_dir))
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok
    controller.join(timeout=20)
    assert session_cache.session_folders() == [save_dir.resolve()]


def test_fake_external_trigger_waits_indefinitely(fake_system, tmp_path, monkeypatch):
    """External trigger must never auto-start: it waits for the first frame.

    With the software trigger a stalled camera is given up on after
    STARTED_FAIL_AFTER_S and the countdown starts anyway. With an external
    trigger no frame arrives until the external source fires, so the monitor
    must wait indefinitely (here: stay in "waiting" well past a shrunk fail
    threshold) and only start once a frame is actually delivered.
    """
    import time

    import octacam.take as take_module

    # Shrink the thresholds so the *old* auto-start behaviour would trigger
    # almost immediately; if the fix works the controller still won't start.
    monkeypatch.setattr(take_module, "STARTED_WARN_AFTER_S", 0.1)
    monkeypatch.setattr(take_module, "STARTED_FAIL_AFTER_S", 0.3)

    save_dir = tmp_path / "ext" / "001"
    settings = RecordingSettings(
        fps=50.0, duration_s=30.0, save_dir=str(save_dir), trigger_source="external"
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)

    assert controller.start_recording().ok
    # The fake backend only yields a frame when trigger_once() is called, and
    # external mode never starts the software trigger, so no frame arrives.
    # Wait well past STARTED_FAIL_AFTER_S; the recording must not have started.
    time.sleep(1.0)
    assert controller.state == "waiting"
    messages = [e["message"] for e in controller.events]
    assert not any("starting the countdown anyway" in m for m in messages)
    assert any("Waiting for the external trigger" in m for m in messages)

    # Now the external source "fires": frames arrive and recording begins.
    deadline = time.monotonic() + 10
    while controller.state == "waiting" and time.monotonic() < deadline:
        for camera in fake_system:
            camera.trigger_once()
        time.sleep(0.05)
    assert controller.state == "recording"

    controller.stop_recording(abort=True)
    controller.join(timeout=20)
    assert controller.state == "idle"


def test_fake_zero_frame_recording_is_flagged(fake_system, tmp_path):
    """A capture that yields no frames (external trigger that never fired) must
    be flagged loudly, not reported as a silent success.

    Reproduces the failure mode where the first external-trigger recording ran
    its window with no pulses: every camera wrote a header-only file with 0
    frames, yet aborted/writer_failed stayed False so it looked successful.
    """
    import time

    save_dir = tmp_path / "ext" / "001"
    settings = RecordingSettings(
        fps=50.0, duration_s=30.0, save_dir=str(save_dir), trigger_source="external"
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)

    assert controller.start_recording().ok
    # No frame is ever delivered (external mode + no trigger_once), so the
    # monitor stays in "waiting"; stop it normally (not an abort), as an
    # operator who gave up waiting would.
    time.sleep(0.5)
    assert controller.state == "waiting"
    controller.stop_recording(abort=False)
    controller.join(timeout=20)

    # The summary still records the empty capture (not an abort, 0 frames)...
    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    assert summary["aborted"] is False
    assert all(c["frames"] == 0 for c in summary["cameras"])
    # ...but the controller now emits a loud zero-frame error, naming the
    # likely cause, so it is no longer a silent success.
    errors = [e["message"] for e in controller.events if e["level"] == "error"]
    assert any("captured 0 frames" in m for m in errors)
    assert any("external trigger" in m.lower() for m in errors)


def test_teardown_preview_rearm_failure_goes_idle(fake_system, tmp_path, monkeypatch):
    """A camera dropping out mid-recording can make the teardown preview re-arm
    raise; the controller must still fire on_recording_stop and reach a terminal,
    non-active state (idle) rather than wedging in "finishing" forever.
    """
    from octacam.plugins.base import Plugin, PluginManager

    stopped: list[bool] = []

    class Spy(Plugin):
        name = "spy"

        def on_recording_stop(self, aborted):
            stopped.append(aborted)

    settings = RecordingSettings(
        fps=50.0, duration_s=0.5, save_dir=str(tmp_path / "rec" / "001")
    )
    # auto_preview=True so teardown re-arms preview; make that arm raise.
    controller = RecordingController(
        fake_system, settings, PluginManager([Spy()]), auto_preview=True
    )

    def boom(*a, **k):
        raise RuntimeError("camera dropped during re-arm")

    monkeypatch.setattr(fake_system, "start_preview", boom)

    assert controller.start_recording().ok
    controller.join(timeout=20)

    assert controller.state == "idle"  # not stuck in "finishing"
    assert not controller.recording_active
    assert stopped == [False]  # on_recording_stop still fired (plugin disarmed)


def test_start_recording_errors_when_start_record_raises(
    fake_system, tmp_path, monkeypatch
):
    """A non-BackendError escaping camera_system.start_record must not orphan
    partially-started cameras: start_recording tears them down, re-arms preview,
    and returns ERROR instead of letting the exception escape.
    """
    settings = RecordingSettings(
        fps=50.0, duration_s=1.0, save_dir=str(tmp_path / "rec" / "001")
    )
    controller = RecordingController(fake_system, settings, auto_preview=False)

    def boom(*a, **k):
        raise RuntimeError("bus dropped mid-start")

    monkeypatch.setattr(fake_system, "start_record", boom)

    result = controller.start_recording()
    assert result.status == StartResult.ERROR
    assert "bus dropped mid-start" in result.message
    assert controller.state == "idle"
    assert not controller.recording_active
    # No orphaned recording cameras left grabbing.
    for camera in fake_system:
        assert not camera.backend.is_grabbing()


def test_teardown_gate_blocks_a_racing_start(fake_system, tmp_path):
    """While a finished recording's off-lock teardown tail is still running
    (on_recording_stop + preview re-arm), the state has already left the active
    set -- a new start must still be refused (BUSY) so it cannot race the previous
    recording's disarm over the shared trigger plugin.
    """
    import threading as _t

    from octacam.plugins.base import Plugin, PluginManager

    in_stop = _t.Event()
    release = _t.Event()

    class Gate(Plugin):
        name = "gate"

        def on_recording_stop(self, aborted):
            in_stop.set()
            release.wait(10)  # hold the teardown tail open

    settings = RecordingSettings(
        fps=50.0, duration_s=0.3, save_dir=str(tmp_path / "rec" / "001")
    )
    controller = RecordingController(
        fake_system, settings, PluginManager([Gate()]), auto_preview=False
    )
    assert controller.start_recording().ok
    # Teardown reaches on_recording_stop only after the state left the active set.
    assert in_stop.wait(20)
    assert not controller.recording_active  # state already flipped to idle...
    # ...yet a racing start is still refused while the tail runs.
    assert controller.start_recording().status == StartResult.BUSY

    release.set()
    controller.join(timeout=20)
    assert controller.state == "idle"
    # Once the tail finishes the gate clears and a start is accepted again.
    assert controller.start_recording(confirm_overwrite=True).ok
    controller.stop_recording(abort=True)
    controller.join(timeout=20)


def test_teardown_gate_blocks_a_racing_benchmark(fake_system, tmp_path):
    """A benchmark disarms the trigger plugin too, so it must not start while a
    finished recording's teardown tail is still disarming and re-arming it.
    """
    import threading as _t

    from octacam.plugins.base import Plugin, PluginManager

    in_stop = _t.Event()
    release = _t.Event()

    class Gate(Plugin):
        name = "gate"

        def on_recording_stop(self, aborted):
            in_stop.set()
            release.wait(10)  # hold the teardown tail open

    settings = RecordingSettings(
        fps=50.0, duration_s=0.3, save_dir=str(tmp_path / "rec" / "001")
    )
    controller = RecordingController(
        fake_system, settings, PluginManager([Gate()]), auto_preview=False
    )
    try:
        assert controller.start_recording().ok
        assert in_stop.wait(20)
        assert not controller.recording_active
        result = controller.run_diagnostic(duration_s=0.3, find_max=False, sink="null")
        assert result.status == StartResult.BUSY
        assert result.message == "Previous recording is still finishing"
    finally:
        release.set()
        controller.join(timeout=20)
    assert controller.state == "idle"


def test_fake_abort_recording(fake_system, tmp_path):
    save_dir = tmp_path / "abort" / "001"
    settings = RecordingSettings(fps=50.0, duration_s=60.0, save_dir=str(save_dir))
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok

    wait_until(lambda: controller.state == "recording", timeout=10, interval=0.05)
    assert controller.state == "recording"

    controller.stop_recording(abort=True)
    controller.join(timeout=20)
    assert controller.state == "idle"
    assert controller.get_settings().save_dir.endswith("001")  # not incremented


def test_plugin_ended_take_is_complete_and_bounded_by_its_ceiling(
    fake_system, tmp_path
):
    # A plugin that ends the take itself (twophoton: when ThorImage stops) sets
    # a ceiling in place of the duration, and ending it is a finish, not an
    # early stop: completed, with who ended it and the real length.
    from octacam.plugins.base import Plugin, PluginManager

    class Ender(Plugin):
        name = "ender"

        def take_ceiling_s(self, params):
            return 30.0

    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(
        fps=50.0, duration_s=0.2, save_dir=str(save_dir), trigger_source="software"
    )
    controller = RecordingController(
        fake_system, settings, PluginManager([Ender()]), auto_preview=False
    )
    assert controller.start_recording(plugin_params={"ender": {}}).ok
    wait_until(lambda: controller.state == "recording", timeout=10)
    wait_until(lambda: (controller.snapshot()["elapsed_ms"] or 0) > 600, timeout=10)
    snap = controller.snapshot()
    # Past the 0.2 s duration: the ceiling, not the duration, bounds it.
    assert snap["state"] == "recording" and snap["remaining_ms"] is None
    assert (snap["ended_by_plugin"], snap["duration_limit_s"]) == ("ender", 30.0)
    controller.finish_recording("ender")
    controller.join(timeout=20)

    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    assert summary["completed"] is True and summary["aborted"] is False
    assert (summary["ended_by"], summary["duration_limit_s"]) == ("ender", 30.0)
    frames = max(c["frames"] for c in summary["cameras"])
    # Padded to the triggers fired, never to the 30 s ceiling's 1500 (Tommy's
    # review: 1490 fills): no fills, every camera on the same pulse, sync ok.
    assert 25 < frames < 300
    assert all(c["dropped"] == 0 for c in summary["cameras"])
    assert len({c["frames"] for c in summary["cameras"]}) == 1
    assert summary["pulse_train"]["count"] == frames
    assert summary["sync"]["ok"], summary["sync"]
    # From the frame timestamps: 50 fps, one interval per frame.
    assert summary["duration_s"] == pytest.approx(frames / 50.0, rel=0.05)
    assert summary["first_frame_time_ns"] >= summary["start_time_ns"] > 0


def test_take_without_an_ending_plugin_keeps_its_duration(fake_system, tmp_path):
    save_dir = tmp_path / "rec" / "001"
    settings = RecordingSettings(fps=50.0, duration_s=0.4, save_dir=str(save_dir))
    controller = RecordingController(fake_system, settings, auto_preview=False)
    assert controller.start_recording().ok
    controller.join(timeout=20)
    summary = json.loads((save_dir / INFO_DIR / "recording_summary.json").read_text())
    assert summary["duration_s"] == 0.4
    assert summary["ended_by"] is None and summary["duration_limit_s"] is None
    assert summary["first_frame_time_ns"] >= summary["start_time_ns"]
