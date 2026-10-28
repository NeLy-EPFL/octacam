"""The detached-processing job store (octacam.process_jobs) + worker path."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time

import numpy as np
import pytest
from typer.testing import CliRunner

from octacam import process_jobs as pj
from octacam.cli import app

runner = CliRunner()


def _job(job_id="20260101T000000-1", **kw):
    return pj.JobStatus(job_id=job_id, **kw)


def _recording_folder(tmp_path, name="run1", frames=1):
    """A minimal .raw recording folder the transcoder can process."""
    folder = tmp_path / name
    folder.mkdir()
    frame = np.arange(12 * 16, dtype=np.uint8).reshape(12, 16)
    (folder / "cam.raw").write_bytes(frame.tobytes() * frames)
    (folder / "recording_summary.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "fps_target": 10.0,
                "cameras": [
                    {
                        "file": "cam.raw",
                        "width": 16,
                        "height": 12,
                        "pixel_format": "Mono8",
                        "fps": 10.0,
                        "frames": frames,
                        "transform": {"scale_x": 1, "scale_y": 1, "rotation_deg": 0},
                        "transform_applied": False,
                    }
                ],
            }
        )
    )
    return folder


# --------------------------------------------------------------- store I/O


def test_jobs_dir_honors_cache_override(cache_dir):
    assert pj.jobs_dir() == cache_dir / "jobs"


def test_status_round_trip(cache_dir):
    jd = pj.job_dir("j1")
    s = _job("j1", state="running", phase="transcode", percent=42.0, folders=["/a"])
    pj.write_status(jd, s)
    r = pj.read_status(jd)
    assert r is not None
    assert (r.state, r.phase, r.percent, r.folders) == (
        "running",
        "transcode",
        42.0,
        ["/a"],
    )


def test_read_status_tolerant(cache_dir):
    jd = pj.job_dir("j2")
    jd.mkdir(parents=True)
    assert pj.read_status(jd) is None  # missing
    pj._status_path(jd).write_text("{ not json")
    assert pj.read_status(jd) is None  # corrupt
    pj._status_path(jd).write_text(json.dumps({"no": "job_id"}))
    assert pj.read_status(jd) is None  # missing required field


def test_is_live_via_flock(cache_dir):
    jd = pj.job_dir("j3")
    jd.mkdir(parents=True)
    assert pj.is_live(jd) is False  # no lock file
    import fcntl

    # Held open: the job reads as live while it is.
    handle = open(pj._lock_path(jd), "a+")  # noqa: SIM115
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    try:
        assert pj.is_live(jd) is True
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
    assert pj.is_live(jd) is False


# --------------------------------------------------------------- reconcile / admin


def test_list_jobs_reconciles_dead_running_to_failed(cache_dir):
    jd = pj.job_dir("j4")
    pj.write_status(jd, _job("j4", state="running", pid=999999))
    # No live lock and not terminal -> reported failed on read.
    (job,) = pj.list_jobs()
    assert job.state == "failed"
    assert job.error


def test_starting_grace_not_yet_failed(cache_dir, monkeypatch):
    jd = pj.job_dir("j5")
    pj.write_status(jd, _job("j5", state="starting"))
    # Fresh "starting" (within grace) is not yet declared dead.
    (job,) = pj.list_jobs()
    assert job.state == "starting"


def test_resolve_and_latest(cache_dir):
    pj.write_status(
        pj.job_dir("a"), _job("a", state="done", started="2026-01-01T00:00:00+00:00")
    )
    pj.write_status(
        pj.job_dir("b"), _job("b", state="running", started="2026-01-02T00:00:00+00:00")
    )
    assert pj.resolve_job("a").job_id == "a"
    assert pj.resolve_job("missing") is None
    # latest overall is b; latest *live* is b (a is terminal), require_live filters a.
    assert pj.latest_job().job_id == "b"
    assert pj.resolve_job("a", require_live=True) is None  # terminal


def test_prune_removes_old_finished(cache_dir):
    jd = pj.job_dir("old")
    pj.write_status(jd, _job("old", state="done"))
    old = time.time() - 40 * 86400
    os.utime(pj._status_path(jd), (old, old))
    pj.prune()
    assert not jd.exists()


def test_cancel_signals_only_when_live(cache_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(pj.os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))
    monkeypatch.setattr(pj.os, "getpgid", lambda pid: pid)

    dead = _job("dead", pid=4242)
    assert pj.cancel(dead) is False  # not live -> no signal
    assert calls == []

    # A live job (hold its flock) is signalled.
    jd = pj.job_dir("live")
    jd.mkdir(parents=True)
    import fcntl

    # Held open: the job reads as live while it is.
    handle = open(pj._lock_path(jd), "a+")  # noqa: SIM115
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    try:
        assert pj.cancel(_job("live", pid=4242)) is True
        assert calls == [(4242, signal.SIGINT)]
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def test_pause_resume_flag(cache_dir):
    jd = pj.job_dir("p")
    jd.mkdir(parents=True)
    s = _job("p")
    assert pj.pause(s) is True and pj.is_manually_paused(jd) is True
    assert pj.resume(s) is True and pj.is_manually_paused(jd) is False


# --------------------------------------------------------------- spawn (mocked)


def test_spawn_detached_writes_starting_and_builds_cmd(
    cache_dir, tmp_path, monkeypatch
):
    captured = {}

    class FakeProc:
        pid = 5555

    def fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        captured["kw"] = kw
        return FakeProc()

    monkeypatch.setattr(pj.subprocess, "Popen", fake_popen)
    folder = tmp_path / "rec"
    folder.mkdir()
    status = pj.spawn_detached(argv_tail=["--no-grid", str(folder)], folders=[folder])

    # A "starting" status.json exists with pid recorded.
    on_disk = pj.read_status(pj.job_dir(status.job_id))
    assert on_disk.state == "starting" and on_disk.pid == 5555
    # The child is invoked via `python -m octacam process ... --_job-dir <dir>`.
    cmd = captured["cmd"]
    assert cmd[0] == sys.executable and cmd[1:3] == ["-m", "octacam"]
    assert "process" in cmd and "--_job-dir" in cmd
    assert captured["kw"]["start_new_session"] is True
    # The child's log is a pipe, so color is forced on: log.txt keeps ANSI that
    # `jobs attach` replays in color.
    assert captured["kw"]["env"].get("FORCE_COLOR") == "1"


# --------------------------------------------------------------- attach helpers


def test_log_follower_line_buffering(cache_dir, tmp_path):
    log = tmp_path / "log.txt"
    log.write_text("full line\npartial")  # no trailing newline
    f = pj._LogFollower(log)
    assert f.lines() == ["full line"]  # the partial tail is held back
    with log.open("a") as fh:
        fh.write(" now complete\nsecond\n")
    assert f.lines() == ["partial now complete", "second"]
    assert f.lines() == []  # nothing new
    # drain() surfaces a dangling partial once the job has ended.
    with log.open("a") as fh:
        fh.write("dangling")
    assert f.drain() == ["dangling"]


def test_bar_description_and_counts():
    running = _job(state="running", phase="transcode", current_file="cam3.mkv")
    assert pj._bar_description(running) == "transcode: cam3.mkv"
    assert pj._bar_counts(_job(files_done=2, files_total=6)) == "2/6"
    assert pj._bar_counts(_job(files_total=0)) == ""
    paused = _job(state="running", paused=True, paused_reason="capture-active")
    assert pj._bar_description(paused) == "paused (capture-active)"
    # A phase with no current file falls back to the phase name; none -> the state.
    assert pj._bar_description(_job(state="running", phase="grid")) == "grid"
    assert pj._bar_description(_job(state="starting")) == "starting"


def test_attach_follows_running_job_to_completion(cache_dir, monkeypatch, capsys):
    import fcntl

    from rich.console import Console

    jd = pj.job_dir("follow")
    jd.mkdir(parents=True)
    pj.write_status(jd, _job("follow", state="running", phase="transcode", pid=1))
    pj._log_path(jd).write_text("[transcode 1/1] cam0.mkv\n")
    # Hold the lock so the job reads as live until we flip it to done.
    handle = open(pj._lock_path(jd), "a+")  # noqa: SIM115
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

    def flip_to_done(_):
        pj.write_status(jd, _job("follow", state="done", phase="transcode"))

    monkeypatch.setattr(pj.time, "sleep", flip_to_done)  # end the follow loop
    try:
        rc = pj.attach(_job("follow", state="running", pid=1), Console())
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
    out = capsys.readouterr().out
    assert rc == 0
    assert "[transcode 1/1] cam0.mkv" in out  # tailed log line
    assert "finished" in out  # final outcome after the bar tears down


# --------------------------------------------------------------- worker e2e


def _run_worker(job_id, folder, *extra):
    jd = pj.job_dir(job_id)
    jd.mkdir(parents=True, exist_ok=True)
    pj.write_status(jd, _job(job_id, folders=[str(folder)]))
    result = runner.invoke(app, ["process", str(folder), "--_job-dir", str(jd), *extra])
    return jd, result


def test_worker_transcodes_and_marks_done(cache_dir, tmp_path):
    folder = _recording_folder(tmp_path)
    jd, result = _run_worker("w1", folder, "--no-grid", "--no-transfer")
    assert result.exit_code == 0, result.output
    s = pj.read_status(jd)
    assert s.state == "done" and s.files_done == s.files_total == 1
    assert s.percent == 100.0
    assert s.stage == "data"  # no grid or transfer: never got past its data
    assert (folder / "cam.mp4").exists()


def test_worker_reaches_its_presentation_stage_after_its_data(cache_dir, tmp_path):
    # Its grids and renders are what a newer job's data goes before.
    folder = _recording_folder(tmp_path)
    jd, result = _run_worker("w2", folder, "--no-transfer")
    assert result.exit_code == 0, result.output
    s = pj.read_status(jd)
    assert s.state == "done" and s.stage == "presentation"


def test_worker_failure_marks_failed(cache_dir, tmp_path, monkeypatch):
    folder = _recording_folder(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("ffmpeg blew up")

    monkeypatch.setattr("octacam.process.transcode_file", boom)
    jd, result = _run_worker("w2", folder, "--no-grid", "--no-transfer")
    assert result.exit_code != 0
    s = pj.read_status(jd)
    assert s.state == "failed" and s.error


def test_worker_interrupt_marks_cancelled(cache_dir, tmp_path, monkeypatch):
    folder = _recording_folder(tmp_path)

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr("octacam.process.transcode_file", interrupt)
    jd, result = _run_worker("w3", folder, "--no-grid", "--no-transfer")
    assert result.exit_code == 130
    s = pj.read_status(jd)
    assert s.state == "cancelled"


# --------------------------------------------------------------- attach


def test_attach_replays_finished_job(cache_dir, capsys):
    from rich.console import Console

    jd = pj.job_dir("done1")
    jd.mkdir(parents=True)
    pj.write_status(jd, _job("done1", state="done"))
    pj._log_path(jd).write_text("transcoding cam0.mkv\nfinished\n")
    rc = pj.attach(_job("done1", state="done"), Console())
    out = capsys.readouterr().out
    assert rc == 0
    assert "transcoding cam0.mkv" in out  # replayed log
    assert "finished" in out


def test_attach_ctrl_c_detaches_without_cancel(cache_dir, monkeypatch, capsys):
    from rich.console import Console

    jd = pj.job_dir("run")
    jd.mkdir(parents=True)
    pj.write_status(jd, _job("run", state="running", pid=1))
    pj._log_path(jd).write_text("working\N{HORIZONTAL ELLIPSIS}\n")
    monkeypatch.setattr(pj, "is_live", lambda d: True)  # keep the follow loop going

    def raise_ki(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(pj.time, "sleep", raise_ki)  # Ctrl-C on the first poll
    rc = pj.attach(_job("run", state="running", pid=1), Console())
    out = capsys.readouterr().out
    assert rc == 0
    assert "Detached from job" in out  # detached, not cancelled
    assert pj.read_status(jd).state == "running"  # job untouched


def test_attach_dead_running_job_reports_failed_no_hang(cache_dir, capsys):
    from rich.console import Console

    jd = pj.job_dir("dead")
    jd.mkdir(parents=True)
    pj.write_status(jd, _job("dead", state="running", pid=999999))
    # No live lock -> reconciled to failed -> attach prints outcome and returns.
    rc = pj.attach(_job("dead", state="running", pid=999999), Console())
    # Non-zero: the job failed. attach used to return 0 unconditionally, so
    # `octacam jobs attach X && deploy` ran the next command on a failure.
    assert rc == 1
    assert "failed" in capsys.readouterr().out.lower()


# --------------------------------------------------------------- entrypoint


def test_python_dash_m_octacam_runs():
    r = subprocess.run(
        [sys.executable, "-m", "octacam", "--version"],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0
    assert r.stdout.strip()  # prints a version


# --- a worker that cannot take its lock must not run "unmarked" -------------- #


def test_worker_start_refuses_when_the_lock_cannot_be_taken(cache_dir, monkeypatch):
    """An unmanageable job is worse than no job.

    Every liveness check keys off job.lock -- is_live(), _reconcile(),
    resolve_job(require_live=True), _is_finished(). A worker that ran without it
    was invisible to all of them at once: `jobs list` reported it FAILED while
    ffmpeg burned CPU, pause/resume/cancel all refused it (leaving `kill` as the
    only way to stop it), and _is_finished() read True, so
    `octacam cache clear --all` rmtree'd the directory it was still writing into.
    """
    jd = pj.jobs_dir() / "20260101T000000-1"
    jd.mkdir(parents=True)

    def _boom(*a, **kw):
        raise OSError("flock unsupported on this filesystem")

    monkeypatch.setattr(pj.fcntl, "flock", _boom)
    with pytest.raises(pj.JobLockError):
        pj.worker_start(jd)


def test_worker_start_records_the_failure_for_jobs_list(cache_dir, monkeypatch):
    """The refusal is written to status.json, so `octacam jobs list` explains it
    instead of showing a bare 'worker exited without finishing'.
    """
    jd = pj.jobs_dir() / "20260101T000000-2"
    jd.mkdir(parents=True)
    monkeypatch.setattr(
        pj.fcntl, "flock", lambda *a, **kw: (_ for _ in ()).throw(OSError("nope"))
    )
    with pytest.raises(pj.JobLockError):
        pj.worker_start(jd)

    status = pj.read_status(jd)
    assert status is not None
    assert status.state == pj.FAILED
    assert "job lock" in (status.error or "")


def test_worker_start_succeeds_normally(cache_dir):
    """The happy path still marks the job running and holds the lock."""
    jd = pj.jobs_dir() / "20260101T000000-3"
    jd.mkdir(parents=True)
    worker = pj.worker_start(jd)
    try:
        assert pj.read_status(jd).state == pj.RUNNING
        assert pj.is_live(jd)
    finally:
        worker._release()


@pytest.mark.parametrize(
    ("raised", "state", "exit_code", "error"),
    [
        (None, pj.DONE, 0, None),
        (KeyboardInterrupt(), pj.CANCELLED, 130, None),
        (
            SystemExit("2 file(s) failed to transcode"),
            pj.FAILED,
            1,
            "2 file(s) failed to transcode",
        ),
        (SystemExit(3), pj.FAILED, 1, "process failed"),
        (RuntimeError("boom"), pj.FAILED, 1, "RuntimeError('boom')"),
    ],
    ids=["done", "ctrl-c", "exit-message", "exit-code", "exception"],
)
def test_worker_records_how_the_run_ended(cache_dir, raised, state, exit_code, error):
    jd = pj.jobs_dir() / "20260101T000000-4"
    jd.mkdir(parents=True)
    pj.pause(_job(jd.name))
    with (
        pytest.raises(type(raised)) if raised else contextlib.nullcontext(),
        pj.worker(jd) as reporter,
    ):
        assert isinstance(reporter, pj.JobReporter)
        assert pj.is_live(jd)
        if raised:
            raise raised
    status = pj.read_status(jd)
    assert (status.state, status.exit_code, status.error) == (state, exit_code, error)
    assert not pj.is_live(jd)  # the lock is released
    assert not pj.is_manually_paused(jd)


def test_worker_without_a_job_reports_nowhere(cache_dir):
    with pj.worker(None) as reporter:
        assert type(reporter) is pj.NullReporter
        assert not reporter.manually_paused()
        assert reporter.transcode_progress(1, 1) is None
    assert pj.list_jobs() == []


def test_age_survives_a_naive_timestamp():
    """One odd `started` must not take out the whole `octacam jobs list` table.

    `datetime.now().astimezone()` is aware; a status.json from an older octacam
    (or a hand-edited one) can hold a naive stamp, and aware - naive raises
    TypeError -- from a line that sat *outside* the guard, so every job's row died
    with it, not just the odd one.
    """
    assert pj._age("2026-09-18T10:00:00") != "-"
    assert pj._age("2026-09-18T10:00:00+02:00") != "-"
    assert pj._age("not-a-date") == "-"
    assert pj._age("") == "-"


def test_attach_exit_code_reflects_the_job_outcome():
    """`octacam jobs attach` used to exit 0 for a failed job, so a script could
    not tell (`octacam jobs attach X && deploy` ran on a failure).
    """
    assert pj._attach_exit_code(_job(state=pj.DONE)) == 0
    assert pj._attach_exit_code(_job(state=pj.FAILED)) == 1
    assert pj._attach_exit_code(_job(state=pj.FAILED, exit_code=3)) == 3
    # A reconciled "worker vanished" carries -1, and a signalled child a negative
    # signal number; neither is a usable exit status (sys.exit(-1) surfaces as 255).
    assert pj._attach_exit_code(_job(state=pj.FAILED, exit_code=-1)) == 1
    assert pj._attach_exit_code(_job(state=pj.FAILED, exit_code=999)) == 1
    assert pj._attach_exit_code(_job(state=pj.CANCELLED)) == 1
    # Still running: the viewer detached (Ctrl-C), which says nothing about the job.
    assert pj._attach_exit_code(_job(state=pj.RUNNING)) == 0


# ---------------------------------------------- GUI background-processing notice


def test_reporter_tracks_item_progress_for_an_eta(cache_dir):
    import datetime
    from types import SimpleNamespace

    jd = pj.job_dir("j-eta")
    status = _job("j-eta", state="running")
    reporter = pj.JobReporter(jd, status)
    reporter.begin_phase("grid", 4)
    reporter.item_started(2, 4, "/data/Fly1/002")
    assert status.item_started and status.item_percent is None
    assert pj.item_eta_s(status) is None  # no progress reported yet

    reporter.transcode_progress(2, 4)(SimpleNamespace(frame=250, total_frames=1000))
    assert status.item_percent == 25.0
    started = datetime.datetime.fromisoformat(status.item_started).timestamp()
    # 25 % in 10 min -> 30 min left.
    assert pj.item_eta_s(status, now=started + 600) == pytest.approx(1800)

    notice = pj.notice_dict(status)
    assert (notice["phase"], notice["current_file"]) == ("grid", "Fly1/002")
    assert (notice["files_done"], notice["files_total"]) == (0, 4)
    reporter.item_done()
    reporter.item_started(3, 4, "/data/Fly1/003")  # a new item: no ETA yet
    assert status.item_percent is None and pj.item_eta_s(status) is None


def test_item_eta_needs_some_progress():
    status = _job("j", item_started="2026-10-15T10:00:00+02:00", item_percent=1.0)
    assert pj.item_eta_s(status) is None
    status.item_percent = 100.0
    assert pj.item_eta_s(status) is None


def test_worker_records_every_warning_the_run_logs(cache_dir, caplog):
    # Explicit over implicit: anything sketchy a detached run logs is counted
    # in status.json (for `jobs list` and the GUI), not just left in log.txt.
    import logging

    caplog.set_level(logging.INFO, logger="octacam")
    jd = pj.job_dir("j-warn")
    pj.write_status(jd, _job("j-warn"))
    octacam_log = logging.getLogger("octacam")
    with pj.worker(jd):
        octacam_log.info("all fine")
        octacam_log.warning("ThorSync recording SyncData167 stopped at its limit")
        octacam_log.error("transfer: failed copying X")
    status = pj.read_status(jd)
    assert status.state == pj.DONE
    assert status.warning_count == 2
    assert status.warnings[0].startswith("WARNING: ThorSync recording SyncData167")
    assert "Finished with 2 warning(s)/error(s)" in caplog.text
    octacam_log.warning("after the run: not captured")
    assert pj.read_status(jd).warning_count == 2
    assert pj.notice_dict(pj.read_status(jd))["warning_count"] == 2
