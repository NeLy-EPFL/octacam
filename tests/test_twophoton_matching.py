"""Discovery/settle/match logic for pairing ThorSync/ThorImage folders with
octacam takes -- all synthetic folder trees in tmp_path, no real 2P hardware
or hardware-derived fixtures needed.
"""

import dataclasses
import os
import time
from pathlib import Path

import pytest

from octacam.plugins.twophoton.matching import (
    TakeInfo,
    TwoPhotonFolder,
    _fly_prefix,
    _thorimage_base_name,
    _thorimage_detail,
    _thorimage_group_key,
    build_match_record,
    correlate_sync_folder_to_image,
    discover_twophoton_folders,
    is_settled,
    last_write,
    match_take_to_twophoton,
    match_takes_to_twophoton_batch,
    render_twophoton_manifest,
    thorsync_coverage,
)


def _touch(path: Path, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    os.utime(path, (mtime, mtime))


def _make_sync_folder(root: Path, experiment: str, name: str, mtime: float) -> Path:
    folder = root / experiment / name
    _touch(folder / "ThorRealTimeDataSettings.xml", mtime)
    _touch(folder / "Episode001.h5", mtime)
    return folder


def _make_image_folder(
    root: Path, experiment: str, name: str, u_time: float, last_frame_mtime: float
) -> Path:
    folder = root / experiment / name
    _touch(
        folder / "Experiment.xml",
        last_frame_mtime,  # Experiment.xml itself lands near the end, not the start
    )
    (folder / "Experiment.xml").write_text(
        f'<?xml version="1.0"?><ThorImageExperiment>'
        f'<Date date="x" uTime="{u_time}" /></ThorImageExperiment>'
    )
    os.utime(folder / "Experiment.xml", (last_frame_mtime, last_frame_mtime))
    _touch(folder / "ChanA_001_001_001_001.tif", last_frame_mtime)
    return folder


# --- discover_twophoton_folders ----------------------------------------------


def test_discover_finds_sync_and_image_folders(tmp_path):
    _make_sync_folder(tmp_path, "MB247_CI63", "SyncData102", mtime=1000.0)
    _make_image_folder(
        tmp_path, "MB247_CI63", "Fly1_004", u_time=1000.0, last_frame_mtime=1200.0
    )
    found = discover_twophoton_folders(tmp_path)
    kinds = {f.kind: f for f in found}
    assert set(kinds) == {"sync", "image"}
    assert kinds["sync"].path.name == "SyncData102"
    assert kinds["image"].path.name == "Fly1_004"


def test_discover_image_start_time_from_experiment_xml_not_directory_mtime(tmp_path):
    # ThorImage's directory mtime tracks the LAST frame written (thousands of
    # tif files keep bumping it) -- the real start must come from Experiment.xml.
    _make_image_folder(
        tmp_path, "MB247_CI63", "Fly1_004", u_time=1000.0, last_frame_mtime=1200.0
    )
    (folder,) = discover_twophoton_folders(tmp_path)
    assert folder.start_time == 1000.0
    assert last_write(folder) == 1200.0


def test_discover_image_falls_back_to_directory_mtime_without_utime(tmp_path):
    folder = tmp_path / "exp" / "Fly1"
    _touch(folder / "Experiment.xml", 500.0)
    (folder / "Experiment.xml").write_text("<ThorImageExperiment/>")  # no <Date>
    os.utime(folder / "Experiment.xml", (500.0, 500.0))
    (found,) = discover_twophoton_folders(tmp_path)
    assert found.kind == "image"
    assert found.start_time == found.path.stat().st_mtime


def test_discover_ignores_unrecognized_folders(tmp_path):
    (tmp_path / "exp" / "not_2p_data").mkdir(parents=True)
    (tmp_path / "exp" / "not_2p_data" / "readme.txt").write_text("hi")
    assert discover_twophoton_folders(tmp_path) == []


def test_discover_missing_source_root_returns_empty(tmp_path):
    assert discover_twophoton_folders(tmp_path / "does-not-exist") == []


def test_discover_last_mtime_is_max_across_nested_files(tmp_path):
    folder = _make_sync_folder(tmp_path, "exp", "SyncData001", mtime=1000.0)
    _touch(folder / "later.txt", 1500.0)
    (found,) = discover_twophoton_folders(tmp_path)
    assert last_write(found) == 1500.0


# --- is_settled ---------------------------------------------------------------


def test_a_folder_settles_once_its_files_are_old_enough_now(tmp_path):
    folder = _make_sync_folder(tmp_path, "exp", "SyncData001", mtime=1000.0)
    (found,) = discover_twophoton_folders(tmp_path)
    assert last_write(found) == 1000.0  # as the matching asked, hours ago
    assert is_settled(found, settle_s=300.0, now=1301.0)
    assert not is_settled(found, settle_s=300.0, now=1200.0)
    # The 2P PC's clock, 200 s behind ours, wrote that 101 s ago.
    assert not is_settled(found, settle_s=300.0, now=1301.0, ahead_s=-200.0)
    _touch(folder / "Episode001.h5", time.time())
    assert not is_settled(found, settle_s=300.0)


# --- match_take_to_twophoton ---------------------------------------------------


def test_match_finds_sync_and_image_within_window():
    # take = [1000, 1180]. gap_s is start-only now: sync |1036-1000|=36,
    # image |1000-1000|=0 -- both within match_window_s=120, so both match.
    # end_gap_s is informational only (signed: candidate.last_mtime -
    # take_end): sync 1250-1180=+70, image 1240-1180=+60 -- neither gates.
    sync = TwoPhotonFolder(Path("s"), "sync", start_time=1036.0, last_mtime=1250.0)
    image = TwoPhotonFolder(Path("i"), "image", start_time=1000.0, last_mtime=1240.0)
    matches = match_take_to_twophoton(
        take_start=1000.0,
        take_duration_s=180.0,
        candidates=[sync, image],
        match_window_s=120.0,
    )
    by_kind = {m.folder.kind: m for m in matches}
    assert set(by_kind) == {"sync", "image"}
    assert all(m.ambiguous is False for m in matches)
    assert by_kind["sync"].gap_s == 36.0
    assert by_kind["image"].gap_s == 0.0
    assert by_kind["sync"].end_gap_s == 70.0
    assert by_kind["image"].end_gap_s == 60.0


def test_match_respects_window_and_excludes_far_folders():
    far = TwoPhotonFolder(Path("far"), "sync", start_time=10_000.0, last_mtime=10_100.0)
    matches = match_take_to_twophoton(
        take_start=0.0,
        take_duration_s=10.0,
        candidates=[far],
        match_window_s=60.0,
    )
    assert matches == []


def test_match_returns_nothing_when_no_candidates_overlap():
    assert match_take_to_twophoton(0.0, 10.0, [], match_window_s=60.0) == []


def test_match_picks_closest_and_flags_ambiguous():
    # Both candidates start within match_window_s=120 of the take's own
    # start (5s and 10s away respectively) -- not a tie, so the closer one
    # wins outright rather than being flagged ambiguous.
    take_start, take_duration = 1000.0, 10.0
    closer = TwoPhotonFolder(
        Path("closer"), "sync", start_time=995.0, last_mtime=1005.0
    )
    farther = TwoPhotonFolder(
        Path("farther"), "sync", start_time=1010.0, last_mtime=1020.0
    )
    matches = match_take_to_twophoton(
        take_start, take_duration, [farther, closer], match_window_s=120.0
    )
    assert len(matches) == 1
    assert matches[0].folder is closer


def test_match_accepts_candidate_with_close_start_despite_different_duration():
    # Deliberate behavior change: duration/end no longer gate a match at
    # all -- octacam and the 2P side currently stop independently (no stop
    # signal yet), so a genuine pair's duration is expected to differ. A
    # candidate starting only 2s after the take, but running nearly 9x
    # longer (informational end_gap_s reflects that), must still match --
    # the close start is what matters.
    take_start, take_duration = 1000.0, 10.0  # take = [1000, 1010]
    much_longer = TwoPhotonFolder(
        Path("long"),
        "sync",
        start_time=1002.0,
        last_mtime=1090.0,  # 88s duration
    )
    (match,) = match_take_to_twophoton(
        take_start, take_duration, [much_longer], match_window_s=5.0
    )
    assert match.folder is much_longer
    assert match.gap_s == 2.0
    assert match.end_gap_s == 80.0


def test_match_excludes_short_unrelated_acquisition_inside_a_long_take():
    # Real bug found via production data: a short, unrelated 2P snapshot
    # nested entirely inside a much longer behavior take (ThorImage-only
    # sessions running 17-33s of a 129s take, no ThorSync to verify against)
    # satisfied a plain overlap check. Under the current start-only,
    # tight-window (5s) criterion this is excluded even more directly: such
    # a snapshot's own start essentially never coincidentally lands within a
    # few seconds of the take's start.
    take_start, take_duration = 1000.0, 129.0  # take = [1000, 1129]
    short_snapshot = TwoPhotonFolder(
        Path("snap"),
        "image",
        start_time=1020.0,
        last_mtime=1040.0,  # 20s in, 20s long
    )
    matches = match_take_to_twophoton(
        take_start, take_duration, [short_snapshot], match_window_s=5.0
    )
    assert matches == []


def test_match_never_forces_a_pairing_that_isnt_there():
    # A SyncData folder can legitimately span, or miss, an unrelated ThorImage
    # take -- a take with only a sync match must not fabricate an image match.
    sync = TwoPhotonFolder(Path("s"), "sync", start_time=1000.0, last_mtime=1010.0)
    matches = match_take_to_twophoton(1000.0, 10.0, [sync], match_window_s=60.0)
    assert [m.folder.kind for m in matches] == ["sync"]


# --- build_match_record --------------------------------------------------------


def test_build_match_record_uses_relative_paths():
    source_root = Path("/mnt/windows_share/MD")
    folder = TwoPhotonFolder(
        source_root / "MB247_CI63" / "SyncData102",
        "sync",
        start_time=1000.0,
        last_mtime=1010.0,
    )
    from octacam.plugins.twophoton.matching import TwoPhotonMatch

    record = build_match_record(
        [TwoPhotonMatch(folder, gap_s=3.456, ambiguous=False, end_gap_s=12.34)],
        source_root,
    )
    assert record == {
        "matched": [
            {
                "path": "MB247_CI63/SyncData102",
                "kind": "sync",
                "gap_s": 3.5,
                "end_gap_s": 12.3,
                "ambiguous": False,
                "confidence": "timestamp",
            }
        ]
    }


# --- match_takes_to_twophoton_batch (no double-booking, verified tier) ------

h5py = pytest.importorskip("h5py")
import numpy as np


def _pulse_train(total: int, edges: list[int], width: int = 1) -> np.ndarray:
    # width=1 so tightly-packed pulses (hundreds in a short segment) stay
    # distinct rising edges instead of merging into one continuous high run.
    arr = np.zeros((total, 1), dtype=np.uint32)
    for e in edges:
        arr[e : e + width] = 1
    return arr


def _make_verifiable_sync_folder(
    root: Path,
    experiment: str,
    name: str,
    *,
    mtime: float,
    capture_ranges: list[tuple[int, int]],
    cameras_per_segment: list[int],
    frameout_per_segment: list[int],
    total: int = 5000,
) -> TwoPhotonFolder:
    """A SyncData folder with a real (synthetic) Episode001.h5 whose segments
    produce known Cameras/FrameOut edge counts, one range per segment.
    """
    folder = root / experiment / name
    folder.mkdir(parents=True)
    capture_on = np.zeros((total, 1), dtype=np.uint32)
    cameras_edges: list[int] = []
    frameout_edges: list[int] = []
    for (start, end), n_cam, n_frame in zip(
        capture_ranges, cameras_per_segment, frameout_per_segment, strict=True
    ):
        capture_on[start:end] = 1
        step_cam = max(1, (end - start) // (n_cam + 1))
        cameras_edges += [start + step_cam * (i + 1) for i in range(n_cam)]
        step_frame = max(1, (end - start) // (n_frame + 1))
        frameout_edges += [start + step_frame * (i + 1) for i in range(n_frame)]
    with h5py.File(folder / "Episode001.h5", "w") as f:
        di = f.create_group("DI")
        di.create_dataset("CaptureOn", data=capture_on)
        di.create_dataset("Cameras", data=_pulse_train(total, cameras_edges))
        di.create_dataset("FrameOut", data=_pulse_train(total, frameout_edges))
    _touch(folder / "ThorRealTimeDataSettings.xml", mtime)
    os.utime(folder, (mtime, mtime))
    return TwoPhotonFolder(folder, "sync", start_time=mtime, last_mtime=mtime)


def _make_image_folder_with_timepoints(
    root: Path, experiment: str, name: str, *, u_time: float, timepoints: int
) -> TwoPhotonFolder:
    folder = root / experiment / name
    folder.mkdir(parents=True)
    (folder / "Experiment.xml").write_text(
        f'<?xml version="1.0"?><ThorImageExperiment>'
        f'<Date date="x" uTime="{u_time}" />'
        f'<Timelapse timepoints="{timepoints}" /></ThorImageExperiment>'
    )
    return TwoPhotonFolder(folder, "image", start_time=u_time, last_mtime=u_time)


def test_batch_prefers_exact_edge_match_over_approximate(tmp_path):
    # Real data found more than one SyncData folder land within tolerance
    # (+/-1) of a take's frame count when nearby takes ran similar durations --
    # the exact match is the one actually confirmed correct, and it must win
    # regardless of which candidate happens to come first in iteration order.
    take = TakeInfo(
        tmp_path / "rec", start_time=1000.0, duration_s=10.0, camera_frame_counts=[500]
    )
    approx_first = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",  # sorts/iterates before SyncData002
        mtime=990.0,
        capture_ranges=[(100, 4900)],
        cameras_per_segment=[501],  # off by 1 -- within tolerance, but not exact
        frameout_per_segment=[0],
    )
    exact_second = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData002",
        mtime=995.0,
        capture_ranges=[(100, 4900)],
        cameras_per_segment=[500],  # exact
        frameout_per_segment=[0],
    )
    results = match_takes_to_twophoton_batch(
        [take],
        [approx_first, exact_second],
        match_window_s=60.0,
        verify_window_s=1000.0,
        verify_with_signals=True,
    )
    (match,) = results[take.folder]
    assert match.folder is exact_second
    assert match.confidence == "verified"
    assert match.ambiguous is False


def test_batch_no_double_booking_for_timestamp_tier(tmp_path):
    # Two takes whose padded windows both overlap the SAME unverifiable
    # candidate must not both claim it.
    candidate = TwoPhotonFolder(
        tmp_path / "exp" / "SyncData001", "sync", start_time=1000.0, last_mtime=1010.0
    )
    take_a = TakeInfo(
        tmp_path / "a", start_time=990.0, duration_s=5.0, camera_frame_counts=[]
    )
    take_b = TakeInfo(
        tmp_path / "b", start_time=1050.0, duration_s=5.0, camera_frame_counts=[]
    )
    results = match_takes_to_twophoton_batch(
        [take_a, take_b],
        [candidate],
        match_window_s=120.0,
        verify_window_s=120.0,
        verify_with_signals=False,
    )
    claimed_by = [folder for folder, matches in results.items() if matches]
    assert len(claimed_by) == 1  # only one take got it, not both
    # The chronologically-first take gets it (processed in start_time order).
    assert claimed_by == [take_a.folder]
    assert results[take_b.folder] == []


def test_batch_same_sync_folder_verifies_two_different_segments(tmp_path):
    # A SyncData folder spanning two takes must be able to verify-match both,
    # via two different segments -- not claimed whole-folder.
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=1000.0,
        capture_ranges=[(100, 1900), (2100, 3900)],
        cameras_per_segment=[300, 700],
        frameout_per_segment=[0, 0],
    )
    take_a = TakeInfo(
        tmp_path / "a", start_time=1000.0, duration_s=10.0, camera_frame_counts=[300]
    )
    take_b = TakeInfo(
        tmp_path / "b", start_time=1050.0, duration_s=10.0, camera_frame_counts=[700]
    )
    results = match_takes_to_twophoton_batch(
        [take_a, take_b],
        [sync],
        match_window_s=60.0,
        verify_window_s=200.0,
        verify_with_signals=True,
    )
    (match_a,) = results[take_a.folder]
    (match_b,) = results[take_b.folder]
    assert match_a.confidence == match_b.confidence == "verified"
    assert match_a.folder is sync and match_b.folder is sync


def _series(tmp_path, n, *, spacing_s=300.0, without_thorsync=(), clock_s=0.0):
    """*n* equally long takes and their 2P data, take k's episode and images
    named k; no episode for *without_thorsync*, the 2P clock *clock_s* ahead.
    """
    takes, folders = [], []
    for k in range(1, n + 1):
        start = 1_000_000.0 + k * spacing_s
        takes.append(TakeInfo(tmp_path / f"take{k}", start, 10.0, [500]))
        if k not in without_thorsync:
            folders.append(
                _make_verifiable_sync_folder(
                    tmp_path,
                    "exp",
                    f"SyncData{k}",
                    mtime=start + clock_s - 1,
                    capture_ranges=[(100, 4900)],
                    cameras_per_segment=[500],
                    frameout_per_segment=[30],
                )
            )
        folders.append(
            _make_image_folder_with_timepoints(
                tmp_path, "exp", f"Fly{k}", u_time=start + clock_s, timepoints=30
            )
        )
    return takes, folders


def _pairs(takes, folders, **kwargs):
    results = match_takes_to_twophoton_batch(
        takes,
        folders,
        match_window_s=5.0,
        verify_window_s=3600.0,
        verify_with_signals=True,
        **kwargs,
    )
    return {
        take.folder.name: {m.folder.path.name: m for m in results[take.folder]}
        for take in takes
    }


def test_a_take_without_thorsync_never_gets_the_next_take_s_data(tmp_path):
    # Takes of a day are mostly equally long, so the pulse count alone fits them
    # all: with ThorSync off for the first take, every later one shifted by one,
    # "verified".
    takes, folders = _series(tmp_path, 4, without_thorsync={1})
    pairs = _pairs(takes, folders)
    assert set(pairs["take1"]) == {"Fly1"}
    assert pairs["take1"]["Fly1"].confidence == "timestamp"
    for k in (2, 3, 4):
        assert set(pairs[f"take{k}"]) == {f"SyncData{k}", f"Fly{k}"}
        assert all(m.confidence == "verified" for m in pairs[f"take{k}"].values())


@pytest.mark.parametrize("clock_s", [90.0, 200.0])
def test_clocks_that_disagree_are_matched_by_the_offset_the_takes_share(
    tmp_path, caplog, clock_s
):
    # Two PCs' clocks apart: no capture starts with its take. The offset is the
    # one most takes agree on, so a missing episode still shifts nothing, even
    # with another take's capture closer (200 s apart, takes every 300 s).
    takes, folders = _series(tmp_path, 4, without_thorsync={1}, clock_s=clock_s)
    pairs = _pairs(takes, folders)
    assert set(pairs["take1"]) == {"Fly1"}
    for k in (2, 3, 4):
        assert set(pairs[f"take{k}"]) == {f"SyncData{k}", f"Fly{k}"}
    match = pairs["take3"]["SyncData3"]
    assert match.clock_offset_s == pytest.approx(clock_s - 1, abs=0.1)
    assert match.gap_s < 1
    assert "Compare the clocks" in caplog.text


def test_a_known_take_s_capture_says_nothing_about_the_clocks(tmp_path):
    # A take with no 2P data at all, processed alone: the capture 5 min later
    # belongs to a take waiting to be processed.
    takes, folders = _series(tmp_path, 2)
    alone = [f for f in folders if f.path.name.endswith("2")]
    unsure = set()
    options = {"other_takes": takes[1:], "unsure": unsure}
    assert _pairs(takes[:1], alone, **options) == {"take1": {}}
    assert not unsure


def test_one_take_alone_does_not_tell_that_the_clocks_disagree(tmp_path, caplog):
    # Take 2 was deleted before it was processed (nothing knows it), and take 1 has
    # no 2P data: the capture of the same length 5 min later is not its.
    takes, folders = _series(tmp_path, 2)
    alone = [f for f in folders if f.path.name.endswith("2")]
    unsure = set()
    assert _pairs(takes[:1], alone, unsure=unsure) == {"take1": {}}
    assert {p.name for p in unsure} == {"SyncData2", "Fly2"}  # left where they are
    assert "once a second take shows the same" in caplog.text
    # The clocks are known to be that far apart.
    known = _pairs(takes[:1], alone, known_offsets_s=[299.0])["take1"]
    assert set(known) == {"SyncData2", "Fly2"}
    assert known["SyncData2"].clock_offset_s == 299.0


def test_a_paired_take_s_capture_is_not_given_to_the_next_take(tmp_path):
    # Clocks a minute apart: take 1 is paired, take 2's own capture lost frames.
    takes, folders = _series(tmp_path, 2, clock_s=60.0)
    lost = [dataclasses.replace(takes[1], camera_frame_counts=[490])]
    first = {f.path.resolve() for f in folders if f.path.name.endswith("1")}
    pairs = _pairs(lost, folders, known_offsets_s=[59.0], paired=lambda: first)
    assert set(pairs["take2"]) == {"SyncData2", "Fly2"}


def test_two_takes_a_few_seconds_apart_keep_their_own_data(tmp_path):
    # Take 1's camera line lost a pulse, take 2's is exact.
    takes, folders = _series(tmp_path, 2, spacing_s=12.0)
    takes[0] = dataclasses.replace(takes[0], camera_frame_counts=[501])
    pairs = _pairs(takes, folders)
    assert set(pairs["take1"]) == {"SyncData1", "Fly1"}
    assert set(pairs["take2"]) == {"SyncData2", "Fly2"}


def test_a_capture_right_with_the_next_take_is_not_this_one_s(tmp_path):
    # Take 1's own capture lost pulses, or ThorSync was off: the next one, 22 s later,
    # has its length. The next take may be processed later, or was before.
    takes, folders = _series(tmp_path, 2, spacing_s=22.0, without_thorsync={1})
    assert set(_pairs(takes, folders)["take1"]) == {"Fly1"}
    alone = _pairs(takes[:1], folders, other_takes=takes[1:])
    assert set(alone["take1"]) == {"Fly1"}


def test_takes_around_a_clock_change_get_the_data_of_their_own_clock(tmp_path):
    # Takes 1 and 2 are from before the clock was set right, 5 from after it. By the
    # clock as it is now, take 2 started with the data of take 1.
    takes, folders = _series(tmp_path, 2, spacing_s=60.0, clock_s=60.0)
    late_takes, late_folders = _series(tmp_path / "later", 5, spacing_s=60.0)
    takes += late_takes[4:]
    folders += [f for f in late_folders if f.path.name.endswith("5")]
    for offsets in ([0.0, 60.0], [60.0, 0.0]):
        pairs = _pairs(takes, folders, known_offsets_s=offsets)
        for k in (1, 2, 5):
            assert set(pairs[f"take{k}"]) == {f"SyncData{k}", f"Fly{k}"}


def test_images_that_began_with_the_capture_are_the_take_s(tmp_path):
    # Clocks 10 s apart, and ThorImage has written 20 of 30 frames: the take waits for
    # them (they are not settled) instead of going on without images.
    takes, folders = _series(tmp_path, 1, clock_s=10.0)
    (folders[1].path / "Experiment.xml").write_text(
        (folders[1].path / "Experiment.xml")
        .read_text()
        .replace('timepoints="30"', 'timepoints="90"')
    )
    pairs = _pairs(takes, folders)
    assert set(pairs["take1"]) == {"SyncData1", "Fly1"}
    assert pairs["take1"]["Fly1"].confidence == "timestamp"


def test_a_spent_episode_is_not_given_to_a_second_take(tmp_path):
    # Its one capture is take 1's: take 2, started within the match window, must
    # not get the same folder by time.
    (take, _), folders = _series(tmp_path, 2)
    second = TakeInfo(tmp_path / "second", take.start_time + 3, 5.0, [250])
    pairs = _pairs([take, second], [f for f in folders if f.path.name == "SyncData1"])
    assert set(pairs["take1"]) == {"SyncData1"}
    assert pairs["second"] == {}


def _make_fastz_image_folder(
    root: Path,
    experiment: str,
    name: str,
    *,
    u_time: float,
    timepoints: int,
    zsteps: int,
) -> TwoPhotonFolder:
    folder = root / experiment / name
    folder.mkdir(parents=True)
    (folder / "Experiment.xml").write_text(
        f'<?xml version="1.0"?><ThorImageExperiment>'
        f'<Date date="x" uTime="{u_time}" />'
        f'<ZStage steps="{zsteps}" enable="1" />'
        f'<Streaming enable="1" zFastEnable="1" flybackFrames="1" />'
        f'<Timelapse timepoints="{timepoints}" /></ThorImageExperiment>'
    )
    return TwoPhotonFolder(folder, "image", start_time=u_time, last_mtime=u_time)


def test_batch_verifies_fastz_image_by_frames_not_timepoints(tmp_path):
    # Real data (2026-10-07): FrameOut pulses once per scanned frame, so a
    # FastZ capture of 500 timepoints x (5 planes + 1 flyback) records 3000
    # edges -- comparing against bare timepoints failed every FastZ capture.
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=1000.0,
        capture_ranges=[(100, 19900)],
        cameras_per_segment=[500],
        frameout_per_segment=[3000],
        total=20000,
    )
    fastz = _make_fastz_image_folder(
        tmp_path, "exp", "Fly1_Streaming_FastZ", u_time=1001.0, timepoints=500, zsteps=5
    )
    take = TakeInfo(
        tmp_path / "rec", start_time=1000.0, duration_s=10.0, camera_frame_counts=[500]
    )
    results = match_takes_to_twophoton_batch(
        [take],
        [sync, fastz],
        match_window_s=5.0,
        verify_window_s=3600.0,
        verify_with_signals=True,
    )
    image = [m for m in results[take.folder] if m.folder.kind == "image"]
    assert [m.folder for m in image] == [fastz]
    assert image[0].confidence == "verified"
    assert correlate_sync_folder_to_image(sync, [fastz]) is fastz


def test_batch_verified_image_tier_ignores_far_away_same_count_folder(tmp_path):
    # Real bug (2026-10-07): with no time bound on the image tier, a weeks-old
    # ThorImage folder elsewhere on the share that happened to share the
    # FrameOut count was "verified" against a fresh take.
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=10_000_000.0,
        capture_ranges=[(100, 19900)],
        cameras_per_segment=[500],
        frameout_per_segment=[3000],
        total=20000,
    )
    weeks_old = _make_image_folder_with_timepoints(
        tmp_path, "old_exp", "Fly4_Streaming_004", u_time=1000.0, timepoints=3000
    )
    take = TakeInfo(
        tmp_path / "rec",
        start_time=10_000_000.0,
        duration_s=10.0,
        camera_frame_counts=[500],
    )
    results = match_takes_to_twophoton_batch(
        [take],
        [sync, weeks_old],
        match_window_s=5.0,
        verify_window_s=3600.0,
        verify_with_signals=True,
    )
    assert [m.folder.kind for m in results[take.folder]] == ["sync"]
    assert correlate_sync_folder_to_image(sync, [weeks_old]) is None


def _make_stopped_early_image_folder(
    root: Path, experiment: str, name: str, *, u_time: float, frames: int
) -> TwoPhotonFolder:
    """A 5000-timepoint stream stopped after *frames* frames (one file each)."""
    folder = root / experiment / name
    folder.mkdir(parents=True)
    (folder / "Experiment.xml").write_text(
        '<?xml version="1.0"?><ThorImageExperiment>'
        f'<Date date="x" uTime="{u_time}" />'
        '<Wavelengths><Wavelength name="ChanA" /></Wavelengths>'
        '<Streaming enable="1" zFastEnable="0" /><Timelapse timepoints="5000" />'
        "</ThorImageExperiment>"
    )
    for t in range(1, frames + 1):
        (folder / f"ChanA_001_001_001_{t:04d}.tif").write_bytes(b"")
    return TwoPhotonFolder(folder, "image", start_time=u_time, last_mtime=u_time)


def test_batch_verified_image_must_start_with_its_capture(tmp_path):
    # Real bug (2026-10-22 Fly1/003): two short captures 173 s apart, 649 and
    # 651 frames; SyncData206 recorded 651 FrameOut edges. The next take's
    # capture fit the count 2 edges better and was "verified" 169 s away, its
    # own take got no imaging, and the right capture was left unclaimed.
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData206",
        mtime=1001.0,
        capture_ranges=[(100, 4900)],
        cameras_per_segment=[50],
        frameout_per_segment=[651],
    )
    right = _make_stopped_early_image_folder(
        tmp_path, "exp", "Fly1_Streaming_002", u_time=1000.0, frames=649
    )
    next_one = _make_stopped_early_image_folder(
        tmp_path, "exp", "Fly1_Streaming_003", u_time=1173.0, frames=651
    )
    take = TakeInfo(
        tmp_path / "003", start_time=1001.0, duration_s=46.0, camera_frame_counts=[50]
    )
    results = match_takes_to_twophoton_batch(
        [take],
        [sync, right, next_one],
        match_window_s=5.0,
        verify_window_s=3600.0,
        verify_with_signals=True,
    )
    image = [m for m in results[take.folder] if m.folder.kind == "image"]
    assert [(m.folder, m.confidence) for m in image] == [(right, "verified")]
    assert correlate_sync_folder_to_image(sync, [next_one, right]) is right
    assert correlate_sync_folder_to_image(sync, [next_one]) is None


def _make_zstack_image_folder(
    root: Path, experiment: str, name: str, *, u_time: float, steps: int, average: int
) -> TwoPhotonFolder:
    folder = root / experiment / name
    folder.mkdir(parents=True)
    (folder / "Experiment.xml").write_text(
        f'<?xml version="1.0"?><ThorImageExperiment>'
        f'<Date date="x" uTime="{u_time}" />'
        f'<LSM averageMode="{int(average > 1)}" averageNum="{average}" />'
        f'<ZStage steps="{steps}" enable="1" />'
        f'<Streaming enable="0" zFastEnable="1" flybackFrames="1" />'
        f'<Timelapse timepoints="1" /></ThorImageExperiment>'
    )
    return TwoPhotonFolder(folder, "image", start_time=u_time, last_mtime=u_time)


def test_correlate_zstack_sync_by_per_slice_segments(tmp_path):
    # Real data (2026-10-07): a Z-stack's ThorSync episode has one CaptureOn
    # segment per slice, each with averageNum FrameOut edges (201 x 4). The
    # streaming rule (one segment's edges == timepoints == 1) never matched,
    # so every averaged Z-stack's SyncData fell into the generic bucket. Two
    # same-shaped stacks minutes apart (Fly1_Zstack / Fly1_Zstack_001) must be
    # told apart by start time.
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData135",
        mtime=1001.0,
        capture_ranges=[(100 + 300 * i, 300 + 300 * i) for i in range(5)],
        cameras_per_segment=[0] * 5,
        frameout_per_segment=[4] * 5,
    )
    right = _make_zstack_image_folder(
        tmp_path, "exp", "Fly1_Zstack", u_time=1000.0, steps=5, average=4
    )
    later = _make_zstack_image_folder(
        tmp_path, "exp", "Fly1_Zstack_001", u_time=1250.0, steps=5, average=4
    )
    unaveraged = _make_zstack_image_folder(
        tmp_path, "exp", "Fly1_Zstack_x4", u_time=1001.0, steps=5, average=1
    )
    assert correlate_sync_folder_to_image(sync, [later, unaveraged, right]) is right


def test_batch_verify_with_signals_false_uses_timestamp_tier_only(tmp_path):
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=1000.0,
        capture_ranges=[(100, 1900)],
        cameras_per_segment=[500],
        frameout_per_segment=[0],
    )
    take = TakeInfo(
        tmp_path / "a", start_time=1000.0, duration_s=10.0, camera_frame_counts=[500]
    )
    results = match_takes_to_twophoton_batch(
        [take],
        [sync],
        match_window_s=60.0,
        verify_window_s=200.0,
        verify_with_signals=False,
    )
    (match,) = results[take.folder]
    assert match.confidence == "timestamp"


def test_batch_transitive_image_match_via_frameout(tmp_path):
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=1000.0,
        capture_ranges=[(100, 1900)],
        cameras_per_segment=[500],
        frameout_per_segment=[50],
    )
    image = _make_image_folder_with_timepoints(
        tmp_path, "exp", "Fly1", u_time=1000.0, timepoints=50
    )
    other_image = _make_image_folder_with_timepoints(
        tmp_path, "exp", "Fly1_001", u_time=1000.0, timepoints=999
    )
    take = TakeInfo(
        tmp_path / "a", start_time=1000.0, duration_s=10.0, camera_frame_counts=[500]
    )
    results = match_takes_to_twophoton_batch(
        [take],
        [sync, image, other_image],
        match_window_s=60.0,
        verify_window_s=200.0,
        verify_with_signals=True,
    )
    kinds = {m.folder.kind: m for m in results[take.folder]}
    assert set(kinds) == {"sync", "image"}
    assert kinds["image"].folder is image
    assert kinds["image"].confidence == "verified"


# --- render_twophoton_manifest ----------------------------------------------


def _take(name, start_time, duration_s, armed=False, matches=None):
    return {
        "name": name,
        "start_time": start_time,
        "duration_s": duration_s,
        "armed": armed,
        "matches": matches or [],
    }


def test_render_twophoton_manifest_lists_matched_and_unmatched_takes():
    takes = [
        _take("Fly1/001", 1000.0, 25.0),
        _take(
            "Fly1/002",
            1100.0,
            129.0,
            matches=[
                {
                    "path": "PAM7xCI63/Fly1_007",
                    "kind": "image",
                    "gap_s": 31.7,
                    "ambiguous": False,
                    "confidence": "timestamp",
                }
            ],
        ),
    ]
    text = render_twophoton_manifest(
        "260903_PAM7xCI63", takes, [], source_reachable=True
    )
    assert "# 2P reconciliation -- 260903_PAM7xCI63" in text
    assert "Fly1/001" in text
    assert "**unmatched**" in text
    assert "PAM7xCI63/Fly1_007" in text
    assert "timestamp" in text
    assert "31.7s" in text


def test_render_twophoton_manifest_flags_ambiguous_match():
    takes = [
        _take(
            "Fly1/001",
            1000.0,
            10.0,
            matches=[
                {
                    "path": "exp/SyncData1",
                    "kind": "sync",
                    "gap_s": 5.0,
                    "ambiguous": True,
                    "confidence": "timestamp",
                }
            ],
        )
    ]
    text = render_twophoton_manifest("day", takes, [], source_reachable=True)
    assert "(ambiguous)" in text


def test_manifest_says_when_thorimage_saved_no_images(tmp_path):
    # 2026-10-16 Fly1/008 and /010: captures discarded in ThorImage keep only
    # Experiment.xml and the ROI files; their row says so.
    from octacam.plugins.twophoton.manifest import _with_images

    take = tmp_path / "Recording9_Synced_Streaming"
    copy = take / "2P" / "Fly1_Streaming_006"
    copy.mkdir(parents=True)
    for name in ("Experiment.xml", "ROIs.xaml", "ROIMask.raw", "ChanA_Preview.tif"):
        (copy / name).write_bytes(b"x")
    match = {
        "path": "exp/Fly1_Streaming_006",
        "kind": "image",
        "gap_s": 3.6,
        "confidence": "timestamp",
    }
    flagged = _with_images(take, match)
    text = render_twophoton_manifest(
        "day", [_take("Fly1/008", 1000.0, 20.0, matches=[flagged])], [], True
    )
    assert "Fly1_Streaming_006 (no images saved)" in text
    (copy / "ChanA.tif").write_bytes(b"x")
    assert "no_images" not in _with_images(take, match)


def test_render_twophoton_manifest_lists_unclaimed_folders():
    unclaimed = [
        TwoPhotonFolder(
            Path("/share/exp/Fly1_004"), "image", start_time=1000.0, last_mtime=1005.0
        ),
    ]
    text = render_twophoton_manifest("day", [], unclaimed, source_reachable=True)
    assert "Unclaimed 2P folders" in text
    assert "Fly1_004" in text
    assert "None." not in text


def test_render_twophoton_manifest_notes_when_source_unreachable():
    text = render_twophoton_manifest("day", [], [], source_reachable=False)
    assert "wasn't reachable" in text


def test_render_twophoton_manifest_says_none_when_nothing_unclaimed():
    text = render_twophoton_manifest(
        "day", [_take("Fly1/001", 1000.0, 10.0)], [], source_reachable=True
    )
    assert "None." in text


# --- _thorimage_base_name / correlate_sync_folder_to_image -------------------


def test_thorimage_base_name_strips_trailing_recording_number():
    assert _thorimage_base_name("Fly1_004") == "Fly1"
    assert _thorimage_base_name("Fly1") == "Fly1"
    assert _thorimage_base_name("Fly1_Zstack_000") == "Fly1_Zstack"
    assert _thorimage_base_name("Fly1_Zstack") == "Fly1_Zstack"
    assert _thorimage_base_name("Test1_018") == "Test1"


def test_fly_prefix_extracts_leading_fly_token():
    # Real data (2026-09-16): a fly-session's own folders can carry an
    # open-ended set of modality words with no digit to strip at all
    # (Streaming, Zstack, FastZ_Test, ZT_Test) -- _thorimage_base_name can't
    # unify these, so _fly_prefix extracts the fly identity itself instead.
    assert _fly_prefix("Fly1_Streaming_000") == "Fly1"
    assert _fly_prefix("Fly1_Zstack") == "Fly1"
    assert _fly_prefix("Fly1_FastZ_Test") == "Fly1"
    assert _fly_prefix("Fly1") == "Fly1"
    assert _fly_prefix("Fly12_ZT_Test") == "Fly12"
    assert _fly_prefix("Test1_018") is None
    assert _fly_prefix("SyncData125") is None


def test_thorimage_detail_extracts_modality_word():
    assert _thorimage_detail("Fly1_Zstack") == "Zstack"
    assert _thorimage_detail("Fly1_Zstack_000") == "Zstack"
    assert _thorimage_detail("Fly1_FastZ_Test") == "FastZ_Test"
    assert _thorimage_detail("Fly1_004") == ""
    assert _thorimage_detail("Fly1") == ""
    assert _thorimage_detail("SyncData125") == ""
    assert _thorimage_detail("Test1_018") == ""


def test_thorimage_group_key_prefers_fly_prefix_over_base_name():
    # Real bug: grouping a brand-new fly's own first batch by
    # _thorimage_base_name alone can't unify two different modality words
    # with no shared digit suffix ("Fly1_Zstack" and "Fly1_004" get
    # different base names) -- _thorimage_group_key must give them the same
    # key via the coarser Fly<N> prefix instead.
    assert _thorimage_group_key("Fly1_Zstack") == "Fly1"
    assert _thorimage_group_key("Fly1_004") == "Fly1"
    assert _thorimage_group_key("Fly1_Streaming_000") == "Fly1"
    # No Fly<N> token at all (e.g. a sync-correlated or free-form name) falls
    # back to the plain base name.
    assert _thorimage_group_key("SyncData125") == "SyncData125"
    assert _thorimage_group_key("Test1_018") == "Test1"


def test_correlate_sync_folder_to_image_finds_matching_candidate(tmp_path):
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=1000.0,
        capture_ranges=[(100, 1900)],
        cameras_per_segment=[500],
        frameout_per_segment=[50],
    )
    right = _make_image_folder_with_timepoints(
        tmp_path, "exp", "Fly1_Zstack", u_time=999.0, timepoints=50
    )
    wrong = _make_image_folder_with_timepoints(
        tmp_path, "exp", "Fly1_001", u_time=3000.0, timepoints=999
    )
    found = correlate_sync_folder_to_image(sync, [right, wrong])
    assert found is right


def test_correlate_sync_folder_to_image_returns_none_without_match(tmp_path):
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=1000.0,
        capture_ranges=[(100, 1900)],
        cameras_per_segment=[500],
        frameout_per_segment=[50],
    )
    unrelated = _make_image_folder_with_timepoints(
        tmp_path, "exp", "Fly1_001", u_time=2000.0, timepoints=999
    )
    assert correlate_sync_folder_to_image(sync, [unrelated]) is None


def test_correlate_sync_folder_to_image_returns_none_with_no_candidates(tmp_path):
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData001",
        mtime=1000.0,
        capture_ranges=[(100, 1900)],
        cameras_per_segment=[500],
        frameout_per_segment=[50],
    )
    assert correlate_sync_folder_to_image(sync, []) is None


def test_expected_frameout_edges_counts_frames_of_a_stopped_early_capture(tmp_path):
    # FrameOut only pulses for frames actually scanned: a capture stopped
    # after 418 of 3000 declared frames must verify against ~418 edges (real
    # 2026-10-14 Fly4_Streaming: 418 files, 419 FrameOut edges).
    from octacam.plugins.twophoton.matching import thorimage_expected_frameout_edges

    xml = tmp_path / "Experiment.xml"
    xml.write_text(
        '<?xml version="1.0"?><ThorImageExperiment><Wavelengths>'
        '<Wavelength name="ChanA" /><Wavelength name="ChanB" /></Wavelengths>'
        '<Streaming enable="1" zFastEnable="0" /><Timelapse timepoints="3000" />'
        "</ThorImageExperiment>"
    )
    assert thorimage_expected_frameout_edges(xml) == 3000  # nothing on disk yet
    for t in range(1, 419):
        (tmp_path / f"ChanA_001_001_001_{t:03d}.tif").write_bytes(b"")
    (tmp_path / "ChanA_Preview.tif").write_bytes(b"")
    assert thorimage_expected_frameout_edges(xml) == 418


def test_expected_frameout_edges_and_tolerance_for_a_frame_averaged_capture(tmp_path):
    # Real 2026-10-14 Fly4/003: rolling average N=4, stopped early -- 476
    # saved frames, 1906 FrameOut edges (one pulse per scan, the last group
    # cut short by the stop).
    from octacam.plugins.twophoton.matching import (
        thorimage_expected_frameout_edges,
        thorimage_frame_average,
        thorimage_frameout_tolerance,
    )

    xml = tmp_path / "Experiment.xml"
    xml.write_text(
        '<?xml version="1.0"?><ThorImageExperiment><Wavelengths>'
        '<Wavelength name="ChanA" /></Wavelengths>'
        '<LSM averageMode="1" averageNum="4" />'
        '<Streaming enable="1" zFastEnable="0" /><Timelapse timepoints="3000" />'
        "</ThorImageExperiment>"
    )
    for t in range(1, 477):
        (tmp_path / f"ChanA_001_001_001_{t:03d}.tif").write_bytes(b"")
    assert thorimage_frame_average(xml) == 4
    assert thorimage_expected_frameout_edges(xml) == 1904
    assert abs(1906 - 1904) <= thorimage_frameout_tolerance(xml)

    xml.write_text(xml.read_text().replace('averageMode="1"', 'averageMode="0"'))
    assert thorimage_frame_average(xml) == 1
    assert thorimage_expected_frameout_edges(xml) == 476


def test_render_twophoton_manifest_lists_thorsync_cut_offs_as_warnings(tmp_path):
    # Explicit over implicit: a ThorSync recording cut short (its duration
    # limit) is flagged on the take's row and listed up front, matched or not.
    from octacam.plugins.twophoton.matching import TwoPhotonFolder

    message = "ThorSync recording SyncData167 stopped at its 320 s duration limit ..."
    takes = [
        _take(
            "Fly1/002",
            1000.0,
            394.0,
            matches=[
                {
                    "path": "PAM7xCI80/SyncData167",
                    "kind": "sync",
                    "gap_s": 3.0,
                    "ambiguous": False,
                    "confidence": "timestamp",
                    "thorsync_cut_off": {
                        "recorded_s": 320.0,
                        "limit_s": 320.0,
                        "message": message,
                    },
                }
            ],
        )
    ]
    unclaimed = [
        TwoPhotonFolder(
            path=tmp_path / "PAM7xCI80" / "SyncData171",
            kind="sync",
            start_time=1500.0,
            last_mtime=1500.0,
        )
    ]
    text = render_twophoton_manifest(
        "261014_PAM7xCI80",
        takes,
        unclaimed,
        source_reachable=True,
        cut_offs={"SyncData171": "ThorSync recording SyncData171 stopped ..."},
    )
    head, _, rest = text.partition("## Behavior takes")
    assert "## (!) Warnings" in head
    assert f"- **Fly1/002**: {message}" in head
    assert "- **SyncData171** (unclaimed): ThorSync recording SyncData171" in head
    assert "PAM7xCI80/SyncData167 (!) cut off" in rest
    assert "SyncData171 (!) cut off" in rest
    # No cut-off: no warnings section at all.
    clean = render_twophoton_manifest(
        "day", [_take("Fly1/001", 1000.0, 10.0)], [], source_reachable=True
    )
    assert "Warnings" not in clean


def test_image_folder_without_images_is_not_settled_mid_acquisition(tmp_path):
    # ThorImage writes no TIFF until the capture ends: a folder holding only
    # its Experiment.xml is quiet for the whole take, not finished.
    from octacam.plugins.twophoton.matching import TwoPhotonFolder, is_settled

    folder = tmp_path / "Fly1_Streaming"
    folder.mkdir()
    (folder / "Experiment.xml").write_text("<ThorImageExperiment/>")
    (folder / "ChanA_Preview.tif").write_bytes(b"")  # previews don't count
    for path in folder.iterdir():
        os.utime(path, (1000.0, 1000.0))
    entry = TwoPhotonFolder(path=folder, kind="image", start_time=0.0)
    assert not is_settled(entry, 300, now=1000.0 + 600)  # 10 min quiet, still capturing
    assert is_settled(
        entry, 300, now=1000.0 + 3 * 3600
    )  # an aborted empty capture, later
    _touch(folder / "ChanA_001_001_001_001.tif", 1000.0)
    assert is_settled(entry, 300, now=1000.0 + 600)
    sync = TwoPhotonFolder(path=folder, kind="sync", start_time=0.0)
    assert is_settled(sync, 300, now=1000.0 + 600)


def test_expected_frameout_edges_for_a_stopped_early_averaged_fastz(tmp_path):
    # FrameOut pulses per scan: recorded volumes x (planes + flyback) x averaging.
    from octacam.plugins.twophoton.matching import (
        thorimage_declared_frameout_edges,
        thorimage_expected_frameout_edges,
        thorimage_frameout_tolerance,
        thorimage_planned_duration_s,
    )

    xml = tmp_path / "Experiment.xml"

    def write(average_mode):
        xml.write_text(
            '<?xml version="1.0"?><ThorImageExperiment><Wavelengths>'
            '<Wavelength name="ChanA" /></Wavelengths>'
            f'<LSM frameRate="10" averageMode="{average_mode}" averageNum="2" />'
            '<ZStage steps="5" enable="0" />'
            '<Streaming enable="1" zFastEnable="1" flybackFrames="1" />'
            '<Timelapse timepoints="500" /></ThorImageExperiment>'
        )

    write(0)
    assert thorimage_expected_frameout_edges(xml) == 3000  # nothing on disk: declared
    for z in range(1, 6):
        for t in range(1, 301):
            (tmp_path / f"ChanA_001_001_{z:03d}_{t:03d}.tif").write_bytes(b"")
    assert thorimage_expected_frameout_edges(xml) == 300 * 6  # stopped at 300 volumes
    assert thorimage_declared_frameout_edges(xml) == 3000
    # A stop can cut volumes short: two volumes' scans.
    assert thorimage_frameout_tolerance(xml) == 12
    write(1)
    assert thorimage_expected_frameout_edges(xml) == 300 * 6 * 2
    assert thorimage_frameout_tolerance(xml) == 24
    assert thorimage_planned_duration_s(xml) == pytest.approx(500 * 6 * 2 / 10)


def test_latest_thorimage_plan_reads_the_newest_streaming_acquisition(tmp_path):
    import os

    from octacam.plugins.twophoton.matching import latest_thorimage_plan

    def acquisition(name, timepoints, mtime):
        folder = tmp_path / "PAM7xCI80" / name
        folder.mkdir(parents=True)
        xml = folder / "Experiment.xml"
        xml.write_text(
            '<?xml version="1.0"?><ThorImageExperiment><LSM frameRate="7.7" />'
            f'<Timelapse timepoints="{timepoints}" /></ThorImageExperiment>'
        )
        os.utime(xml, (mtime, mtime))
        return folder

    streaming = acquisition("Fly5_Streaming", 3000, 1_000)
    acquisition("Fly5_Zstack", 1, 2_000)  # newer, but a Z-stack: no time plan
    folder, seconds = latest_thorimage_plan(tmp_path)
    assert folder == streaming
    assert seconds == pytest.approx(3000 / 7.7)


def test_sync_folder_start_survives_a_copy(tmp_path):
    # On the NAS a folder's own mtime is the copy time; ThorSync's settings
    # file keeps the acquisition's (copystat), so a 2P-only ThorSync folder
    # is still ordered by when it was recorded.
    import os

    from octacam.plugins.twophoton.matching import classify_twophoton_folder

    folder = tmp_path / "SyncData184"
    folder.mkdir()
    (folder / "ThorRealTimeDataSettings.xml").write_text("<ThorData/>")
    (folder / "Episode001.h5").write_bytes(b"")
    os.utime(folder / "ThorRealTimeDataSettings.xml", (1_000, 1_000))
    os.utime(folder, (9_000, 9_000))  # the copy
    assert classify_twophoton_folder(folder).start_time == 1_000


@pytest.mark.parametrize(("other_gap", "ambiguous"), [(4.0, True), (40.0, False)])
def test_batch_flags_two_sync_folders_fitting_equally_well(
    tmp_path, other_gap, ambiguous
):
    # Two ThorSync folders with the take's exact camera pulse count: the start
    # gap decides. Flagged ambiguous for audit only when the other one also
    # started about as close; takes of one length all fit each other's counts
    # (real 2026-10-16: every 67 s take was flagged, the others minutes away).
    take = TakeInfo(
        folder=tmp_path / "rec",
        start_time=1000.0,
        duration_s=10.0,
        camera_frame_counts=[500],
    )
    folders = [
        _make_verifiable_sync_folder(
            tmp_path,
            "exp",
            name,
            mtime=1000.0 + gap,
            capture_ranges=[(100, 4900)],
            cameras_per_segment=[500],
            frameout_per_segment=[0],
        )
        for name, gap in (("SyncData001", 2.0), ("SyncData002", other_gap))
    ]
    (match,) = match_takes_to_twophoton_batch(
        [take],
        folders,
        match_window_s=5.0,
        verify_window_s=600.0,
        verify_with_signals=True,
    )[take.folder]
    assert match.folder.path.name == "SyncData001"
    assert match.ambiguous is ambiguous


def _zstack_xml(folder: Path, *, steps: int, timepoints: int = 1, average: int = 1):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Experiment.xml").write_text(
        '<?xml version="1.0"?><ThorImageExperiment>'
        '<Date date="x" uTime="1000.0" /><Wavelengths><Wavelength name="ChanA" />'
        "</Wavelengths>"
        f'<LSM averageMode="{int(average > 1)}" averageNum="{average}" />'
        f'<ZStage steps="{steps}" enable="1" /><Streaming enable="0" />'
        f'<Timelapse timepoints="{timepoints}" /></ThorImageExperiment>'
    )
    return folder / "Experiment.xml"


def test_zstack_signature_counts_the_slices_of_a_stack_stopped_early(tmp_path):
    from octacam.plugins.twophoton.matching import thorimage_zstack_signature

    xml = _zstack_xml(tmp_path / "Fly1_Zstack", steps=5, average=4)
    assert thorimage_zstack_signature(xml) == (5, 4)  # nothing on disk yet
    for z in range(1, 4):
        (xml.parent / f"ChanA_001_001_{z:03d}_001.tif").write_bytes(b"")
    assert thorimage_zstack_signature(xml) == (3, 4)


def test_stopped_early_zstack_sync_correlates_with_its_image_folder(tmp_path):
    sync = _make_verifiable_sync_folder(
        tmp_path,
        "exp",
        "SyncData135",
        mtime=1001.0,
        capture_ranges=[(100 + 300 * i, 300 + 300 * i) for i in range(3)],
        cameras_per_segment=[0] * 3,
        frameout_per_segment=[1] * 3,
    )
    xml = _zstack_xml(tmp_path / "exp" / "Fly1_Zstack", steps=50)
    for z in range(1, 4):
        (xml.parent / f"ChanA_001_001_{z:03d}_001.tif").write_bytes(b"")
    image = TwoPhotonFolder(xml.parent, "image", start_time=1000.0, last_mtime=1000.0)
    assert correlate_sync_folder_to_image(sync, [image]) is image


def test_zstack_signature_of_a_zstack_repeated_over_time(tmp_path):
    from octacam.plugins.twophoton.matching import thorimage_zstack_signature

    xml = _zstack_xml(tmp_path / "Fly1_ZT", steps=3, timepoints=4)
    assert thorimage_zstack_signature(xml) == (12, 1)


def test_recorded_frames_are_counted_in_an_assembled_stack(tmp_path):
    # On the destination the frames are stacks: a stopped-early capture must
    # count as many frames there as on the share.
    tifffile = pytest.importorskip("tifffile")
    from octacam.plugins.twophoton.matching import (
        thorimage_expected_frameout_edges,
        thorimage_zstack_signature,
    )

    xml = _zstack_xml(tmp_path / "Fly1_Zstack", steps=50)
    tifffile.imwrite(
        xml.parent / "ChanA.tif",
        np.zeros((7, 16, 16), np.uint16),
        ome=True,
        metadata={"axes": "ZYX"},
    )
    assert thorimage_zstack_signature(xml) == (7, 1)

    stream = tmp_path / "Fly1_Streaming"
    stream.mkdir()
    (stream / "Experiment.xml").write_text(
        '<?xml version="1.0"?><ThorImageExperiment><Wavelengths>'
        '<Wavelength name="ChanA" /></Wavelengths>'
        '<Streaming enable="1" zFastEnable="0" /><Timelapse timepoints="3000" />'
        "</ThorImageExperiment>"
    )
    tifffile.imwrite(
        stream / "ChanA.tif",
        np.zeros((418, 16, 16), np.uint16),
        ome=True,
        metadata={"axes": "TYX"},
    )
    assert thorimage_expected_frameout_edges(stream / "Experiment.xml") == 418


def test_a_stopped_early_stream_may_scan_two_frames_it_never_saved(tmp_path):
    # Real 2026-10-16 (ThorImage stopped early): 93 and 112 saved frames, 95
    # and 114 FrameOut edges.
    from octacam.plugins.twophoton.matching import thorimage_frameout_tolerance

    xml = tmp_path / "Experiment.xml"
    xml.write_text(
        '<?xml version="1.0"?><ThorImageExperiment><Wavelengths>'
        '<Wavelength name="ChanA" /></Wavelengths>'
        '<Streaming enable="1" zFastEnable="0" /><Timelapse timepoints="3000" />'
        "</ThorImageExperiment>"
    )
    for t in range(1, 3001):
        (tmp_path / f"ChanA_001_001_001_{t:04d}.tif").write_bytes(b"")
    assert thorimage_frameout_tolerance(xml) == 1  # complete
    for t in range(94, 3001):
        (tmp_path / f"ChanA_001_001_001_{t:04d}.tif").unlink()
    assert thorimage_frameout_tolerance(xml) == 2


# --- thorsync_coverage ---------------------------------------------------------


def test_thorsync_coverage_finds_the_episode_that_recorded_the_capture(tmp_path):
    # ThorImage starts ThorSync a few seconds before its capture.
    _make_sync_folder(tmp_path, "PAM7xCI80", "SyncData184", mtime=995.0)
    _make_image_folder(
        tmp_path, "PAM7xCI80", "Fly1_Streaming", u_time=1000.0, last_frame_mtime=1400
    )
    coverage = thorsync_coverage(tmp_path)
    assert coverage is not None
    assert coverage.capture.name == "Fly1_Streaming"
    assert coverage.sync is not None and coverage.sync.name == "SyncData184"


def test_thorsync_coverage_accepts_an_episode_started_by_hand_long_before(tmp_path):
    sync = _make_sync_folder(tmp_path, "PAM7xCI80", "SyncData184", mtime=100.0)
    os.utime(sync / "Episode001.h5", (1300.0, 1300.0))  # still growing at 1000
    _make_image_folder(
        tmp_path, "PAM7xCI80", "Fly1_Streaming", u_time=1000.0, last_frame_mtime=1400
    )
    coverage = thorsync_coverage(tmp_path)
    assert coverage is not None and coverage.sync == sync


def test_thorsync_coverage_reports_a_capture_thorsync_never_recorded(tmp_path):
    # Real 2026-10-20: ThorImage's ThorSync box unticked for a whole day.
    _make_sync_folder(tmp_path, "PAM7xCI80", "SyncData184", mtime=100.0)  # ended
    _make_sync_folder(tmp_path, "PAM7xCI80", "SyncData185", mtime=2000.0)  # later
    _make_image_folder(
        tmp_path, "PAM7xCI80", "Fly1_Streaming", u_time=1000.0, last_frame_mtime=1400
    )
    coverage = thorsync_coverage(tmp_path)
    assert coverage is not None
    assert coverage.capture.name == "Fly1_Streaming"
    assert coverage.sync is None


def test_thorsync_coverage_is_none_without_a_capture(tmp_path):
    _make_sync_folder(tmp_path, "PAM7xCI80", "SyncData184", mtime=100.0)
    assert thorsync_coverage(tmp_path) is None
    assert thorsync_coverage(tmp_path / "missing") is None
