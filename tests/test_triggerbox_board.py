"""The triggerbox plugin against a simulated board on a pseudo-terminal: a real port
that can be shared, pulled out and plugged in again.
"""

import os
import pty
import select
import threading
import tty

import pytest
from helpers import becomes_true, wait_until

from octacam import serial_ports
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
                self._answer("identify", f"{BANNER} {PROTOCOL_VERSION} {self.build}")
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
                self.running = True
                self._answer(f"arm {fps} {duration_ms}", "R")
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


class Events:
    """A controller that keeps what the operator is told."""

    recording_active = False
    camera_system = ()

    def __init__(self):
        self.events: list[tuple[str, str]] = []

    def event(self, level: str, message: str) -> None:
        self.events.append((level, message))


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
    plugin.controller = controller = Events()
    pushed = []
    plugin.broadcast = lambda topic, payload: pushed.append(payload)

    board.unplug()

    wait_until(lambda: controller.events and pushed)
    level, message = controller.events[0]
    assert level == "error"
    assert f"the board on {board.device} disconnected" in message
    assert pushed[-1]["ready"] is False
    assert pushed[-1]["error"]
