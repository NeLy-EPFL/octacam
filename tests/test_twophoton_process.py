"""`octacam process`'s 2P steps end to end, on synthetic recordings and a fake
share: pairing, the sweep, renumbering, and both recording layouts.
"""

import errno
import json
import os
import time
from pathlib import Path

import pytest
from helpers import plugin_doctor_text
from typer.testing import CliRunner

from octacam import session_cache
from octacam.cli import app

runner = CliRunner()


def _make_sync_folder(root, experiment, name, mtime):
    folder = root / experiment / name
    folder.mkdir(parents=True)
    for fname in ("ThorRealTimeDataSettings.xml", "Episode001.h5"):
        p = folder / fname
        p.write_bytes(b"x")
        os.utime(p, (mtime, mtime))
    os.utime(folder, (mtime, mtime))
    return folder


def _make_image_folder(root, experiment, name, *, u_time, mtime):
    """A ThorImage folder with no frames: enough for pairing and filing."""
    folder = root / experiment / name
    folder.mkdir(parents=True)
    xml = folder / "Experiment.xml"
    xml.write_text(
        '<?xml version="1.0"?><ThorImageExperiment>'
        f'<Date date="x" uTime="{u_time}" /></ThorImageExperiment>'
    )
    os.utime(xml, (mtime, mtime))
    os.utime(folder, (mtime, mtime))
    return folder


def _twophoton_toml(dest_root, source_root, **options):
    lines = [
        "[transfer]",
        f'directory = "{dest_root.as_posix()}"',
        "[[plugins]]",
        'name = "twophoton"',
        "[plugins.options]",
        f'source = "{source_root.as_posix()}"',
        "match_window_s = 60",
        "settle_s = 60",
    ]
    lines += [f"{key} = {json.dumps(value)}" for key, value in options.items()]
    return "\n".join(lines) + "\n"


def _make_take(
    folder,
    *,
    toml,
    take_start,
    armed=True,
    nested=False,
    duration_s=10.0,
    frames=10,
):
    """A recording with one finished video: flat (the rig's first layout) or
    nested (develop's: metadata in octacam_recording/, the plugin's facts in
    twophoton.json there).
    """
    folder.mkdir(parents=True, exist_ok=True)
    info = folder / "octacam_recording" if nested else folder
    info.mkdir(exist_ok=True)
    summary = {
        "schema_version": 4,
        "fps_target": 100,
        "relative_directory": folder.name,
        "start_time_ns": int(take_start * 1e9),
        "duration_s": duration_s,
        "cameras": [{"name": "camera_LF", "file": "camera_LF.mkv", "frames": frames}],
    }
    if nested:
        (info / "twophoton.json").write_text(json.dumps({"armed": armed}))
    else:
        summary["plugins"] = {"twophoton": {"armed": armed}}
    (info / "recording_summary.json").write_text(json.dumps(summary))
    (info / "octacam_config.toml").write_text(toml)
    (folder / "camera_LF.mp4").write_bytes(b"finished-transcode")
    return folder


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setenv("OCTACAM_CACHE_DIR", str(tmp_path / "cache"))


@pytest.mark.parametrize("nested", [False, True])
def test_an_armed_take_gets_its_2p_data(tmp_path, nested):
    dest_root = tmp_path / "dest"
    source_root = tmp_path / "share"
    take_start = 1_000_000.0
    _make_sync_folder(source_root, "Exp", "SyncData102", mtime=take_start + 2)
    folder = _make_take(
        tmp_path / "rec",
        toml=_twophoton_toml(dest_root, source_root),
        take_start=take_start,
        nested=nested,
    )
    result = runner.invoke(app, ["process", "--no-transcode", "--no-grid", str(folder)])
    assert result.exit_code == 0, result.output
    dest = dest_root / "rec"
    assert (dest / "2P" / "SyncData102" / "Episode001.h5").is_file()
    info = dest / "octacam_recording" if nested else dest
    record = json.loads((info / "twophoton_match.json").read_text())
    assert record["matched"][0]["path"] == "Exp/SyncData102"


def test_an_unarmed_take_is_not_paired(tmp_path):
    dest_root = tmp_path / "dest"
    source_root = tmp_path / "share"
    take_start = 1_000_000.0
    _make_sync_folder(source_root, "Exp", "SyncData102", mtime=take_start + 2)
    folder = _make_take(
        tmp_path / "rec",
        toml=_twophoton_toml(dest_root, source_root, attribute_unclaimed_to_fly=False),
        take_start=take_start,
        armed=False,
        nested=True,
    )
    result = runner.invoke(app, ["process", "--no-transcode", "--no-grid", str(folder)])
    assert result.exit_code == 0, result.output
    assert not (dest_root / "rec" / "2P").exists()
    # The sweep files the unclaimed folder in the generic bucket instead.
    assert list((dest_root / "2p_only" / "Exp").glob("*/SyncData102"))


def test_a_take_without_2p_data_yet_is_paired_by_a_later_run(tmp_path):
    dest_root = tmp_path / "dest"
    source_root = tmp_path / "share"
    (source_root / "Exp").mkdir(parents=True)
    take_start = 1_000_000.0
    folder = _make_take(
        tmp_path / "rec",
        toml=_twophoton_toml(dest_root, source_root),
        take_start=take_start,
        nested=True,
    )
    session_cache.record_recording(folder, "session")  # as a recording is
    result = runner.invoke(app, ["process", "--no-transcode", "--no-grid", str(folder)])
    assert result.exit_code == 0, result.output
    assert (folder / "octacam_recording" / "twophoton_pending.json").is_file()

    # The ThorSync folder appears (and settles) later: the next run's sweep,
    # on any recording, pairs it with the waiting take.
    _make_sync_folder(source_root, "Exp", "SyncData102", mtime=take_start + 2)
    result = runner.invoke(app, ["twophoton", "sweep", "--config", str(folder)])
    assert result.exit_code == 0, result.output
    assert (dest_root / "rec" / "2P" / "SyncData102" / "Episode001.h5").is_file()
    assert not (folder / "octacam_recording" / "twophoton_pending.json").exists()


def test_takes_are_renumbered_and_the_grids_follow(tmp_path, monkeypatch):
    dest_root = tmp_path / "dest"
    source_root = tmp_path / "share"
    take_start = 1_000_000.0
    _make_sync_folder(source_root, "Exp", "SyncData102", mtime=take_start + 2)
    toml = _twophoton_toml(dest_root, source_root)
    toml += '[[visualization]]\nname = "grid.mp4"\nlayout = [["camera_LF"]]\n'
    day = tmp_path / "261014_Exp" / "Fly1"
    first = _make_take(day / "001", toml=toml, take_start=take_start, nested=True)
    second = _make_take(
        day / "002", toml=toml, take_start=take_start + 600, armed=False, nested=True
    )
    for take, rel in ((first, "261014_Exp/Fly1/001"), (second, "261014_Exp/Fly1/002")):
        summary = take / "octacam_recording" / "recording_summary.json"
        data = json.loads(summary.read_text())
        data["relative_directory"] = rel
        summary.write_text(json.dumps(data))

    def build_grid(source, *args, output, **kwargs):
        output.write_bytes(b"grid")
        return output

    monkeypatch.setattr("octacam.process.build_grid_video", build_grid)
    result = runner.invoke(app, ["process", "--no-transcode", str(first), str(second)])
    assert result.exit_code == 0, result.output
    fly = dest_root / "261014_Exp" / "Fly1"
    assert sorted(p.name for p in fly.iterdir() if p.is_dir()) == [
        "Recording1_Synced",
        "Recording2_Beh",
    ]
    assert (fly / "Recording1_Synced" / "grid.mp4").is_file()
    assert (fly / "Recording1_Synced" / "2P" / "SyncData102").is_dir()
    assert (fly / "Recording2_Beh" / "grid.mp4").is_file()
    assert "Recording1_Synced" in (fly / "reconciliation_log.md").read_text()
    # The day's manifest is written after the renumbering: final names only.
    manifest = (dest_root / "261014_Exp" / "2p_reconciliation.md").read_text()
    assert "Fly1/Recording1_Synced |" in manifest, manifest
    assert "Fly1/001" not in manifest and "Fly1/002" not in manifest, manifest

    # A re-run copies into the renamed folders, never re-creating 001/002.
    result = runner.invoke(app, ["process", "--no-transcode", str(first), str(second)])
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in fly.iterdir() if p.is_dir()) == [
        "Recording1_Synced",
        "Recording2_Beh",
    ]


@pytest.mark.parametrize("dated", ["", "%Y"], ids=["plain", "dated"])
def test_a_fly_s_unclaimed_zstack_is_filed_under_it(tmp_path, dated):
    # A date code in the destination is the take's, for the 2P data as well.
    dest_root = tmp_path / "dest" / dated
    source_root = tmp_path / "share"
    take_start = 1_000_000_000.0  # a real-looking day for the same-day check
    _make_image_folder(
        source_root,
        "Exp",
        "Fly1_001",
        u_time=int(take_start) + 1,
        mtime=take_start + 30,
    )
    _make_image_folder(
        source_root,
        "Exp",
        "Fly1_Zstack",
        u_time=int(take_start) - 600,
        mtime=take_start - 500,
    )
    day = time_day(take_start)
    folder = _make_take(
        tmp_path / day / "Fly1" / "001",
        toml=_twophoton_toml(dest_root, source_root, reconcile_recordings=False),
        take_start=take_start,
        nested=True,
    )
    summary = folder / "octacam_recording" / "recording_summary.json"
    data = json.loads(summary.read_text())
    data["relative_directory"] = f"{day}/Fly1/001"
    summary.write_text(json.dumps(data))
    result = runner.invoke(app, ["process", "--no-transcode", "--no-grid", str(folder)])
    assert result.exit_code == 0, result.output
    year = time.strftime(dated, time.localtime(take_start))
    fly = tmp_path / "dest" / year / day / "Fly1"
    assert (fly / "001" / "2P" / "Fly1_001").is_dir()
    assert (fly / "2P_only" / "Fly1_Zstack").is_dir()
    assert (fly / "2P_only" / "Fly1_Zstack" / ".octacam_2p_source.json").is_file()


def time_day(epoch: float) -> str:
    return time.strftime("%y%m%d", time.localtime(epoch)) + "_Exp"


def test_doctor_checks_the_2p_share(tmp_path):
    config_dir = tmp_path / "rig"
    config_dir.mkdir()
    (config_dir / "octacam_config.toml").write_text(
        _twophoton_toml(tmp_path / "dest", tmp_path / "missing-share")
    )
    out = plugin_doctor_text(config_dir)
    assert "the 2P share" in out
    assert "not reachable" in out


def test_the_twophoton_commands_are_mounted():
    result = runner.invoke(app, ["twophoton", "--help"])
    assert result.exit_code == 0, result.output
    for name in ("verify", "sweep", "manifest", "reconcile", "reassemble", "render"):
        assert name in result.output


def test_a_legacy_transfer_twophoton_table_is_still_read(tmp_path):
    # A rig recording made before the move keeps [transfer.twophoton].
    dest_root = tmp_path / "dest"
    source_root = tmp_path / "share"
    take_start = 1_000_000.0
    _make_sync_folder(source_root, "Exp", "SyncData102", mtime=take_start + 2)
    toml = (
        f'[transfer]\ndirectory = "{dest_root.as_posix()}"\n'
        '[[plugins]]\nname = "twophoton"\n'
        f'[transfer.twophoton]\nsource = "{source_root.as_posix()}"\n'
        "match_window_s = 60\nsettle_s = 60\n"
    )
    folder = _make_take(tmp_path / "rec", toml=toml, take_start=take_start)
    result = runner.invoke(app, ["process", "--no-transcode", "--no-grid", str(folder)])
    assert result.exit_code == 0, result.output
    assert (dest_root / "rec" / "2P" / "SyncData102").is_dir()


def test_a_verified_copy_is_trusted_by_a_rerun_until_something_changes(
    tmp_path, monkeypatch
):
    from octacam.plugins.twophoton import copying
    from octacam.plugins.twophoton.matching import classify_twophoton_folder

    source = _make_sync_folder(tmp_path / "share", "Exp", "SyncData1", mtime=1000.0)
    folder = classify_twophoton_folder(source)
    assert folder is not None
    dest = tmp_path / "nas" / "SyncData1"
    verified = copying.CopyMode(verify=True, by_content=False, dry_run=False)
    deleting = copying.CopyMode(verify=True, by_content=True, dry_run=False)
    assert not copying.copy_twophoton_folder(folder, dest, verified).failed

    def no_rehash(*args, **kwargs):
        raise AssertionError("re-hashed a verified copy")

    # A delete needs the content check the first copy did not make...
    monkeypatch.setattr(copying, "transfer_tree", no_rehash)
    with pytest.raises(AssertionError):
        copying.copy_twophoton_folder(folder, dest, deleting)
    monkeypatch.undo()
    assert not copying.copy_twophoton_folder(folder, dest, deleting).failed
    # ...and once made, a re-run trusts it.
    monkeypatch.setattr(copying, "transfer_tree", no_rehash)
    copying.write_source_marker(dest, "Exp")  # the sweep's own note
    result = copying.copy_twophoton_folder(folder, dest, deleting)
    assert sorted(result.skipped) == ["Episode001.h5", "ThorRealTimeDataSettings.xml"]

    # A damaged copy (another size) or a changed source is copied again.
    (dest / "Episode001.h5").write_bytes(b"truncated!")
    with pytest.raises(AssertionError):
        copying.copy_twophoton_folder(folder, dest, deleting)
    monkeypatch.undo()
    assert not copying.copy_twophoton_folder(folder, dest, deleting).failed
    assert (dest / "Episode001.h5").read_bytes() == b"x"
    os.utime(source / "Episode001.h5", (2000.0, 2000.0))
    monkeypatch.setattr(copying, "transfer_tree", no_rehash)
    with pytest.raises(AssertionError):
        copying.copy_twophoton_folder(folder, dest, deleting)


def test_the_destination_walk_stops_at_the_layout_s_depth(tmp_path, monkeypatch):
    # Tommy's review: the walk descended into everything under the transfer
    # root (analysis outputs, years of other folders) on every run.
    from octacam.plugins.twophoton import nas

    take = tmp_path / "261020_Exp" / "Fly1" / "001"
    (take / "2P" / "Fly1_Streaming").mkdir(parents=True)
    (take / "recording_summary.json").write_text("{}")
    deep = tmp_path / "analysis" / "a" / "b" / "c" / "d" / "e"
    (deep / "2P" / "X").mkdir(parents=True)
    (deep / "recording_summary.json").write_text("{}")
    walked = []
    real_walk = os.walk

    def spy(top, *a, **kw):
        for directory, subdirs, files in real_walk(top, *a, **kw):
            walked.append(Path(directory))
            yield directory, subdirs, files

    monkeypatch.setattr(nas.os, "walk", spy)
    index = nas.NasIndex.build(tmp_path)
    assert [t.path for t in index.takes] == [take]
    assert index.twophoton_dirs == [take / "2P" / "Fly1_Streaming"]
    assert max(len(d.relative_to(tmp_path).parts) for d in walked) <= nas.MAX_DEPTH

    # A folder of analysis outputs (thousands of folders, 80 s over the share)
    # stays out of it altogether.
    walked.clear()
    assert [t.path for t in nas.NasIndex.build(tmp_path, skip=["analysis"]).takes]
    assert tmp_path / "261020_Exp" in walked and tmp_path / "analysis" not in walked


def test_a_share_that_drops_during_the_walk_is_no_empty_day(tmp_path, monkeypatch):
    # A take the walk could not see has its 2P data swept as nobody's.
    from octacam.plugins.twophoton import nas

    day = tmp_path / "261020_Exp"
    day.mkdir()
    real_scandir = os.scandir

    def scandir(path):
        if Path(path) == day:
            raise OSError(errno.EHOSTDOWN, "Host is down", str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(OSError, match="Host is down"):
        nas.NasIndex.build(tmp_path)
