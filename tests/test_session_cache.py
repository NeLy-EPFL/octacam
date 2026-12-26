"""The recording-session cache backing `octacam process --last/--last session/--all`."""

import datetime
import os
import threading

from helpers import wait_until

from octacam import session_cache
from octacam.cli._common import warn_of_interrupted_takes
from octacam.recording_format import hold_summary, write_summary


def _make(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def test_cache_dir_honors_override(cache_dir):
    assert session_cache.cache_dir() == cache_dir


def test_xdg_cache_home_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTACAM_CACHE_DIR", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert session_cache.cache_dir() == tmp_path / "xdg" / "octacam"


def test_record_and_last_folder(cache_dir, tmp_path):
    a, b = _make(tmp_path, "a"), _make(tmp_path, "b")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(b, "s1")
    assert session_cache.last_folder() == b.resolve()


def test_last_folder_is_the_newest_finished_take(cache_dir, tmp_path):
    # A take is noted at its start: `process --last` then still means the one before.
    a, b = _make(tmp_path, "a"), _make(tmp_path, "b")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(b, "s1")
    write_summary(b, {"provisional": True})
    lock = hold_summary(b)
    assert session_cache.last_folder() == a.resolve()
    lock.close()
    assert session_cache.last_folder() == b.resolve()


def test_an_interrupted_take_is_named_at_the_next_start(cache_dir, tmp_path, caplog):
    dead, live, done = (_make(tmp_path, n) for n in ("dead", "live", "done"))
    for folder in (dead, live, done):
        (folder / "cam0.mkv").write_bytes(b"x")
        write_summary(folder, {"provisional": folder != done})
        session_cache.record_recording(folder, "s1")
    lock = hold_summary(live)
    warn_of_interrupted_takes()
    (message,) = caplog.messages
    assert f"octacam process {dead.resolve()}" in message
    lock.close()
    caplog.clear()
    (dead / "cam0.mp4").write_bytes(b"x")
    (live / "cam0.mp4").write_bytes(b"x")
    warn_of_interrupted_takes()
    assert not caplog.messages


def test_a_recording_leaves_the_list_untranscoded_with_a_warning(
    cache_dir, tmp_path, caplog, monkeypatch
):
    waiting, done, new = (_make(tmp_path, n) for n in ("waiting", "done", "new"))
    for folder in (waiting, done):
        (folder / "cam0.mkv").write_bytes(b"x")
        session_cache.record_recording(folder, "s1")
    (done / "cam0.mp4").write_bytes(b"x")
    later = session_cache._now() + datetime.timedelta(days=31)
    threads = threading.active_count()
    monkeypatch.setattr(session_cache, "_now", lambda: later)
    session_cache.record_recording(new, "s2")
    assert session_cache.all_folders() == [new.resolve()]
    wait_until(lambda: caplog.messages)
    wait_until(lambda: threading.active_count() == threads)
    (message,) = caplog.messages
    assert str(waiting.resolve()) in message


def test_last_folder_none_when_empty(cache_dir):
    assert session_cache.last_folder() is None


def test_last_folder_skips_deleted(cache_dir, tmp_path):
    a, b = _make(tmp_path, "a"), _make(tmp_path, "b")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(b, "s1")
    b.rmdir()  # the most recent folder is gone -> fall back to the previous one
    assert session_cache.last_folder() == a.resolve()


def test_session_folders_groups_and_orders(cache_dir, tmp_path):
    a, b, c = (_make(tmp_path, n) for n in "abc")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(b, "s2")
    session_cache.record_recording(c, "s2")
    # No id -> the most recent session (s2), in record order.
    assert session_cache.session_folders() == [b.resolve(), c.resolve()]
    # Explicit id selects that session.
    assert session_cache.session_folders("s1") == [a.resolve()]


def test_session_folders_skips_deleted(cache_dir, tmp_path):
    a, b = _make(tmp_path, "a"), _make(tmp_path, "b")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(b, "s1")
    a.rmdir()
    assert session_cache.session_folders("s1") == [b.resolve()]


def test_session_folders_empty_for_unknown(cache_dir, tmp_path):
    session_cache.record_recording(_make(tmp_path, "a"), "s1")
    assert session_cache.session_folders("nope") == []


def test_all_folders_spans_sessions_in_record_order(cache_dir, tmp_path):
    a, b, c = (_make(tmp_path, n) for n in "abc")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(b, "s2")
    session_cache.record_recording(c, "s2")
    assert session_cache.all_folders() == [a.resolve(), b.resolve(), c.resolve()]


def test_all_folders_empty_when_no_cache(cache_dir):
    assert session_cache.all_folders() == []


def test_all_folders_skips_deleted_and_dedups(cache_dir, tmp_path):
    a, b = _make(tmp_path, "a"), _make(tmp_path, "b")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(a, "s1")  # noted at its start and its end
    assert session_cache.recordings_count() == 1
    session_cache.record_recording(b, "s2")
    b.rmdir()  # gone since recording -> dropped
    assert session_cache.all_folders() == [a.resolve()]


def test_dedup_same_folder_recorded_twice(cache_dir, tmp_path):
    # Aborting reuses the same save dir (no increment), so the folder can appear
    # twice; queries must collapse it to one.
    a = _make(tmp_path, "a")
    session_cache.record_recording(a, "s1")
    session_cache.record_recording(a, "s1")
    assert session_cache.session_folders("s1") == [a.resolve()]


def test_retention_prunes_old_entries(cache_dir, tmp_path, monkeypatch):
    old = _make(tmp_path, "old")
    fresh = _make(tmp_path, "fresh")
    # Stamp the first write 60 days in the past, then a normal write today.
    real_now = session_cache._now()
    monkeypatch.setattr(
        session_cache, "_now", lambda: real_now - datetime.timedelta(days=60)
    )
    session_cache.record_recording(old, "s_old")
    monkeypatch.setattr(session_cache, "_now", lambda: real_now)
    session_cache.record_recording(fresh, "s_new")

    entries = session_cache._read_entries()
    assert [e["session"] for e in entries] == ["s_new"]  # the 60-day-old one pruned
    assert session_cache.last_folder() == fresh.resolve()


def test_an_old_folder_on_a_dead_share_does_not_hold_up_a_take(
    cache_dir, tmp_path, monkeypatch, caplog
):
    # Every Start notes the new take here, with the cameras waiting.
    real_now = session_cache._now()
    then = real_now - datetime.timedelta(days=60)
    monkeypatch.setattr(session_cache, "_now", lambda: then)
    session_cache.record_recording(_make(tmp_path, "old"), "s_old")
    monkeypatch.setattr(session_cache, "_now", lambda: real_now)
    share_answers = threading.Event()

    def untranscoded(_folder):
        assert share_answers.wait(20)
        return True

    monkeypatch.setattr(session_cache.recording_format, "untranscoded", untranscoded)
    session_cache.record_recording(_make(tmp_path, "new"), "s_new")
    assert "is not transcoded yet" not in caplog.text
    share_answers.set()
    wait_until(lambda: "is not transcoded yet" in caplog.text)


def test_corrupt_lines_are_skipped(cache_dir, tmp_path):
    a = _make(tmp_path, "a")
    session_cache.record_recording(a, "s1")
    # A half-written/garbage trailing line (e.g. from a crash) must not break reads.
    with open(session_cache._cache_file(), "a") as handle:
        handle.write("{not json\n")
    assert session_cache.last_folder() == a.resolve()


def test_new_session_id_is_unique_ish(cache_dir):
    assert session_cache.new_session_id() != ""


# --------------------------------------------------- transcode-activity markers


def test_transcode_running_zero_when_idle(cache_dir):
    assert session_cache.transcode_running() == 0


def test_transcode_running_detects_active_marker(cache_dir):
    assert session_cache.transcode_running() == 0
    with session_cache.mark_transcode_active("2 file(s)"):
        # A second descriptor on the same flock'd marker cannot acquire it, so
        # the run is detected as live.
        assert session_cache.transcode_running() == 1
    # The marker is released and removed on exit.
    assert session_cache.transcode_running() == 0


def test_transcode_running_ignores_and_cleans_stale_marker(cache_dir):
    directory = session_cache._transcode_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stale = directory / "999999-dead.lock"  # nobody holds its flock
    stale.write_text("999999 crashed\n")
    old = session_cache._now().timestamp() - 3600
    os.utime(stale, (old, old))
    assert session_cache.transcode_running() == 0  # not counted as live
    assert not stale.exists()  # and swept away once clearly stale


def test_transcode_running_keeps_fresh_unlocked_marker(cache_dir):
    # A just-created, not-yet-locked marker (mid-publish) must not be deleted.
    directory = session_cache._transcode_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fresh = directory / "12345-publishing.lock"
    fresh.write_text("12345\n")
    assert session_cache.transcode_running() == 0
    assert fresh.exists()


def test_capture_active_zero_when_idle(cache_dir):
    assert session_cache.capture_active() is False


def test_capture_active_detects_marker(cache_dir):
    assert session_cache.capture_active() is False
    with session_cache.mark_capture_active("gui session"):
        assert session_cache.capture_active() is True
        # The two marker namespaces are independent: a capture marker is not a
        # transcode marker and vice-versa.
        assert session_cache.transcode_running() == 0
    assert session_cache.capture_active() is False


def test_capture_marker_independent_of_transcode_marker(cache_dir):
    with session_cache.mark_transcode_active("1 file(s)"):
        assert session_cache.transcode_running() == 1
        assert session_cache.capture_active() is False


def test_capture_active_ignores_and_cleans_stale_marker(cache_dir):
    directory = session_cache._capture_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stale = directory / "999999-dead.lock"  # nobody holds its flock
    stale.write_text("999999 crashed\n")
    old = session_cache._now().timestamp() - 3600
    os.utime(stale, (old, old))
    assert session_cache.capture_active() is False  # not counted as live
    assert not stale.exists()  # and swept once clearly stale
