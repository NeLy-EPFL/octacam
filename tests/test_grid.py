"""Grid compositor: full-range colour handling for YUV outputs.

The grid is the one path that defaults to a YUV pixel format (for browser /
QuickTime playback), so it must force full colour range or it loses the
0-255 -> 16-235 squeeze on every cell. See ffmpeg.color_range_args.
"""

import logging
import os
import subprocess

import numpy as np
import pytest

from octacam.ffmpeg import find_ffmpeg
from octacam.grid import build_grid_video
from octacam.transcode import transcode_file

pytest.importorskip("cv2")  # parity with the other ffmpeg-backed suites

W, H = 64, 48


_GRAY_FFMPEG_PARAMS = "-c:v libx264 -preset ultrafast -crf 0 -pix_fmt gray"


def _gray_mp4(folder, name, frame=None):
    """Write a tiny gray (full-range) mp4 cell named `<name>.mp4`."""
    if frame is None:
        frame = np.tile(np.arange(W, dtype=np.uint8) * (255 // (W - 1)), (H, 1))
    raw = folder / f"{name}.raw"
    raw.write_bytes(frame.astype(np.uint8).tobytes())
    out = folder / f"{name}.mp4"
    transcode_file(
        raw,
        out,
        ffmpeg_params=_GRAY_FFMPEG_PARAMS,
        width=W,
        height=H,
        fps=10.0,
        pixel_format="Mono8",
    )
    return out


def _gray_mp4_sized(folder, name, w, h, value):
    """Write a solid-gray (full-range) mp4 of arbitrary `w`x`h` size.

    Used to build a rig with non-uniform frame sizes so the grid's
    letterboxing can be exercised (unlike `_gray_mp4`, which is fixed at
    the module `W`x`H`).
    """
    frame = np.full((h, w), value, dtype=np.uint8)
    raw = folder / f"{name}.raw"
    raw.write_bytes(frame.tobytes())
    out = folder / f"{name}.mp4"
    transcode_file(
        raw,
        out,
        ffmpeg_params=_GRAY_FFMPEG_PARAMS,
        width=w,
        height=h,
        fps=10.0,
        pixel_format="Mono8",
    )
    return out


def _dry_run_cmd(caplog, folder, layout, pix_fmt):
    """Return the joined ffmpeg command build_grid_video would run."""
    with caplog.at_level(logging.INFO, logger="octacam"):
        build_grid_video(folder, layout=layout, pix_fmt=pix_fmt, dry_run=True)
    cmd = next((m for m in caplog.messages if "[dry-run] grid:" in m), None)
    assert cmd is not None, caplog.messages
    return cmd


def test_grid_yuv420p_forces_full_range(tmp_path, caplog):
    _gray_mp4(tmp_path, "a")
    _gray_mp4(tmp_path, "b")
    cmd = _dry_run_cmd(caplog, tmp_path, [["a", "b"]], "yuv420p")
    # Output stream is tagged full range, and the in-graph gray->yuv conversion
    # is pinned to full range so the luma is never squeezed into 16-235.
    assert "-color_range pc" in cmd
    assert "out_range=full" in cmd


def test_grid_gray_adds_no_range_flags(tmp_path, caplog):
    # gray (4:0:0) is already full range -- no -color_range / out_range churn.
    _gray_mp4(tmp_path, "a")
    _gray_mp4(tmp_path, "b")
    cmd = _dry_run_cmd(caplog, tmp_path, [["a", "b"]], "gray")
    assert "-color_range" not in cmd
    assert "out_range" not in cmd


def test_grid_yuv420p_preserves_full_range_end_to_end(tmp_path):
    # End-to-end through the real filter graph (the version-sensitive path):
    # a 0..252 ramp cell must come back spanning the full range with the stream
    # tagged color_range=pc, NOT clamped into limited range's 16-235.
    ramp = np.tile(np.arange(W, dtype=np.uint8) * (255 // (W - 1)), (H, 1))
    _gray_mp4(tmp_path, "a", frame=ramp)
    out = build_grid_video(
        tmp_path,
        layout=[["a", ""]],
        ffmpeg_params="-c:v libx264 -preset veryslow -crf 20 -pix_fmt gray",
        pix_fmt="yuv420p",
    )
    assert out is not None and out.exists()

    tag = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=color_range",
            "-of",
            "default=nw=1:nk=1",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert tag == "pc", tag

    # Crop the ramp cell back out and decode to full-range gray.
    dec = subprocess.run(
        [
            find_ffmpeg(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(out),
            "-vf",
            f"crop={W}:{H}:0:0",
            "-f",
            "rawvideo",
            "-pixel_format",
            "gray",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    ).stdout
    cell = np.frombuffer(dec, dtype=np.uint8)[: W * H].reshape(H, W)
    assert cell.min() <= 2 and cell.max() >= 250, (int(cell.min()), int(cell.max()))


def test_grid_letterboxes_non_uniform_sizes(tmp_path):
    # A rig with mismatched frame sizes must composite without distortion:
    # each mismatched cell is letterboxed (centred, black bars), never stretched
    # to fill.  Reference cell "a" is 64x48 (first present, row-major), so every
    # cell is 64x48.  "b" is wide (horizontal bars); "c" is tall (vertical bars).
    _gray_mp4_sized(tmp_path, "a", 64, 48, 100)  # reference size
    _gray_mp4_sized(tmp_path, "b", 128, 24, 255)  # wide white -> top/bottom bars
    _gray_mp4_sized(tmp_path, "c", 24, 128, 255)  # tall white -> left/right bars
    out = build_grid_video(
        tmp_path,
        layout=[["a", "b"], ["c", ""]],
        ffmpeg_params="-c:v libx264 -preset veryslow -crf 20 -pix_fmt gray",
        pix_fmt="yuv420p",
    )
    assert out is not None and out.exists()

    # 2x2 grid of uniform 64x48 cells -> 128x96.
    dims = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert dims == "128x96", dims

    def _cell(x, y):
        dec = subprocess.run(
            [
                find_ffmpeg(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(out),
                "-vf",
                f"crop=64:48:{x}:{y}",
                "-f",
                "rawvideo",
                "-pixel_format",
                "gray",
                "pipe:1",
            ],
            capture_output=True,
            check=True,
        ).stdout
        return np.frombuffer(dec, dtype=np.uint8)[: 64 * 48].reshape(48, 64)

    # Wide cell "b" (top-right): black bars top & bottom (would be white edge to
    # edge if stretched), and at least one full-width white content row.
    b = _cell(64, 0)
    assert b[0].max() < 40 and b[-1].max() < 40, "wide cell stretched, not letterboxed"
    assert (b.min(axis=1) > 200).any(), "no full-width content row in wide cell"

    # Tall cell "c" (bottom-left): black bars left & right, and at least one
    # full-height white content column.
    c = _cell(0, 48)
    assert c[:, 0].max() < 40 and c[:, -1].max() < 40, (
        "tall cell stretched, not letterboxed"
    )
    assert (c.min(axis=0) > 200).any(), "no full-height content column in tall cell"

    # Reference cell "a" (top-left) fills its cell (no bars): mid-gray throughout.
    a = _cell(0, 0)
    assert a.min() > 60 and a.max() < 140, (int(a.min()), int(a.max()))


def test_a_short_video_turns_black_instead_of_ending_the_grid(tmp_path, caplog):
    # A camera that died mid-take must not cut the others' part of the grid.
    for name, frames in (("a", 30), ("b", 10)):
        source = f"color=white:size={W}x{H}:rate=10,format=gray"
        subprocess.run(
            [find_ffmpeg(), "-loglevel", "error", "-f", "lavfi", "-i", source]
            + ["-frames:v", str(frames), "-c:v", "libx264", "-crf", "10"]
            + [str(tmp_path / f"{name}.mp4")],
            check=True,
        )
    with caplog.at_level(logging.WARNING, logger="octacam"):
        out = build_grid_video(tmp_path, layout=[["b", "a"]])
    assert out is not None
    assert "b.mp4 ends 2.0 s before the longest video" in caplog.text
    raw = subprocess.run(
        [find_ffmpeg(), "-loglevel", "error", "-i", str(out)]
        + ["-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
        capture_output=True,
        check=True,
    ).stdout
    grid = np.frombuffer(raw, dtype=np.uint8).reshape(-1, H, 2 * W)
    assert len(grid) == 30
    assert grid[5, :, :W].min() > 200  # b still runs
    assert grid[20, :, :W].max() < 20  # b is over: black
    assert grid[20, :, W:].min() > 200  # a runs on


def test_fps_value_handles_degenerate_zero_denominator():
    # ffprobe emits "0/0" for a stream with no defined frame rate; it must not
    # raise ZeroDivisionError (it is called outside _probe_video's try/except).
    from octacam.grid import _fps_value

    assert _fps_value("100/1") == 100.0
    assert abs(_fps_value("30000/1001") - 29.97) < 0.01
    assert _fps_value("0/0") == 0.0
    assert _fps_value("30") == 30.0  # bare numerator fallback preserved


def test_grid_treats_unprobeable_file_as_black_cell(tmp_path, caplog):
    # A present-but-unprobeable mp4 must become a black cell, not abort the whole
    # grid, and the reference geometry/fps comes from the first file that probes.
    _gray_mp4(tmp_path, "a")
    (tmp_path / "b.mp4").write_bytes(b"not a real video")  # present but unprobeable
    cmd = _dry_run_cmd(caplog, tmp_path, [["a", "b"]], "yuv420p")
    # b is fed as a lavfi black source at the reference size, not as -i b.mp4.
    assert "b.mp4" not in cmd
    assert f"color=black:size={W}x{H}" in cmd


def test_grid_skips_only_when_no_file_probes(tmp_path):
    # If every present file is unprobeable, the grid is skipped (returns None)
    # rather than crashing.
    (tmp_path / "a.mp4").write_bytes(b"garbage")
    (tmp_path / "b.mp4").write_bytes(b"garbage")
    out = build_grid_video(tmp_path, layout=[["a", "b"]], dry_run=True)
    assert out is None


def test_grid_rounds_odd_reference_dims_up_to_even(tmp_path):
    # An odd-dimension source (gray tolerates odd; yuv420p does not) must be
    # rounded up to even so the composed yuv420p grid actually encodes.
    _gray_mp4_sized(tmp_path, "a", 63, 47, 120)  # odd width and height
    out = build_grid_video(
        tmp_path,
        # 1 row (odd) -> composed height == cell height; odd 47 would break
        # yuv420p unless rounded up to 48. Black second cell satisfies xstack's
        # 2-input minimum.
        layout=[["a", ""]],
        ffmpeg_params="-c:v libx264 -preset veryslow -crf 20 -pix_fmt gray",
        pix_fmt="yuv420p",
    )
    assert out is not None and out.exists()
    dims = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert dims == "128x48", dims  # 2 cols x (63->64), 1 row x (47->48)


def test_auto_layout_shapes():
    from octacam.grid import auto_layout

    assert auto_layout([]) == []
    assert auto_layout(["a"]) == [["a"]]
    assert auto_layout(["a", "b", "c", "d"]) == [["a", "b"], ["c", "d"]]
    # Empty cells aren't real cameras and don't count toward the geometry.
    assert auto_layout(["a", "", "b"]) == [["a", "b"]]

    seven = auto_layout([f"c{i}" for i in range(7)])
    assert len(seven) == 3 and all(len(row) == 3 for row in seven)  # near-square
    flat = [cell for row in seven for cell in row]
    assert flat[:7] == [f"c{i}" for i in range(7)]
    assert flat[7:] == ["", ""]  # last row padded with black cells


# --- ffprobe discovery -------------------------------------------------------
# ffprobe is a *separate* binary from ffmpeg and imageio-ffmpeg bundles ffmpeg
# only, so "we found an ffmpeg" never implies "we have an ffprobe". A missing one
# used to raise FileNotFoundError out of _probe_video, past every per-cell guard,
# and abort the whole `octacam process` run after the transcodes but before the
# transfer.


def test_grid_skips_cleanly_when_ffprobe_is_missing(tmp_path, monkeypatch, caplog):
    from octacam import grid as grid_mod

    def _no_ffprobe():
        raise RuntimeError("No ffprobe executable found: ...")

    monkeypatch.setattr(grid_mod, "find_ffprobe", _no_ffprobe)
    _gray_mp4(tmp_path, "a")
    with caplog.at_level(logging.ERROR, logger="octacam"):
        out = grid_mod.build_grid_video(tmp_path, layout=[["a", ""]], dry_run=True)
    assert out is None  # skipped, not raised
    # ...and the operator is told the real reason, not "no probeable mp4 files".
    assert any("ffprobe" in m for m in caplog.messages), caplog.messages


def test_grid_probe_failure_of_one_file_still_builds(tmp_path, monkeypatch, caplog):
    # A per-file OSError (e.g. the probe binary vanishing mid-run) must degrade
    # that one cell to black, not abort the grid.
    from octacam import grid as grid_mod

    real = grid_mod._probe_video

    def flaky(path, ffprobe):
        if path.name == "b.mp4":
            raise OSError("probe blew up on this file")
        return real(path, ffprobe)

    _gray_mp4(tmp_path, "a")
    _gray_mp4(tmp_path, "b")
    monkeypatch.setattr(grid_mod, "_probe_video", flaky)
    cmd = _dry_run_cmd(caplog, tmp_path, [["a", "b"]], "yuv420p")
    assert "b.mp4" not in cmd
    assert f"color=black:size={W}x{H}" in cmd


def test_probe_runs_off_the_tty_and_is_bounded(tmp_path, monkeypatch):
    # Every ffmpeg-family launch in octacam keeps stdin off the controlling tty
    # (a kill mid-probe must not leave the terminal in no-echo mode) and is
    # bounded, so a hung probe can't wedge the run.
    from octacam import grid as grid_mod

    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        seen["argv0"] = cmd[0]
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(grid_mod.subprocess, "run", fake_run)
    _gray_mp4(tmp_path, "a")
    grid_mod.build_grid_video(tmp_path, layout=[["a", ""]], dry_run=True)
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["timeout"] == grid_mod.PROBE_TIMEOUT_S
    # ...and it is a resolved path, never the bare name off $PATH.
    assert os.path.isabs(seen["argv0"]), seen["argv0"]


# --- two configured grids must not mark each other stale --------------------- #


def test_two_visualizations_do_not_rebuild_each_other(tmp_path, monkeypatch):
    """A grid is never one of its own inputs, and never another grid's.

    Under `--no-transcode` `folder_outputs` is "every *.mp4 in the folder",
    which includes the configured grids. Comparing a grid against that set made
    two `[[visualization]]` entries mark each other stale -- building the first
    refreshes its mtime, so the second is now "older than the videos it
    composites" -- re-encoding both on every run and defeating the idempotent
    skip-if-exists contract, on precisely the flag documented for regenerating
    just the grids. Next run the roles swap, so it never settles.
    """
    import os
    import types

    from octacam.process import ProcessOptions, build_grids
    from octacam.process_jobs import NullReporter

    folder = tmp_path / "run1"
    folder.mkdir()
    cam_a, cam_b = folder / "cam0.mp4", folder / "cam1.mp4"
    grid_a, grid_b = folder / "grid.mp4", folder / "overview.mp4"
    for p in (cam_a, cam_b):
        p.write_bytes(b"src")
    # Both grids already exist and are NEWER than their sources: a correct run
    # rebuilds neither.
    for p in (grid_a, grid_b):
        p.write_bytes(b"grid")
        os.utime(p, (os.stat(cam_a).st_mtime + 10,) * 2)
    # ...but they differ from each other, which is what used to trip the check.
    os.utime(grid_b, (os.stat(grid_a).st_mtime + 5,) * 2)

    cfg = types.SimpleNamespace(
        visualization=[
            types.SimpleNamespace(
                name="grid.mp4",
                layout=[["cam0", "cam1"]],
                ffmpeg_params="",
                max_width=None,
            ),
            types.SimpleNamespace(
                name="overview.mp4",
                layout=[["cam0", "cam1"]],
                ffmpeg_params="",
                max_width=None,
            ),
        ],
        transcode=types.SimpleNamespace(ffmpeg_params=""),
        transfer=None,
    )
    built = []
    monkeypatch.setattr(
        "octacam.process.build_grid_video",
        lambda folder, **kw: built.append(kw["output"].name),
    )

    # --no-transcode semantics: every mp4 in the folder, grids included.
    build_grids(
        {folder: sorted(folder.glob("*.mp4"))},
        set(),
        ProcessOptions(),
        {folder: cfg},
        NullReporter(),
    )
    assert built == [], f"rebuilt grids that were already current: {built}"


def test_a_grid_needs_an_ffmpeg_with_its_encoder(tmp_path, monkeypatch, caplog):
    # The bundled ffmpeg has no NVENC. The grid must ask for one that does, and be
    # skipped where there is none: raising ended the run before its last transfer.
    def none_has_it(require_encoder=None):
        raise RuntimeError(f"no ffmpeg with {require_encoder}")

    monkeypatch.setattr("octacam.grid.find_ffmpeg", none_has_it)
    _gray_mp4_sized(tmp_path, "a", 64, 48, 100)
    grid = build_grid_video(tmp_path, [["a"]], ffmpeg_params="-c:v h264_nvenc -cq 19")
    assert grid is None
    assert "no ffmpeg with h264_nvenc" in caplog.text


def test_a_grid_older_than_its_source_is_still_rebuilt(tmp_path, monkeypatch):
    """The staleness check itself must survive the fix: a genuinely stale grid
    (older than a camera video it composites) is still redone.
    """
    import os
    import types

    from octacam.process import ProcessOptions, build_grids
    from octacam.process_jobs import NullReporter

    folder = tmp_path / "run1"
    folder.mkdir()
    grid = folder / "grid.mp4"
    grid.write_bytes(b"old")
    cam = folder / "cam0.mp4"
    cam.write_bytes(b"new")
    os.utime(cam, (os.stat(grid).st_mtime + 10,) * 2)

    cfg = types.SimpleNamespace(
        visualization=[
            types.SimpleNamespace(
                name="grid.mp4", layout=[["cam0"]], ffmpeg_params="", max_width=None
            )
        ],
        transcode=types.SimpleNamespace(ffmpeg_params=""),
        transfer=None,
    )
    built = []
    monkeypatch.setattr(
        "octacam.process.build_grid_video",
        lambda folder, **kw: built.append(kw["output"].name),
    )

    build_grids(
        {folder: sorted(folder.glob("*.mp4"))},
        set(),
        ProcessOptions(),
        {folder: cfg},
        NullReporter(),
    )
    assert built == ["grid.mp4"]


def test_grid_max_width_scales_the_cells_down(tmp_path):
    # A quick-look grid: cells scaled so the whole grid fits max_width, kept
    # even for yuv420p (QuickTime/Keynote).
    _gray_mp4_sized(tmp_path, "a", 64, 48, 100)
    _gray_mp4_sized(tmp_path, "b", 64, 48, 200)
    out = build_grid_video(
        tmp_path,
        layout=[["a", "b"], ["", "a"]],
        ffmpeg_params="-c:v libx264 -preset medium -crf 20",
        max_width=66,
    )
    assert out is not None
    dims = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,pix_fmt", "-of", "csv=p=0:s=x", str(out)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    # 2 cells of 32x24 (66/128 -> 33 -> 32); yuvj420p is full-range yuv420p
    assert dims in ("64x48xyuv420p", "64x48xyuvj420p"), dims


def test_visualization_max_width_is_read_from_the_config():
    from octacam.config import VisualizationConfig

    viz = VisualizationConfig(layout=[["a"]], max_width=1440)
    assert viz.max_width == 1440
    assert VisualizationConfig(layout=[["a"]]).max_width is None
