"""The triggerbox plugin against a simulated board on a pseudo-terminal: a real port
that can be shared, pulled out and plugged in again.
"""

import os
import pty
import select
import threading
import tty
from types import SimpleNamespace

import pytest
from helpers import becomes_true, wait_until

from octacam import serial_ports
from octacam.plugins.flywheel import FlywheelPlugin
from octacam.plugins.triggerbox.plugin import TriggerboxPlugin
from octacam.plugins.triggerbox.protocol import BANNER, PROTOCOL_VERSION


class PtyBoard:
    """Answers identify, arm and cancel as the firmware does, and lists in `log` what
    it was sent: "identify", "arm <fps> <duration ms>", "cancel".
    """

    def __init__(self, build: str = "00000000"):
        self._master, self._slave = pty.openpty()
        tty.setraw(self._slave)
        self.device = os.ttyname(self._slave)
        self.build = build
        self.version: int | None = PROTOCOL_VERSION
        self.reject = ""  # answers every arm, if set
        self.log: list[str] = []
        self.running = False
        self._unplugged = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        data = b""
        while not self._unplugged.is_set():
            if select.select([self._master], [], [], 0.02)[0]:
                data = self._parse(data + os.read(self._master, 512))

    def _parse(self, data: bytes) -> bytes:
        while data:
            if data[:1] == b"?":
                self._answer("identify", f"{BANNER} {self.version} {self.build}")
                data = data[1:]
            elif data[:1] == b"\xca":
                self.running = False
                self._answer("cancel", "C")
                data = data[1:]
            else:
                size = 5 + int.from_bytes(data[2:4], "little")
                if len(data) < 4 or len(data) < size:
                    break
                fps = int.from_bytes(data[4:6], "little")
                duration_ms = int.from_bytes(data[6:10], "little")
                self.running = not self.reject
                self._answer(f"arm {fps} {duration_ms}", self.reject or "R")
                data = data[size:]
        return data

    def _answer(self, command: str, reply: str) -> None:
        self.log.append(command)
        os.write(self._master, f"{reply}\n".encode())

    def unplug(self) -> None:
        if not self._unplugged.is_set():
            self._unplugged.set()
            self._thread.join()
            os.close(self._slave)
            os.close(self._master)


@pytest.fixture
def board():
    board = PtyBoard()
    yield board
    board.unplug()


@pytest.fixture
def plugin(board):
    plugin = TriggerboxPlugin(device=board.device)
    plugin.setup()
    yield plugin
    plugin.teardown()


def test_a_board_in_use_is_left_alone(board, plugin):
    plugin.on_recording_start({"fps": 80, "duration_ms": 600_000})
    sent = list(board.log)

    second = TriggerboxPlugin(device=board.device)
    error = second._open()
    second.teardown()

    assert error is not None
    assert "running octacam session" in error
    assert serial_ports.probe_identity(board.device, timeout=0.1).busy
    assert not becomes_true(lambda: board.log != sent, timeout=0.2)
    assert board.running
    # The session itself may reopen its own port.
    assert plugin._open() is None


def test_an_unplugged_board_is_reported(board, plugin):
    pushed = []
    plugin.broadcast = lambda topic, payload: pushed.append(payload)

    board.unplug()

    wait_until(lambda: pushed)
    assert pushed[-1]["ready"] is False
    assert f"the board on {board.device} disconnected" in pushed[-1]["error"]


def test_a_board_without_a_state_topic_reports_to_the_event_list(board):
    events = []
    plugin = FlywheelPlugin(device=board.device)
    plugin.controller = SimpleNamespace(event=lambda *event: events.append(event))
    plugin._link.open(board.device, 115200)

    board.unplug()

    wait_until(lambda: events)
    level, message = events[0]
    assert level == "error"
    assert message.startswith("flywheel: the board on")
    plugin.teardown()


def test_a_reconnected_board_runs_the_preview_again(board, plugin):
    plugin.on_preview_start({"fps": 50})
    wait_until(lambda: board.log == ["identify", "arm 50 0"])

    board.unplug()
    wait_until(lambda: not plugin.is_ready())
    replugged = PtyBoard()
    plugin.configured_device = replugged.device
    assert plugin._open() is None
    assert replugged.log == ["identify", "arm 50 0"]

    # A recording's train is never touched.
    plugin.on_recording_start({"fps": 50, "duration_ms": 60_000})
    sent = list(replugged.log)
    assert plugin._open() is None
    assert replugged.log == [*sent, "identify"]
    plugin.teardown()
    replugged.unplug()


def test_a_board_is_flashed_during_its_preview_but_not_during_a_take(board, plugin):
    plugin.controller = SimpleNamespace(
        starting=False, recording_active=False, camera_system=[]
    )
    plugin.on_preview_start({"fps": 50})
    assert plugin.link_status()["busy"] is False

    assert plugin.flash_firmware().ok
    assert board.log == ["identify", "arm 50 0", "cancel", "identify", "arm 50 0"]
    assert plugin.board_state == "running"

    plugin.controller.recording_active = True
    assert plugin.link_status()["busy"] is True
    assert not plugin.flash_firmware().ok
    assert board.running


def test_a_flash_that_waited_for_the_port_leaves_a_new_take_alone(board, plugin):
    plugin.controller = SimpleNamespace(
        starting=False, recording_active=False, camera_system=[]
    )
    results = []
    flash = threading.Thread(target=lambda: results.append(plugin.flash_firmware()))
    asked = []
    real = plugin.busy_reason
    plugin.busy_reason = lambda: asked.append(1) or real()
    with plugin.port_lock:  # a reconnect holds it
        flash.start()
        wait_until(lambda: asked)
        plugin.controller.recording_active = True
    flash.join(10)
    assert not results[0].ok and "recording is active" in results[0].message
    assert board.log == ["identify"]


@pytest.mark.parametrize("pulse_us", [500, 0], ids=["set", "the firmware's"])
def test_an_exposure_that_does_not_fit_the_pulses_is_told_once_per_change(
    plugin, pulse_us
):
    told = []
    exposures = {"left": 5000.0, "right": 5000.0, "blind": None}
    plugin.controller = SimpleNamespace(
        starting=False,
        recording_active=False,
        event=lambda level, message: told.append((level, message)),
        camera_system=[
            SimpleNamespace(name=n, trigger_window_us=lambda n=n: (0.0, exposures[n]))
            for n in exposures
        ],
    )
    spec = {"fps": 80, "cameras": [{"pin": "D13", "pulse_us": pulse_us}]}
    plugin.on_preview_start(spec)
    assert not told

    exposures.update(left=400.0, right=20_000.0)
    plugin.on_preview_start(spec)
    plugin.on_preview_start(spec)
    assert [level for level, _message in told] == ["warning", "warning"]
    assert "is not shorter than left's exposure (400" in told[0][1]
    assert "right's exposure (20000" in told[1][1]
    assert "it will miss pulses" in told[1][1]


@pytest.mark.parametrize(
    ("freq_hz", "pulse_us", "told"),
    [(10, 5000, None), (10, 100_000, "stays on"), (0, 5000, "no light")],
)
def test_a_pulse_train_that_does_not_blink_is_told(
    plugin, caplog, freq_hz, pulse_us, told
):
    light = {"channel": 3, "mode": "pulse_train", "freq_hz": freq_hz}
    plugin.on_preview_start({"fps": 80, "lights": [{**light, "pulse_us": pulse_us}]})
    warnings = [m for m in caplog.messages if "the pulse train on D7" in m]
    assert len(warnings) == (told is not None)
    assert not told or told in warnings[0]
