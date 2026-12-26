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
    process, terminal = gui(duration=4)
    os.close(terminal)
    process.send_signal(signal.SIGHUP)  # what the kernel sends a terminal's session
    began = time.monotonic()
    process.wait(timeout=30)
    assert time.monotonic() - began > 1
    summary = _summary(tmp_path)
    assert summary["completed"] is True
    assert summary["cameras"][0]["frames"] == 120
