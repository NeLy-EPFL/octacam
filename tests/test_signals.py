"""A `kill` and a closed terminal end octacam through its teardown, take included."""

import glob
import json
import os
import pty
import signal
import subprocess
import sys
import time
import urllib.request

import pytest
from helpers import wait_until

from octacam.cli._common import pick_port
from octacam.cli._signals import stop_after_hangup
from octacam.recording_format import is_provisional

RIG = """backend = "fake"
[record]
directory = "{data}"
relative_directory = "take"
fps = 30
duration = {duration}
save_method = "raw"
trigger_source = "software"
[[cameras]]
serial_number = "FAKE-0"
"""


@pytest.fixture
def gui(tmp_path, monkeypatch):
    """Start `octacam gui` on a terminal of its own with a take running; returns the
    process and the terminal.
    """
    monkeypatch.setenv("OCTACAM_FAKE_CAMERAS", "FAKE-0")
    started = []

    def start(duration):
        (tmp_path / "rig").mkdir()
        (tmp_path / "rig" / "octacam_config.toml").write_text(
            RIG.format(data=tmp_path / "data", duration=duration)
        )
        port = pick_port("127.0.0.1", None, 18700)
        terminal, child_side = pty.openpty()
        argv = [sys.executable, "-m", "octacam", "gui", str(tmp_path / "rig")]
        process = subprocess.Popen(
            [*argv, "--no-browser", "--port", str(port)],
            stdin=child_side,
            stdout=child_side,
            stderr=child_side,
            start_new_session=True,
        )
        os.close(child_side)
        started.append(process)
        url = f"http://127.0.0.1:{port}/api"

        def state():
            try:
                with urllib.request.urlopen(f"{url}/state", timeout=5) as answer:
                    return json.load(answer)
            except OSError:
                return {}

        wait_until(lambda: state().get("ready"), timeout=30, interval=0.1)
        request = urllib.request.Request(
            f"{url}/recording/start",
            data=b"{}",
            headers={"content-type": "application/json"},
        )
        urllib.request.urlopen(request, timeout=10).close()
        wait_until(lambda: state()["cameras"][0]["frames"] > 10, 20, 0.1)
        return process, terminal

    yield start
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait()


def _summary(tmp_path):
    (path,) = glob.glob(str(tmp_path / "data/*/octacam_recording/*summary.json"))
    with open(path) as handle:
        return json.load(handle)


def test_kill_ends_the_take_and_writes_its_summary(gui, tmp_path):
    process, _terminal = gui(duration=60)
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=20)
    summary = _summary(tmp_path)
    assert summary["cameras"][0]["frames"] > 10
    assert summary["completed"] is False


def test_a_closed_terminal_lets_the_take_run_to_its_end(gui, tmp_path):
    recorded = tmp_path / "data" / "take"
    recorded.mkdir(parents=True)
    (recorded / "FAKE-0.raw").write_bytes(b"")
    process, terminal = gui(duration=4)
    os.close(terminal)
    process.send_signal(signal.SIGHUP)  # what the kernel sends a terminal's session
    began = time.monotonic()
    process.wait(timeout=30)
    assert time.monotonic() - began > 1
    summary = _summary(tmp_path)
    assert summary["completed"] is True
    assert summary["cameras"][0]["frames"] == 120
    # The launch moved on from the folder that holds a take.
    assert (tmp_path / "data" / "take_002" / "octacam_recording").exists()


@pytest.fixture
def record(tmp_path, monkeypatch):
    """Start `octacam record` without a terminal; returns once it says `until`."""
    monkeypatch.setenv("OCTACAM_FAKE_CAMERAS", "FAKE-0")
    started = []

    def start(until, **changes):
        rig = RIG.format(data=tmp_path / "data", duration=60)
        for old, new in changes.items():
            rig = rig.replace(f'"{old}"', f'"{new}"')
        (tmp_path / "octacam_config.toml").write_text(rig)
        log = tmp_path / "log"
        with open(log, "w") as out:
            process = subprocess.Popen(
                [sys.executable, "-m", "octacam", "record", str(tmp_path)],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                start_new_session=True,
            )
        started.append(process)
        wait_until(lambda: until in log.read_text(), timeout=30, interval=0.05)
        return process

    yield start
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_more_signals_do_not_cut_the_end_of_a_headless_take(record, tmp_path):
    process = record(until="Recording (recording)")
    for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGTERM, signal.SIGINT):
        process.send_signal(number)
        time.sleep(0.02)
    process.wait(timeout=20)
    summary = _summary(tmp_path)
    assert not is_provisional(summary)
    assert summary["cameras"][0]["frames"] > 0


def test_a_take_that_waits_for_its_trigger_ends_with_the_terminal(record):
    process = record(until="Waiting for the external trigger", software="external")
    process.send_signal(signal.SIGHUP)
    process.wait(timeout=20)


@pytest.mark.parametrize("killed", [False, True])
def test_a_take_without_its_terminal_runs_on_until_a_kill(
    tmp_path, monkeypatch, killed
):
    # On the closed terminal the progress bar fails with an OSError.
    monkeypatch.setenv("OCTACAM_FAKE_CAMERAS", "FAKE-0")
    monkeypatch.setenv("TERM", "xterm")  # rich draws no bar on a dumb one
    rig = RIG.format(data=tmp_path / "data", duration=60 if killed else 3)
    (tmp_path / "octacam_config.toml").write_text(rig)
    terminal, child_side = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "octacam", "record", str(tmp_path)],
        stdin=child_side,
        stdout=child_side,
        stderr=child_side,
        start_new_session=True,
    )
    os.close(child_side)
    try:
        shown = b""
        while b" frames" not in shown:
            shown += os.read(terminal, 4096)
        os.close(terminal)
        process.send_signal(signal.SIGHUP)  # as the kernel does
        if killed:
            time.sleep(1)  # the bar has drawn on the closed terminal
            process.terminate()
        process.wait(timeout=20)
    finally:
        process.kill()
        process.wait()
    summary = _summary(tmp_path)
    assert not is_provisional(summary)
    assert summary["completed"] is not killed
    if not killed:
        assert summary["cameras"][0]["frames"] == 90


def test_a_reader_of_the_log_that_goes_away_does_not_end_the_take(
    tmp_path, monkeypatch
):
    # `octacam record ... 2>&1 | tee log`: with colors forced the log goes through
    # rich, which exits on a broken pipe.
    monkeypatch.setenv("OCTACAM_FAKE_CAMERAS", "FAKE-0")
    monkeypatch.setenv("FORCE_COLOR", "1")
    rig = RIG.format(data=tmp_path / "data", duration=3)
    (tmp_path / "octacam_config.toml").write_text(rig)
    process = subprocess.Popen(
        [sys.executable, "-m", "octacam", "record", str(tmp_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert process.stderr is not None
        assert any(b"frames captured" in line for line in process.stderr)
        process.stderr.close()
        process.wait(timeout=30)
    finally:
        process.kill()
    summary = _summary(tmp_path)
    assert summary["completed"] is True
    assert summary["cameras"][0]["frames"] == 90


TEARDOWN = """
import signal, sys, time
from octacam.cli._signals import hold_signals, stop_on_signals
stop_on_signals()
try:
    print("running", flush=True)
    time.sleep(30)
finally:
    hold_signals()
    print("tearing down", flush=True)
    time.sleep(float(sys.argv[1]))
    print("board off", flush=True)
"""


@pytest.mark.parametrize(
    ("teardown_s", "signals", "finished"), [(0.6, 3, True), (30, 6, False)]
)
def test_a_teardown_ends_unless_it_is_given_up(teardown_s, signals, finished):
    process = subprocess.Popen(
        [sys.executable, "-c", TEARDOWN, str(teardown_s)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == "running\n"
    for _ in range(signals):
        process.send_signal(signal.SIGTERM)
        time.sleep(0.1)
    rest = process.communicate(timeout=20)[0]
    assert ("board off" in rest) is finished


def test_under_nohup_a_closed_terminal_changes_nothing():
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        stop_after_hangup(lambda: False)
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)
