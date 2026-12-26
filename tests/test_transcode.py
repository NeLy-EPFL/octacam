"""`octacam process`: the transcoder + CLI folder/file/summary resolution."""

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pytest
from helpers import wait_until
from typer.testing import CliRunner

from octacam.cli import app
from octacam.ffmpeg import video_frames
from octacam.files import PARTIAL_INFIX, is_partial, partial_path
from octacam.recording_format import RECORDING_INFO_DIRNAME
from octacam.transcode import (
    TranscodeProgress,
    _parse_progress,
    _reporting_args,
    atomic_output,
    transcode_file,
)
from octacam.transform import DisplayTransform

runner = CliRunner()
cv2 = pytest.importorskip("cv2")


def _temp(output):
    """A transcode temp of *output*, as atomic_output names it."""
    return partial_path(output, extension_last=True)


def _frame(width, height):
    return np.arange(height * width, dtype=np.uint8).reshape(height, width) * 2


def _write_raw(path, frame):
    """Write only the raw Mono8 bytes (no sidecar -- geometry lives elsewhere)."""
    path.write_bytes(frame.tobytes())


def _make_mkv(path, frame, fps=10.0):
    """Encode a one-frame .mkv next to `path` (an encoded-input fixture)."""
    raw = path.with_suffix(".raw")
    height, width = frame.shape
    _write_raw(raw, frame)
    transcode_file(
        raw,
        output=path,
        ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
        width=width,
        height=height,
        fps=fps,
    )
    raw.unlink()
    return path


def _dims(path):
    cap = cv2.VideoCapture(str(path))
    ok, frame = cap.read()
    cap.release()
    assert ok, path
    return frame.shape[1], frame.shape[0]  # (width, height)


def _camera_entry(file, frame, *, fps=10.0, transform=None, transform_applied=False):
    """A schema-v2 camera dict carrying the geometry a .raw transcode needs."""
    height, width = frame.shape
    entry = {
        "file": file,
        "width": width,
        "height": height,
        "pixel_format": "Mono8",
        "fps": fps,
        "frames": 1,
        "transform": (transform or DisplayTransform()).to_dict(),
        "transform_applied": transform_applied,
    }
    return entry


def _summary(folder, cameras, fps_target=10.0, *, nested=False):
    """Write *folder*'s summary: flat beside the videos (a recording made before
    the `octacam_recording` subfolder), or in that subfolder (*nested*).
    """
    info = folder / RECORDING_INFO_DIRNAME if nested else folder
    info.mkdir(parents=True, exist_ok=True)
    (info / "recording_summary.json").write_text(
        json.dumps({"schema_version": 2, "fps_target": fps_target, "cameras": cameras})
    )


# -------------------------------------------------------------- transcoder


def test_transcode_file_raw_to_mp4(tmp_path):
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))
    out = transcode_file(raw, tmp_path / "cam.mp4", width=16, height=12, fps=10.0)
    assert out.suffix == ".mp4" and out.exists()
    assert _dims(out) == (16, 12)


def test_transcode_file_reencodes_an_encoded_video(tmp_path):
    src = _make_mkv(tmp_path / "cam.mkv", _frame(16, 12))
    out = transcode_file(src, tmp_path / "cam.mp4")  # mkv -> re-encoded mp4
    assert _dims(out) == (16, 12)


def test_transcode_file_encoded_always_reencodes_never_copies(tmp_path, monkeypatch):
    # An already-encoded source must be re-encoded with the chosen slow preset,
    # not stream-copied: capture uses a fast preset, so this offline pass is
    # where the compression is earned. Regression guard for the dropped
    # `-c copy` shortcut that made `transcode` a near-instant remux.
    captured = {}

    def fake_run(args, src, **kwargs):
        captured["args"] = args
        open(args[-1], "wb").close()  # a real run leaves the output file in place

    monkeypatch.setattr("octacam.transcode.run_ffmpeg", fake_run)
    transcode_file(
        tmp_path / "cam.mkv",
        tmp_path / "cam.mp4",
        ffmpeg_params="-c:v libx264 -preset veryslow -crf 20 -pix_fmt gray",
    )
    args = captured["args"]
    assert "copy" not in args  # no stream-copy shortcut
    assert "libx264" in args
    assert args[args.index("-preset") + 1] == "veryslow"
    assert args[args.index("-crf") + 1] == "20"
    assert args[args.index("-pix_fmt") + 1] == "gray"


def test_transcode_file_gives_the_4_2_0_rule_its_frame_size(tmp_path, monkeypatch):
    # An encoded input's gray output turns yuv420p only with a known (even)
    # size: without one an odd side cannot be ruled out.
    captured = {}
    monkeypatch.setattr(
        "octacam.transcode.run_ffmpeg", lambda args, *a, **k: captured.update(args=args)
    )
    src, out = tmp_path / "in.mkv", tmp_path / "out.mp4"
    transcode_file(src, out, "-c:v libx264 -pix_fmt gray")
    assert captured["args"][captured["args"].index("-pix_fmt") + 1] == "gray"
    transcode_file(src, out, "-c:v libx264 -pix_fmt gray", width=64, height=48)
    assert captured["args"][captured["args"].index("-pix_fmt") + 1] == "yuv420p"


def test_transcode_file_sizes_an_encoded_inputs_bar_from_frames(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "octacam.transcode.run_ffmpeg", lambda args, src, **k: captured.update(k)
    )
    transcode_file(tmp_path / "cam.mkv", tmp_path / "cam.mp4", frames=7)
    assert captured["total_frames"] == 7
    transcode_file(tmp_path / "cam.mkv", tmp_path / "cam.mp4")
    assert captured["total_frames"] is None  # no count: an indeterminate bar


FAST = "-c:v libx264 -preset ultrafast -crf 18 -pix_fmt yuv420p"


def _capture(path, frames, *, fps=125, size=(320, 240)):
    """A capture of *frames* noisy frames, piped into ffmpeg as the recorder does."""
    from octacam.ffmpeg import find_ffmpeg, output_args, rawvideo_input_args

    width, height = size
    noise = np.random.default_rng(0).integers(0, 40, (height, width), np.uint8)
    pipe = b"".join(np.roll(noise, k).tobytes() for k in range(frames))
    source = rawvideo_input_args(width, height, fps)
    cmd = [find_ffmpeg(), "-loglevel", "error", *source, *output_args(FAST, size)]
    subprocess.run([*cmd, "-y", str(path)], input=pipe, check=True)
    return path


@pytest.mark.parametrize("raw_output", [False, True], ids=["bar", "ffmpeg"])
@pytest.mark.parametrize("damage", ["cut", "zeroed"])
def test_a_damaged_capture_fails_and_leaves_no_output(tmp_path, damage, raw_output):
    # ffmpeg exits 0 for both: it stops at the end of a cut file, and may repeat
    # frames over a damaged stretch, so the count can be right (None here) and
    # only its messages tell.
    src = _capture(tmp_path / "cam.mkv", 250)
    data = bytearray(src.read_bytes())
    half = len(data) // 2
    if damage == "cut":
        del data[half:]
    else:
        data[half : half + 65536] = bytes(65536)
    src.write_bytes(data)
    frames = 250 if damage == "cut" else None
    out = tmp_path / "cam.mp4"
    with pytest.raises(RuntimeError, match="could not read all of"):
        transcode_file(src, out, FAST, frames=frames, raw_output=raw_output)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cam.mkv"]


def test_a_short_transcode_fails_unless_the_capture_was_cut_short(tmp_path, caplog):
    # The summary counted more frames than the video holds: something was lost,
    # unless the capture's own writer died, which the recording already reported.
    src = _capture(tmp_path / "cam.mkv", 20)
    out = tmp_path / "cam.mp4"
    with pytest.raises(RuntimeError, match="encoded 20 of 30 frames"):
        transcode_file(src, out, FAST, frames=30)
    assert not out.exists()
    transcode_file(src, out, FAST, frames=30, cut_short=True)
    assert out.exists()
    assert any("encoded 20 of 30 frames" in m for m in caplog.messages)


@pytest.mark.parametrize(("schema", "frames"), [(3, 28), (4, 30)])
def test_an_old_summary_counts_the_frames_its_writer_dropped(tmp_path, schema, frames):
    # Until schema 4 a dropped frame had no video frame; since then, it is filled.
    from octacam.process import transcode_jobs

    (tmp_path / "cam.mkv").write_bytes(b"x")
    camera = {"file": "cam.mkv", "frames": 30, "dropped": 2}
    (tmp_path / "recording_summary.json").write_text(
        json.dumps({"schema_version": schema, "cameras": [camera]})
    )
    (job,) = transcode_jobs([tmp_path], recursive=False)
    assert job.frames == frames


@pytest.mark.parametrize("params", ["-r 25", "-vf fps=25", "-t 0.1"])
def test_encoder_args_that_change_the_frame_count_are_not_a_loss(tmp_path, params):
    src = _capture(tmp_path / "cam.mkv", 20)
    out = transcode_file(src, tmp_path / "cam.mp4", f"{FAST} {params}", frames=20)
    assert out.exists()


def test_every_frame_of_a_very_fast_capture_is_kept(tmp_path):
    # The capture's millisecond timestamps repeat above 1000 fps.
    src = _capture(tmp_path / "cam.mkv", 90, fps=1500, size=(64, 48))
    out = transcode_file(src, tmp_path / "cam.mp4", FAST, frames=90, fps=1500)
    assert cv2.VideoCapture(str(out)).get(cv2.CAP_PROP_FRAME_COUNT) == 90


def test_a_video_file_is_read_at_the_rate_it_was_written_at(tmp_path):
    # Set to 1500 fps, the camera reached 900: the capture's timestamps still repeat,
    # and a raw stream has none.
    from octacam.process import transcode_jobs

    cameras = [
        {"file": f"cam.{ext}", "frames": 90, "fps": 900.0} for ext in ("mkv", "raw")
    ]
    _summary(tmp_path, cameras, fps_target=1500)
    _capture(tmp_path / "cam.mkv", 90, fps=1500, size=(64, 48))
    (tmp_path / "cam.raw").write_bytes(b"x")
    video, raw = transcode_jobs([tmp_path], recursive=False)
    assert (video.fps, raw.fps) == (1500, 900)
    out = tmp_path / "cam.mp4"
    transcode_file(video.input_path, out, FAST, frames=video.frames, fps=video.fps)
    assert video_frames(out) == 90


@pytest.mark.parametrize("codec", ["-c:v copy", "-vcodec copy -movflags +faststart"])
def test_a_copied_stream_is_counted_too(tmp_path, codec):
    # ffmpeg reports no frame for a copy.
    src = _capture(tmp_path / "cam.mkv", 20)
    out = tmp_path / "cam.mp4"
    with pytest.raises(RuntimeError, match="has 20 of 30 frames"):
        transcode_file(src, out, codec, frames=30)
    assert not out.exists()
    transcode_file(src, out, codec, frames=20)
    assert video_frames(out) == 20


def test_a_copied_stream_that_cannot_be_counted_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr("octacam.transcode.video_frames", lambda video: None)
    src = _capture(tmp_path / "cam.mkv", 20)
    with pytest.raises(RuntimeError, match="needs ffprobe"):
        transcode_file(src, tmp_path / "cam.mp4", "-c:v copy", frames=20)


def test_an_output_is_on_the_disk_before_it_appears(tmp_path, monkeypatch):
    # Its capture may be deleted a moment later, and the power fail then.
    done = []
    fsync, replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: done.append("fsync") or fsync(fd))
    monkeypatch.setattr(
        os, "replace", lambda a, b: done.append("replace") or replace(a, b)
    )
    transcode_file(_capture(tmp_path / "cam.mkv", 5), tmp_path / "cam.mp4", FAST)
    assert done == ["fsync", "replace"]


def test_a_capture_written_during_its_transcode_fails(tmp_path, monkeypatch):
    # Still being recorded (by another account, or an older octacam): the output
    # would hold only the start, and its source must never pass for transcoded.
    src = tmp_path / "cam.mkv"
    src.write_bytes(b"start")

    def growing(args, src, **kwargs):
        open(args[-1], "wb").close()
        src.write_bytes(b"start and more")

    monkeypatch.setattr("octacam.transcode.run_ffmpeg", growing)
    with pytest.raises(RuntimeError, match="still being recorded"):
        transcode_file(src, tmp_path / "cam.mp4")
    assert not (tmp_path / "cam.mp4").exists()


def test_an_nvenc_transcode_runs_an_ffmpeg_that_has_it(tmp_path, monkeypatch):
    # The preferred (bundled) ffmpeg has no NVENC; capture already searches for one.
    asked = {}
    monkeypatch.setattr(
        "octacam.transcode.find_ffmpeg",
        lambda require_encoder=None: asked.update(encoder=require_encoder) or "ffmpeg",
    )
    monkeypatch.setattr("octacam.transcode.run_ffmpeg", lambda *a, **k: 0)
    transcode_file(tmp_path / "a.mkv", tmp_path / "a.mp4", "-c:v h264_nvenc -cq 19")
    assert asked == {"encoder": "h264_nvenc"}


def test_an_encode_yields_the_cpu(tmp_path, monkeypatch):
    # One file can encode for over an hour, and a recording may start meanwhile.
    from octacam import transcode

    src = _capture(tmp_path / "cam.mkv", 20)
    levels = []

    def look(_progress):
        (proc,) = transcode._running
        levels.append(os.getpriority(os.PRIO_PROCESS, proc.pid))

    transcode_file(src, tmp_path / "cam.mp4", FAST, on_progress=look)
    assert levels and set(levels) <= {19}


def _state(pid):
    """The process's state letter (T: stopped), or None once it is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rpartition(")")[2].split()[0]


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_a_running_encode_stops_while_the_cameras_are_used(tmp_path, monkeypatch):
    from octacam import process_jobs, transcode

    capturing = threading.Event()
    monkeypatch.setattr(
        process_jobs.session_cache, "capture_active", lambda: capturing.is_set()
    )
    paused = []

    class Reporter(process_jobs.NullReporter):
        def set_paused(self, flag, reason):
            paused.append((flag, reason))

    src = _capture(tmp_path / "cam.mkv", 20)
    endless = ["-re", "-stream_loop", "-1", "-i", str(src), "-f", "null", "-"]
    encode = threading.Thread(
        target=lambda: pytest.raises(
            RuntimeError, transcode.run_ffmpeg, [transcode.find_ffmpeg(), *endless], src
        )
    )
    with process_jobs.encodes_held(Reporter()):
        encode.start()
        wait_until(lambda: transcode._running)
        (proc,) = transcode._running
        assert transcode.hold_encodes(False) == 1
        capturing.set()
        wait_until(lambda: _state(proc.pid) == "T")
        capturing.clear()
        wait_until(lambda: _state(proc.pid) != "T")
        monkeypatch.setattr(proc, "args", ["ffmpeg", "-c:v", "h264_nvenc"])
        assert transcode.hold_encodes(True) == 0 and _state(proc.pid) != "T"
        monkeypatch.setattr(proc, "args", ["ffmpeg"])
        capturing.set()
        wait_until(lambda: _state(proc.pid) == "T")
        transcode.kill_encodes()  # a stopped one too
        encode.join(10)
        assert not encode.is_alive()
    assert paused[0] == (True, "capture-active") and (False, None) in paused


@pytest.mark.skipif(shutil.which("setpriv") is None, reason="needs setpriv")
def test_an_encode_ends_with_a_killed_octacam(tmp_path):
    src = _capture(tmp_path / "cam.mkv", 20)
    code = (
        "import sys, threading\n"
        "from pathlib import Path\n"
        "from octacam import transcode\n"
        "args = [transcode.find_ffmpeg(), '-re', '-stream_loop', '-1', '-i',"
        " sys.argv[1], '-f', 'null', '-']\n"
        "told = []\n"
        "def tell(_progress):\n"
        "    if not told:\n"
        "        told.append(1)\n"
        "        print(next(iter(transcode._running)).pid, flush=True)\n"
        "transcode.run_ffmpeg(args, Path(sys.argv[1]), on_progress=tell)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(src)], stdout=subprocess.PIPE, text=True
    ) as octacam:
        assert octacam.stdout is not None
        pid = int(octacam.stdout.readline())
        assert _state(pid) not in (None, "Z")
        octacam.kill()
    wait_until(lambda: _state(pid) in (None, "Z"))


def _no_ffmpeg(*args, **kwargs):
    raise RuntimeError("no ffmpeg")


@pytest.mark.parametrize("suffix", [".mkv", ".raw"])
@pytest.mark.parametrize(
    "params, missing_ffmpeg, error",
    [("-c:v 'bad", False, ValueError), ("-c:v libx264", True, RuntimeError)],
    ids=["bad-quoting", "no-ffmpeg"],
)
def test_transcode_file_with_no_argv_leaves_the_folder_alone(
    tmp_path, monkeypatch, suffix, params, missing_ffmpeg, error
):
    # The argv fails before a temp exists, so no orphan sweep runs either.
    if missing_ffmpeg:
        monkeypatch.setattr("octacam.transcode.find_ffmpeg", _no_ffmpeg)
    src = tmp_path / f"cam{suffix}"
    _write_raw(src, _frame(16, 12))
    orphan = tmp_path / f".cam{PARTIAL_INFIX}.1.deadbeef.mp4"
    orphan.write_bytes(b"")
    before = sorted(tmp_path.iterdir())
    with pytest.raises(error):
        transcode_file(src, tmp_path / "cam.mp4", params, width=16, height=12, fps=10.0)
    assert sorted(tmp_path.iterdir()) == before


def test_transcode_file_raw_without_geometry_raises(tmp_path):
    # A .raw carries no geometry of its own; without width/height/fps (from the
    # recording summary) it cannot be laid out, so the encode refuses rather than
    # guessing.
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))
    with pytest.raises(FileNotFoundError):
        transcode_file(raw, tmp_path / "cam.mp4")
    # A partial geometry is still insufficient.
    with pytest.raises(FileNotFoundError):
        transcode_file(raw, tmp_path / "cam.mp4", width=16, height=12)


def test_transcode_file_raw_refuses_an_unknown_pixel_format(tmp_path):
    # Read as Mono8, a wider format would decode as garbage frames.
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))
    with pytest.raises(ValueError, match="Mono12"):
        transcode_file(
            raw,
            tmp_path / "cam.mp4",
            width=16,
            height=12,
            fps=10.0,
            pixel_format="Mono12",
        )
    assert not (tmp_path / "cam.mp4").exists()


# ------------------------------------------------------- progress reporting


def test_reporting_args_octacam_adds_progress_stream():
    args = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-i", "x.raw", "out.mkv"]
    out = _reporting_args(args, raw_output=False)
    assert out[0] == "ffmpeg"
    assert out[out.index("-progress") + 1] == "pipe:1"
    assert "-nostats" in out
    assert out.count("-loglevel") == 1
    # Each message names its level: an error fails the encode, a warning does not.
    assert out[out.index("-loglevel") + 1] == "level+warning"
    # The core encode args survive untouched.
    assert out[out.index("-i") + 1] == "x.raw" and out[-1] == "out.mkv"


def test_reporting_args_ffmpeg_mode_streams_native_stats():
    args = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-i", "x.raw", "out.mkv"]
    out = _reporting_args(args, raw_output=True)
    assert "-stats" in out
    assert out[out.index("-loglevel") + 1] == "level+info"
    assert "-progress" in out  # the frame count is checked in this mode too


def test_reporting_args_replaces_prebaked_flags_without_duplication():
    # Pre-existing reporting flags must be stripped, not duplicated.
    args = [
        "ffmpeg",
        "-nostats",
        "-progress",
        "pipe:1",
        "-loglevel",
        "warning",
        "-i",
        "x",
        "out",
    ]
    out = _reporting_args(args, raw_output=True)
    assert out.count("-progress") == out.count("-loglevel") == 1
    assert out.count("-nostats") == 0 and out.count("-stats") == 1


def test_parse_progress_emits_one_sample_per_block():
    lines = [
        "frame=10\n",
        "fps=N/A\n",
        "speed=N/A\n",
        "out_time_us=N/A\n",
        "progress=continue\n",
        "frame=50\n",
        "fps=25.0\n",
        "speed=2.0x\n",
        "out_time_us=2000000\n",
        "progress=end\n",
    ]
    samples: list[TranscodeProgress] = []
    _parse_progress(iter(lines), samples.append, total_frames=50)
    assert len(samples) == 2
    first, last = samples
    # N/A fields keep their default (0.0) rather than crashing.
    assert (first.frame, first.fps, first.speed, first.done) == (10, 0.0, 0.0, False)
    assert (last.frame, last.fps, last.speed) == (50, 25.0, 2.0)
    assert last.out_time_s == 2.0 and last.done and last.total_frames == 50


def test_transcode_file_raw_reports_progress_with_exact_total(tmp_path):
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))  # exactly one 16x12 Mono8 frame
    samples: list[TranscodeProgress] = []
    transcode_file(
        raw,
        output=tmp_path / "cam.mkv",
        ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
        width=16,
        height=12,
        fps=10.0,
        on_progress=samples.append,
    )
    assert samples, "expected at least the terminal progress sample"
    last = samples[-1]
    assert last.done and last.total_frames == 1 and last.frame == 1


def test_transcode_file_raw_output_mode_still_produces_file(tmp_path):
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))
    out = transcode_file(
        raw, tmp_path / "cam.mp4", width=16, height=12, fps=10.0, raw_output=True
    )
    assert out.exists() and _dims(out) == (16, 12)


def test_transcode_file_raw_propagates_and_recovers_from_callback_error(tmp_path):
    # A raising progress callback must propagate (and the ffmpeg child is killed
    # and reaped on the way out -- the regression guard for the lost cleanup).
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))

    class Boom(Exception):
        pass

    def boom(_p):
        raise Boom

    with pytest.raises(Boom):
        transcode_file(
            raw,
            output=tmp_path / "cam.mkv",
            ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
            width=16,
            height=12,
            fps=10.0,
            on_progress=boom,
        )


class _Stop(BaseException):
    """Stand-in for KeyboardInterrupt: a BaseException raised mid-encode."""


def _raise_stop(_p):
    raise _Stop


def test_interrupt_leaves_no_partial_output(tmp_path):
    # A Ctrl-C (modelled by a BaseException-raising callback) mid-encode must
    # leave the output path empty and no temp file behind: the encode writes a
    # discardable sibling, never a truncated file masquerading as finished.
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(64, 48))
    out = tmp_path / "cam.mkv"
    with pytest.raises(_Stop):
        transcode_file(
            raw,
            output=out,
            ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
            width=64,
            height=48,
            fps=10.0,
            on_progress=_raise_stop,
        )
    assert not out.exists()  # no partial final file
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "cam.raw"]
    assert leftovers == [], f"orphaned temp files: {leftovers}"


def test_interrupt_does_not_clobber_existing_output(tmp_path):
    # An interrupted re-transcode must not destroy a previously good output: the
    # new file is renamed into place only once whole, so the old one survives.
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(64, 48))
    out = tmp_path / "cam.mkv"
    out.write_bytes(b"PREEXISTING-GOOD-OUTPUT")
    with pytest.raises(_Stop):
        transcode_file(
            raw,
            output=out,
            ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
            width=64,
            height=48,
            fps=10.0,
            on_progress=_raise_stop,
        )
    assert out.read_bytes() == b"PREEXISTING-GOOD-OUTPUT"  # untouched


def test_interrupt_leaves_no_partial_output_encoded(tmp_path):
    # The re-encode of an already-encoded source shares atomic_output, so an
    # interrupt mid-re-encode must also leave no output and no temp behind.
    src = _make_mkv(tmp_path / "cam.mkv", _frame(64, 48))
    out = tmp_path / "out.mp4"
    with pytest.raises(_Stop):
        transcode_file(
            src,
            out,
            ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
            on_progress=_raise_stop,
        )
    assert not out.exists()
    assert src.exists()  # the source is never touched on the way out
    assert not any(is_partial(p) for p in tmp_path.iterdir())


def test_successful_transcode_leaves_no_temp_file(tmp_path):
    # The happy path must not strand the temp sibling either.
    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))
    transcode_file(
        raw,
        output=tmp_path / "cam.mkv",
        ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
        width=16,
        height=12,
        fps=10.0,
    )
    assert (tmp_path / "cam.mkv").exists()
    assert not any(is_partial(p) for p in tmp_path.iterdir())


def test_progress_bar_indeterminate_after_determinate(tmp_path):
    # A file with a known total followed by one without must NOT inherit the
    # prior total (rich's reset/update keep total on None) -- regression guard.
    from octacam.cli.process import FileProgressBar

    bar = FileProgressBar(2)
    determinate = bar.file(1, tmp_path / "a.raw")
    determinate(TranscodeProgress(50, 10.0, 5.0, 1.0, total_frames=100, done=False))
    assert bar._progress.tasks[-1].total == 100

    indeterminate = bar.file(2, tmp_path / "b.mkv")
    indeterminate(TranscodeProgress(30, 10.0, 3.0, 1.0, total_frames=None, done=False))
    assert bar._progress.tasks[-1].total is None  # not the stale 100
    # Both files are encoding: each keeps its bar until it is done.
    bar.done(1)
    assert [t.description for t in bar._progress.tasks] == ["[2/2] b.mkv"]


def test_progress_bar_snaps_to_full_when_total_overshoots(tmp_path):
    # The frame total is only a hint; a recording with dropped frames encodes
    # fewer than the hint, so the final block must still read 100%.
    from octacam.cli.process import FileProgressBar

    bar = FileProgressBar(1)
    on_progress = bar.file(1, tmp_path / "a.raw")
    on_progress(TranscodeProgress(90, 10.0, 9.0, 1.0, total_frames=100, done=True))
    task = bar._progress.tasks[-1]
    assert task.completed >= task.total  # bar reaches 100% despite the overshoot
    assert task.finished  # finished => a solid full bar, not a partial one


def test_progress_bar_snaps_to_full_when_total_undershoots(tmp_path):
    # The hint can also undershoot (more frames encoded than expected); the bar
    # must still land on a full 100% rather than appearing to overflow.
    from octacam.cli.process import FileProgressBar

    bar = FileProgressBar(1)
    on_progress = bar.file(1, tmp_path / "a.raw")
    on_progress(TranscodeProgress(110, 10.0, 11.0, 1.0, total_frames=100, done=True))
    task = bar._progress.tasks[-1]
    assert task.total == 110 and task.completed == 110 and task.finished


def test_progress_bar_indeterminate_snaps_to_full_when_done(tmp_path):
    # A file with no known total draws an indeterminate bar; on completion it
    # must still close on a clean 100% (final frame count becomes the total)
    # instead of vanishing mid-pulse -- the "moved on before 100%" symptom.
    from octacam.cli.process import FileProgressBar

    bar = FileProgressBar(1)
    on_progress = bar.file(1, tmp_path / "a.mkv")
    on_progress(TranscodeProgress(40, 10.0, 4.0, 1.0, total_frames=None, done=False))
    assert bar._progress.tasks[-1].total is None  # indeterminate while running
    on_progress(TranscodeProgress(42, 10.0, 4.2, 1.0, total_frames=None, done=True))
    task = bar._progress.tasks[-1]
    assert task.total == 42 and task.completed == 42 and task.finished


# --------------------------------------------------------------------- CLI


def _run(*args):
    return runner.invoke(app, ["process", *args])


# ----------------------------------------------- cache-driven selectors


def _recording_folder(tmp_path, name, session="s1"):
    """Create a one-camera recording folder and note it in the cache."""
    from octacam import session_cache

    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    frame = _frame(16, 12)
    _write_raw(folder / "cam0.raw", frame)
    _summary(
        folder,
        [_camera_entry("cam0.raw", frame, transform_applied=True)],
    )
    session_cache.record_recording(folder, session)
    return folder


def test_transcode_last_uses_cache(tmp_path, cache_dir):
    f1 = _recording_folder(tmp_path, "rec1")
    f2 = _recording_folder(tmp_path, "rec2")
    result = _run("--last", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (f2 / "cam0.mp4").exists()  # only the most recent folder
    assert not (f1 / "cam0.mp4").exists()


def test_transcode_last_recording_is_alias_for_bare_last(tmp_path, cache_dir):
    # `--last recording` is the explicit spelling of a bare `--last`.
    f1 = _recording_folder(tmp_path, "rec1")
    f2 = _recording_folder(tmp_path, "rec2")
    result = _run("--last", "recording", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (f2 / "cam0.mp4").exists()  # only the most recent folder
    assert not (f1 / "cam0.mp4").exists()


def test_transcode_last_session_uses_cache(tmp_path, cache_dir):
    f_old = _recording_folder(tmp_path, "old", session="s1")
    f1 = _recording_folder(tmp_path, "rec1", session="s2")
    f2 = _recording_folder(tmp_path, "rec2", session="s2")
    result = _run("--last", "session", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (f1 / "cam0.mp4").exists()
    assert (f2 / "cam0.mp4").exists()
    assert not (f_old / "cam0.mp4").exists()  # an earlier session is excluded


def test_transcode_last_rejects_bad_value(tmp_path, cache_dir):
    _recording_folder(tmp_path, "rec1")
    result = _run("--last", "bogus", "--no-grid", "--no-transfer")
    assert result.exit_code != 0
    assert "recording" in result.output and "session" in result.output


def test_transcode_session_ignores_deleted_folder(tmp_path, cache_dir):
    import shutil

    f1 = _recording_folder(tmp_path, "rec1", session="s1")
    f2 = _recording_folder(tmp_path, "rec2", session="s1")
    shutil.rmtree(f1)  # removed between recording and transcoding -> ignored
    result = _run("--last", "session", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (f2 / "cam0.mp4").exists()


def test_transcode_session_id_targets_exact_session(tmp_path, cache_dir):
    # --session-id names one exact session, unaffected by a later recording that
    # would steal the "latest session" out from under bare --last session.
    f1 = _recording_folder(tmp_path, "rec1", session="guiA")
    f2 = _recording_folder(tmp_path, "rec2", session="guiA")
    later = _recording_folder(tmp_path, "rec3", session="recB")  # a later session
    result = _run("--session-id", "guiA", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (f1 / "cam0.mp4").exists()
    assert (f2 / "cam0.mp4").exists()
    assert not (later / "cam0.mp4").exists()
    # `--last session` would instead pick the later session (regression guard).
    for folder in (f1, f2, later):
        (folder / "cam0.mp4").unlink(missing_ok=True)
    assert _run("--last", "session", "--no-grid", "--no-transfer").exit_code == 0
    assert (later / "cam0.mp4").exists()
    assert not (f1 / "cam0.mp4").exists()


def test_transcode_all_uses_cache_across_sessions(tmp_path, cache_dir):
    f_old = _recording_folder(tmp_path, "old", session="s1")
    f1 = _recording_folder(tmp_path, "rec1", session="s2")
    f2 = _recording_folder(tmp_path, "rec2", session="s3")
    result = _run("--all", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    # Every folder in the cache, regardless of session or day.
    assert (f_old / "cam0.mp4").exists()
    assert (f1 / "cam0.mp4").exists()
    assert (f2 / "cam0.mp4").exists()


def test_transcode_all_empty_cache_errors(tmp_path, cache_dir):
    result = _run("--all")
    assert result.exit_code != 0
    assert "No recordings found" in result.output


def test_transcode_selectors_are_mutually_exclusive(tmp_path, cache_dir):
    _recording_folder(tmp_path, "rec1")
    result = _run("--last", "--all")
    assert result.exit_code != 0
    assert "at most one" in result.output
    # --session-id is part of the mutual-exclusion set too.
    result = _run("--all", "--session-id", "s1")
    assert result.exit_code != 0
    assert "at most one" in result.output


def test_transcode_selector_rejects_explicit_paths(tmp_path, cache_dir):
    f1 = _recording_folder(tmp_path, "rec1")
    result = _run(str(f1), "--last")
    assert result.exit_code != 0
    assert "cannot be combined" in result.output


def test_transcode_selector_empty_cache_errors(tmp_path, cache_dir):
    result = _run("--last")
    assert result.exit_code != 0
    assert "No recordings found" in result.output


def test_folder_with_summary_as_saved_keeps_orientation(tmp_path):
    # A recording is always reproduced AS-SAVED: the display transform, if any,
    # was baked in at record time, so the transcode applies no vf and the saved
    # geometry survives unchanged.
    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(
        tmp_path,
        [
            _camera_entry(
                "cam0.raw",
                frame,
                transform=DisplayTransform(90),
                transform_applied=False,
            )
        ],
    )
    result = _run(str(tmp_path), "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert _dims(tmp_path / "cam0.mp4") == (16, 12)  # as-saved: no transform


def test_folder_display_form_recording_keeps_baked_orientation(tmp_path):
    # Display-form recording: the raw is already rotated (12x16) and flagged
    # transform_applied. Reproducing as-saved must not re-rotate it -- the pixels
    # already carry the display orientation.
    frame = _frame(12, 16)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(
        tmp_path,
        [
            _camera_entry(
                "cam0.raw",
                frame,
                transform=DisplayTransform(90),
                transform_applied=True,
            )
        ],
    )
    result = _run(str(tmp_path), "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert _dims(tmp_path / "cam0.mp4") == (12, 16)  # unchanged, not re-rotated


def test_folder_without_summary_resolves_plain_jobs_and_warns(tmp_path, caplog):
    from octacam.process import transcode_jobs

    _write_raw(tmp_path / "a.raw", _frame(16, 12))
    _make_mkv(tmp_path / "b.mkv", _frame(16, 12))
    # The CLI callback stops the octacam logger's propagation, so exercise the
    # resolver directly to capture its warning and inspect the jobs.
    jobs = transcode_jobs([tmp_path], recursive=False)
    assert sorted(j.input_path.name for j in jobs) == ["a.raw", "b.mkv"]
    # Without a summary the job carries no geometry (defaults apply).
    assert all(j.width is None and j.height is None for j in jobs)
    assert any("recording_summary.json" in m for m in caplog.messages)


def test_folder_without_summary_transcodes_encoded_to_mp4(tmp_path):
    # A loose .mkv (encoded, carries its own geometry) transcodes fine with no
    # summary; a loose .raw cannot (no geometry) so it is skipped as a failure.
    _make_mkv(tmp_path / "b.mkv", _frame(16, 12))
    result = _run(str(tmp_path), "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (tmp_path / "b.mp4").exists()


def test_summary_skips_zero_frame_cameras_with_warning(tmp_path, caplog):
    from octacam.process import transcode_jobs

    # A real capture and a 0-frame (header-only) capture in the same folder.
    _make_mkv(tmp_path / "good.mkv", _frame(16, 12))
    (tmp_path / "empty.mkv").write_bytes(b"\x00" * 64)  # header-only stub
    _summary(
        tmp_path,
        [
            {"file": "good.mkv", "frames": 120},
            {"file": "empty.mkv", "frames": 0},
        ],
    )
    jobs = transcode_jobs([tmp_path], recursive=False)
    # The frameless file is skipped; the real one is still queued.
    assert [j.input_path.name for j in jobs] == ["good.mkv"]
    assert any("0 frames" in m for m in caplog.messages)


def test_frameless_folder_transcodes_cleanly_without_error(tmp_path):
    # A folder whose only camera captured 0 frames must not be handed to ffmpeg
    # (which would emit a cryptic matroska error and a non-zero exit); it is
    # skipped, leaving the run successful with nothing transcoded.
    (tmp_path / "cam0.mkv").write_bytes(b"\x00" * 64)
    _summary(tmp_path, [{"file": "cam0.mkv", "frames": 0}])
    result = _run(str(tmp_path), "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "cam0.mp4").exists()


def test_single_file_skips_zero_frame_capture_with_warning(tmp_path, caplog):
    from octacam.process import transcode_jobs

    # Naming a 0-frame capture's file directly must skip it (mirror the folder
    # scan) instead of feeding a header-only file to ffmpeg.
    (tmp_path / "cam0.mkv").write_bytes(b"\x00" * 64)  # header-only stub
    _summary(tmp_path, [{"file": "cam0.mkv", "frames": 0}])
    jobs = transcode_jobs([tmp_path / "cam0.mkv"], recursive=False)
    assert jobs == []
    assert any("0 frames" in m for m in caplog.messages)


def test_single_file_uses_summary_in_its_folder(tmp_path):
    # A .raw named directly picks up its geometry from the summary in its folder;
    # reproduced as-saved, so the saved geometry is preserved.
    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(
        tmp_path,
        [
            _camera_entry(
                "cam0.raw",
                frame,
                transform=DisplayTransform(90),
                transform_applied=False,
            )
        ],
    )
    result = _run(str(tmp_path / "cam0.raw"), "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert _dims(tmp_path / "cam0.mp4") == (16, 12)


def test_recursive_and_mixed_args_dedup(tmp_path):
    sub_a = tmp_path / "a"
    sub_b = tmp_path / "b"
    sub_a.mkdir()
    sub_b.mkdir()
    frame = _frame(16, 12)
    _write_raw(sub_a / "cam.raw", frame)
    _write_raw(sub_b / "cam.raw", frame)
    _summary(sub_a, [_camera_entry("cam.raw", frame)])
    _summary(sub_b, [_camera_entry("cam.raw", frame)])
    # Pass the parent recursively AND sub_b/cam.raw explicitly: the duplicate
    # must collapse to a single job (no double transcode / error).
    result = _run(
        "-r", str(tmp_path), str(sub_b / "cam.raw"), "--no-grid", "--no-transfer"
    )
    assert result.exit_code == 0, result.output
    assert (sub_a / "cam.mp4").exists()
    assert (sub_b / "cam.mp4").exists()
    assert result.output.count(str(sub_b / "cam.mp4")) == 1


def test_delete_source_deletes_raw_and_sidecar_keeps_summary(tmp_path):
    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(
        tmp_path,
        [_camera_entry("cam0.raw", frame, transform_applied=True)],
    )
    result = _run(str(tmp_path), "--delete-source", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cam0.mp4").exists()
    assert not (tmp_path / "cam0.raw").exists()  # source raw removed
    assert (tmp_path / "recording_summary.json").exists()  # summary kept


def test_delete_source_deletes_mkv(tmp_path):
    _make_mkv(tmp_path / "cam.mkv", _frame(16, 12))
    result = _run(str(tmp_path), "-d", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cam.mp4").exists()
    assert not (tmp_path / "cam.mkv").exists()


def test_delete_source_keeps_file_when_transcode_fails(tmp_path):
    # A .raw with no summary geometry fails to transcode; the source must survive.
    (tmp_path / "orphan.raw").write_bytes(_frame(16, 12).tobytes())
    result = _run(str(tmp_path), "--delete-source", "--no-grid", "--no-transfer")
    assert result.exit_code != 0
    assert (tmp_path / "orphan.raw").exists()


def test_process_default_output_is_mp4(tmp_path):
    rec = tmp_path / "rec"
    rec.mkdir()
    frame = _frame(16, 12)
    _write_raw(rec / "cam.raw", frame)
    _summary(rec, [_camera_entry("cam.raw", frame)])
    # The output container is always mp4 (encoding comes from config/defaults).
    assert _run(str(rec), "--no-grid", "--no-transfer").exit_code == 0
    assert (rec / "cam.mp4").exists()


def test_process_cli_ffmpeg_progress_style(tmp_path):
    # --progress-style ffmpeg streams ffmpeg's native output but still succeeds.
    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(tmp_path, [_camera_entry("cam0.raw", frame)])
    result = _run(
        str(tmp_path), "--progress-style", "ffmpeg", "--no-grid", "--no-transfer"
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cam0.mp4").exists()


def test_process_cli_octacam_progress_style_is_default(tmp_path):
    # The default style transcodes cleanly (the bar is a no-op off a terminal).
    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(tmp_path, [_camera_entry("cam0.raw", frame)])
    result = _run(str(tmp_path), "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cam0.mp4").exists()
    assert str(tmp_path / "cam0.mp4") in result.output  # result path on stdout


def _fake_ffmpeg(tmp_path, monkeypatch):
    """An `ffmpeg` that finishes `a.*` at once and hangs on any other input."""
    exe = tmp_path / "ffmpeg.sh"
    exe.write_text(
        "#!/bin/sh\n"
        'for out; do :; done; : > "$out"\n'
        'case "$*" in *a.raw*) echo frame=1; echo progress=end; exit 0;; esac\n'
        "exec sleep 60\n"
    )
    exe.chmod(0o755)
    monkeypatch.setattr("octacam.transcode.find_ffmpeg", lambda **_: str(exe))


def test_process_cli_keyboardinterrupt_stops_gracefully(tmp_path, monkeypatch):
    # Ctrl-C with two encodes running: both end at once, with neither a final nor a
    # temp file, no further one starts, and the finished one stays.
    from octacam import process, transcode

    folder, frame = tmp_path / "rec", _frame(16, 12)
    folder.mkdir()
    names = ["a", "b", "c", "d"]
    for name in names:
        _write_raw(folder / f"{name}.raw", frame)
    _summary(folder, [_camera_entry(f"{n}.raw", frame) for n in names])
    _fake_ffmpeg(tmp_path, monkeypatch)

    class Pool(process.ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            if args[1].name == "c.raw":  # as it starts, before the run knows of it
                wait_until(lambda: len(transcode._running) == 2)
                raise KeyboardInterrupt
            return future

    monkeypatch.setattr(process, "ThreadPoolExecutor", Pool)
    result = _run(str(folder), "--no-grid", "--no-transfer")
    assert result.exit_code == 130, result.output  # 128 + SIGINT
    assert not transcode._running
    assert sorted(p.name for p in folder.glob("*")) == sorted(
        ["a.mp4", "recording_summary.json", *(f"{n}.raw" for n in names)]
    )


def test_raw_output_interrupt_cleans_temp(tmp_path, monkeypatch):
    # A Ctrl-C under --progress-style ffmpeg discards the partial temp too, and
    # leaves no ffmpeg running.
    from octacam import transcode

    raw = tmp_path / "cam.raw"
    _write_raw(raw, _frame(16, 12))

    def interrupt(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(transcode, "_parse_progress", interrupt)
    with pytest.raises(KeyboardInterrupt):
        transcode_file(
            raw,
            output=tmp_path / "cam.mkv",
            ffmpeg_params="-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray",
            width=16,
            height=12,
            fps=10.0,
            raw_output=True,
        )
    assert not transcode._running
    assert not (tmp_path / "cam.mkv").exists()
    assert not any(is_partial(p) for p in tmp_path.iterdir())


def test_transcode_skips_orphaned_partial_files(tmp_path):
    # A partial temp file a hard kill orphaned must not be picked up as a job.
    from octacam.process import transcode_jobs

    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam.raw", frame)
    _summary(tmp_path, [_camera_entry("cam.raw", frame)])
    orphan = _temp(tmp_path / "cam.mkv")
    orphan.write_bytes(b"\x00" * 32)  # leftover ".octacam-part" sibling
    assert is_partial(orphan)
    # ...whether discovered by a folder scan...
    jobs = transcode_jobs([tmp_path], recursive=False)
    assert sorted(j.input_path.name for j in jobs) == ["cam.raw"]  # orphan skipped
    # ...or named explicitly on the command line.
    explicit = transcode_jobs([orphan], recursive=False)
    assert explicit == []


def test_process_cli_rejects_unknown_progress_style(tmp_path):
    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(tmp_path, [_camera_entry("cam0.raw", frame)])
    result = _run(str(tmp_path), "--progress-style", "bogus")
    assert result.exit_code != 0


# --- concurrent transcodes of one output -------------------------------------
# The transcode temp name used to be deterministic (".<stem>.octacam-part<ext>")
# and atomic_output unlinked it on entry, so two `octacam process` runs over one
# folder -- trivially, `--last` in two terminals -- each destroyed the other's
# in-flight temp and then renamed a file it had not written onto the output.


def test_partial_path_is_unique_but_still_muxer_inferable(tmp_path):
    out = tmp_path / "cam.mp4"
    a, b = _temp(out), _temp(out)
    assert a != b, "two runs must not share one temp name"
    for p in (a, b):
        assert p.parent == out.parent  # same filesystem -> os.replace is atomic
        assert p.name.startswith(".")  # hidden
        assert PARTIAL_INFIX in p.name  # still recognised by the folder scan
        assert is_partial(p)
        assert p.suffix == ".mp4", "ffmpeg infers the muxer from the extension"


def test_concurrent_atomic_outputs_do_not_clobber_each_other(tmp_path):
    out = tmp_path / "cam.mp4"
    with atomic_output(out) as first:
        first.write_bytes(b"AAAA")
        # A second run starting while the first is still encoding.
        with atomic_output(out) as second:
            assert second != first
            assert first.exists(), "the second run deleted the first's live temp"
            assert first.read_bytes() == b"AAAA"
            second.write_bytes(b"BBBB")
        assert out.read_bytes() == b"BBBB"
        assert first.exists(), "promoting the second run's file removed the first's"
    # Both completed; the later finisher wins, and neither is left behind.
    assert out.read_bytes() == b"AAAA"
    assert not any(is_partial(p) for p in tmp_path.iterdir())


def test_orphaned_partials_are_still_reclaimed(tmp_path):
    # Uniqueness must not turn every hard kill into permanently leaked disk:
    # a temp nobody holds open is an orphan and is reclaimed on the next run,
    # including one left by the older deterministic-name octacam.
    out = tmp_path / "cam.mp4"
    orphan = _temp(out)
    orphan.write_bytes(b"x" * 64)
    legacy = out.with_name(f".{out.stem}{PARTIAL_INFIX}{out.suffix}")
    legacy.write_bytes(b"y" * 64)
    other = tmp_path / "second.mp4"  # a different output's temp is not ours
    other_orphan = _temp(other)
    other_orphan.write_bytes(b"z" * 64)

    with atomic_output(out) as tmp:
        assert not orphan.exists(), "orphan not reclaimed"
        assert not legacy.exists(), "legacy-format orphan not reclaimed"
        assert other_orphan.exists(), "swept a different output's temp"
        tmp.write_bytes(b"ok")
    assert out.read_bytes() == b"ok"


def test_two_threads_transcoding_one_output_both_succeed(tmp_path):
    # End to end through the real transcode path: two runs racing on one output
    # must both finish, leave no temp behind, and leave a playable file.
    import threading

    frame = _frame(32, 24)
    _write_raw(tmp_path / "cam.raw", frame)
    out = tmp_path / "cam.mkv"
    errors = []
    barrier = threading.Barrier(2, timeout=30)

    def run():
        try:
            barrier.wait()
            transcode_file(
                tmp_path / "cam.raw",
                output=out,
                width=frame.shape[1],
                height=frame.shape[0],
                fps=10.0,
            )
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors, errors
    assert out.exists() and out.stat().st_size > 0
    leftovers = [p.name for p in tmp_path.iterdir() if is_partial(p)]
    assert not leftovers, leftovers


def test_partial_sweep_escapes_glob_metacharacters_in_camera_names(tmp_path):
    # A camera name only has to be a single path segment, so "cam[1]" is legal.
    # Unescaped, its sweep pattern is a character class matching "cam1" -- which
    # would delete a *different* camera's in-flight temp.
    bracket = tmp_path / "cam[1].mp4"
    plain = tmp_path / "cam1.mp4"
    victim = _temp(plain)
    victim.write_bytes(b"another camera's work")

    with atomic_output(bracket) as tmp:
        assert victim.exists(), "sweep matched the wrong camera's temp"
        tmp.write_bytes(b"ok")
    assert bracket.read_bytes() == b"ok"
    assert victim.read_bytes() == b"another camera's work"

    # ...and its own orphans are still reclaimed.
    own = _temp(bracket)
    own.write_bytes(b"orphan")
    with atomic_output(bracket) as tmp:
        assert not own.exists()
        tmp.write_bytes(b"ok2")
    assert bracket.read_bytes() == b"ok2"


# ------------------------------------------- recording layout (either kind)
#
# A recording keeps its summary in an `octacam_recording` subfolder; one made
# before that keeps it flat beside the videos. Discovery must read both, and a
# walk must never treat the subfolder as a folder of videos of its own.


@pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
def test_folder_summary_drives_jobs_in_either_layout(tmp_path, nested):
    from octacam.process import transcode_jobs

    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(tmp_path, [_camera_entry("cam0.raw", frame, fps=25.0)], nested=nested)
    jobs = transcode_jobs([tmp_path], recursive=False)
    # The summary's file names are relative to the recording folder either way.
    assert [j.input_path for j in jobs] == [tmp_path / "cam0.raw"]
    assert (jobs[0].width, jobs[0].height, jobs[0].fps) == (16, 12, 25.0)


@pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
def test_single_file_finds_summary_in_either_layout(tmp_path, nested):
    from octacam.process import transcode_jobs

    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(tmp_path, [_camera_entry("cam0.raw", frame)], nested=nested)
    jobs = transcode_jobs([tmp_path / "cam0.raw"], recursive=False)
    assert len(jobs) == 1
    assert (jobs[0].width, jobs[0].height) == (16, 12)


def test_nested_summary_wins_over_an_older_flat_take(tmp_path):
    # Recorded into again after the layout change: the older take's flat summary
    # (and its video) stay behind, but the newer take's nested one is the word.
    from octacam.process import transcode_jobs

    frame = _frame(16, 12)
    _write_raw(tmp_path / "old.raw", frame)
    _write_raw(tmp_path / "new.raw", frame)
    _summary(tmp_path, [_camera_entry("old.raw", frame)])
    _summary(tmp_path, [_camera_entry("new.raw", frame)], nested=True)
    jobs = transcode_jobs([tmp_path], recursive=False)
    assert [j.input_path.name for j in jobs] == ["new.raw"]


def test_recursive_walk_never_treats_the_info_dir_as_videos(tmp_path, caplog):
    # A mixed tree: a flat (older) recording and a nested one. The nested one's
    # octacam_recording subfolder holds no videos; even a stray .mkv in it must
    # not be transcoded, nor warned about as a folder of loose files.
    from octacam.process import transcode_jobs

    frame = _frame(16, 12)
    flat = tmp_path / "day" / "flat"
    nested = tmp_path / "day" / "nested"
    for folder in (flat, nested):
        folder.mkdir(parents=True)
        _write_raw(folder / "cam.raw", frame)
    _summary(flat, [_camera_entry("cam.raw", frame)])
    _summary(nested, [_camera_entry("cam.raw", frame)], nested=True)
    _make_mkv(nested / RECORDING_INFO_DIRNAME / "stray.mkv", frame)
    caplog.clear()
    jobs = transcode_jobs([tmp_path], recursive=True)
    assert sorted(j.input_path for j in jobs) == [flat / "cam.raw", nested / "cam.raw"]
    assert not any(RECORDING_INFO_DIRNAME in m for m in caplog.messages)


def test_naming_the_info_dir_means_the_recording_around_it(tmp_path):
    from octacam.process import transcode_jobs

    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(tmp_path, [_camera_entry("cam0.raw", frame)], nested=True)
    jobs = transcode_jobs([tmp_path / RECORDING_INFO_DIRNAME], recursive=False)
    assert [j.input_path for j in jobs] == [tmp_path / "cam0.raw"]


def test_process_nested_recording_end_to_end_keeps_its_metadata(tmp_path):
    # A real (not mocked) transcode of a nested-layout .raw recording: the .mp4
    # lands beside the source, and --delete-source removes only the video.
    frame = _frame(16, 12)
    _write_raw(tmp_path / "cam0.raw", frame)
    _summary(tmp_path, [_camera_entry("cam0.raw", frame)], nested=True)
    result = _run(str(tmp_path), "-d", "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    assert _dims(tmp_path / "cam0.mp4") == (16, 12)
    assert not (tmp_path / "cam0.raw").exists()
    assert (tmp_path / RECORDING_INFO_DIRNAME / "recording_summary.json").exists()
    assert not (tmp_path / RECORDING_INFO_DIRNAME / "cam0.mp4").exists()


def _interrupted(folder, cameras):
    """The summary a take writes at its start, still on disk: octacam died."""
    info = folder / RECORDING_INFO_DIRNAME
    info.mkdir(parents=True, exist_ok=True)
    (info / "recording_summary.json").write_text(
        json.dumps(
            {
                "schema_version": 4,
                "aborted": True,
                "provisional": True,
                "fps_target": 10.0,
                "cameras": cameras,
            }
        )
    )


def test_an_interrupted_take_transcodes_what_reached_the_disk(tmp_path, caplog):
    from octacam.process import transcode_jobs

    # Its provisional summary counts no frame, yet the videos hold frames.
    _write_raw(tmp_path / "cam0.raw", np.concatenate([_frame(16, 12)] * 3))
    _make_mkv(tmp_path / "cam1.mkv", _frame(16, 12))
    (tmp_path / "cam2.raw").write_bytes(b"")
    (tmp_path / "cam3.mkv").write_bytes(b"\x00" * 64)  # header-only
    _interrupted(
        tmp_path,
        [
            {"file": f"cam{i}.{ext}", "frames": 0, "width": 16, "height": 12}
            for i, ext in enumerate(["raw", "mkv", "raw", "mkv"])
        ],
    )
    jobs = transcode_jobs([tmp_path], recursive=False)
    assert sorted(j.input_path.name for j in jobs) == ["cam0.raw", "cam1.mkv"]
    assert all(j.frames is None for j in jobs)  # sized from the file
    assert any("provisional" in m for m in caplog.messages)
    result = _run(str(tmp_path), "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    import cv2

    capture = cv2.VideoCapture(str(tmp_path / "cam0.mp4"))
    assert capture.get(cv2.CAP_PROP_FRAME_COUNT) == 3
    capture.release()
