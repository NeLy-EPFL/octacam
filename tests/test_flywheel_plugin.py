"""Flywheel plugin: command wire format + plugin hooks."""

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from helpers import wait_until

from octacam.plugins.base import PluginManager
from octacam.plugins.flywheel import (
    COMMAND_FIELDS,
    JOG_DEFAULT_INTERVAL_US,
    JOG_MAX_INTERVAL_US,
    JOG_MIN_INTERVAL_US,
    Command,
    FlywheelLink,
    FlywheelPlugin,
    JogClock,
    _clamp_jog_interval_us,
)


class FakeLink(FlywheelLink):
    """The real link over no port: it records the commands written and answers
    identify with `banner`.
    """

    def __init__(self, is_open=True):
        super().__init__(lambda: None)
        self._open = is_open
        self._lock = threading.Lock()  # writes arrive from the jog clock thread
        self.written: list[bytes] = []
        self.banner: str | None = None

    @property
    def is_open(self) -> bool:
        return self._open

    def _write(self, data: bytes) -> bool:
        with self._lock:
            if not self._open:  # writes no-op once closed
                return False
            self.written.append(data)
            return True

    def open(self, device, baud) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def identify(self, timeout=0.5):
        self.identity = self.banner
        return self.banner

    def snapshot(self) -> list[bytes]:
        with self._lock:
            return list(self.written)


# ------------------------------------------------------------- wire format


def test_command_wire_format_matches_cpp_packed_struct():
    # Hand-computed little-endian layout of the packed C++ struct:
    # int16 n_steps, uint16 step_interval_us, uint16 rest_duration_ms,
    # uint8 n_repeats, uint8 init_wait_duration_s -> 8 bytes total.
    command = Command(
        n_steps=-4096,  # 0xF000
        step_interval_us=1465,  # 0x05B9
        rest_duration_ms=1000,  # 0x03E8
        n_repeats=3,
        init_wait_duration_s=10,
    )
    assert command.to_bytes() == b"\x00\xf0\xb9\x05\xe8\x03\x03\x0a"
    assert len(Command().to_bytes()) == 8


def test_single_step_commands():
    assert Command(n_steps=1).to_bytes() == b"\x01\x00\x00\x00\x00\x00\x00\x00"
    assert Command(n_steps=-1).to_bytes() == b"\xff\xff\x00\x00\x00\x00\x00\x00"
    assert Command(n_steps=0).to_bytes() == b"\x00" * 8


def test_command_parse():
    payload = dict.fromkeys(COMMAND_FIELDS, 1)
    assert Command.parse(payload) == Command(*([1] * 5))
    assert Command.parse({**payload, "n_repeats": 300}) is None  # > uint8
    assert Command.parse({**payload, "n_steps": "spin"}) is None
    assert Command.parse({"n_steps": 1}) is None  # fields missing


# --------------------------------------------------------- recording hooks


def test_on_first_frame_writes_armed_command():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    plugin.on_first_frame(
        {
            "n_steps": -4096,
            "step_interval_us": 1465,
            "rest_duration_ms": 1000,
            "n_repeats": 3,
            "init_wait_duration_s": 10,
        }
    )
    assert link.written == [b"\x00\xf0\xb9\x05\xe8\x03\x03\x0a"]


def test_on_first_frame_without_params_is_noop():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    plugin.on_first_frame(None)
    plugin.on_first_frame({})
    PluginManager([plugin]).on_first_frame({"other_plugin": {"n_steps": 1}})
    plugin.on_first_frame({"bogus": "field"})  # malformed -> skipped
    assert link.written == []


def test_on_first_frame_skips_out_of_range_command():
    # An out-of-range wire field is rejected up front, not left to raise
    # struct.error in write_command and silently drop the motion.
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    plugin.on_first_frame(
        {
            "n_steps": 40000,  # > int16 max
            "step_interval_us": 70000,  # > uint16 max
            "rest_duration_ms": 0,
            "n_repeats": 300,  # > uint8 max
            "init_wait_duration_s": 0,
        }
    )  # must not raise
    assert link.snapshot() == []  # invalid command dropped, nothing written


# --------------------------------------------------------- jog pulse clock


RELEASE = Command(n_steps=0).to_bytes()


def _start_jog(plugin, direction, interval_us=JOG_MIN_INTERVAL_US, client_id=1):
    return plugin.on_ws_message(
        {
            "type": "jog",
            "action": "start",
            "direction": direction,
            "interval_us": interval_us,
        },
        client_id,
    )


def _stop_jog(plugin, client_id=1):
    return plugin.on_ws_message({"type": "jog", "action": "stop"}, client_id)


def _released(link):
    """True once the clock has stopped and written its coil-release."""
    return wait_until(lambda: link.snapshot()[-1:] == [RELEASE])


# --- the configured loop command (config <-> snapshot) -----------------------


def _configured(**command):
    return FlywheelPlugin.from_options(
        {"device": "/dev/null", "command": command} if command else {}
    )


_RIG_COMMAND = {
    "n_steps": -2048,
    "step_interval_us": 1200,
    "rest_duration_ms": 500,
    "n_repeats": 5,
    "init_wait_duration_s": 2,
}


def test_configured_command_is_parsed_and_published_to_the_tab():
    plugin = _configured(**_RIG_COMMAND)
    assert plugin._command == Command(**_RIG_COMMAND)
    # The tab seeds its loop fields from this, so a rig's program is on screen.
    assert plugin.status()["command"] == _RIG_COMMAND
    # A rig that configures none leaves the tab's own defaults alone.
    assert "command" not in _configured().status()


def test_configured_command_tolerates_a_partial_or_bad_table():
    # Missing fields keep their defaults...
    assert _configured(n_steps=64)._command == Command(n_steps=64)
    # ...and an out-of-range or malformed one is ignored, not raised.
    assert _configured(n_steps=999_999)._command is None
    assert _configured(n_steps="spin")._command is None

    assert (
        FlywheelPlugin.from_options({"command": ["not", "a", "table"]})._command is None
    )


def test_snapshot_options_carry_the_armed_loop_command():
    plugin = _configured(**_RIG_COMMAND)
    # Armed with what the config says, or not armed at all: nothing to record.
    assert plugin.snapshot_options(dict(_RIG_COMMAND)) is None
    assert plugin.snapshot_options(None) is None
    # Edited in the tab: the snapshot carries what this recording actually ran.
    edited = {**_RIG_COMMAND, "n_repeats": 9}
    assert plugin.snapshot_options(edited) == {"command": edited}
    # A rig with no configured command records the armed one too.
    assert _configured().snapshot_options(edited) == {"command": edited}


def test_clamp_jog_interval():
    assert _clamp_jog_interval_us(JOG_MIN_INTERVAL_US - 1) == JOG_MIN_INTERVAL_US
    assert _clamp_jog_interval_us(JOG_MAX_INTERVAL_US + 1) == JOG_MAX_INTERVAL_US
    assert _clamp_jog_interval_us(2000) == 2000
    assert _clamp_jog_interval_us(None) == JOG_DEFAULT_INTERVAL_US
    assert _clamp_jog_interval_us("nope") == JOG_DEFAULT_INTERVAL_US


def test_jog_start_pulses_until_stop_then_releases():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    assert _start_jog(plugin, 1) is True
    time.sleep(0.03)  # let the backend clock emit several pulses
    assert _stop_jog(plugin) is True
    assert _released(link)  # coils released after the (async) stop

    writes = link.snapshot()
    assert len(writes) >= 2  # at least one pulse + the release
    assert writes[-1] == RELEASE
    # Every tick before the release is a single forward half-step.
    assert all(w == Command(n_steps=1).to_bytes() for w in writes[:-1])


def test_jog_direction_sign():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    _start_jog(plugin, -1)
    assert wait_until(lambda: link.snapshot()[:1] == [Command(n_steps=-1).to_bytes()])
    _stop_jog(plugin)


def test_jog_ignores_bad_direction():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    assert _start_jog(plugin, 7) is True  # handled, but not a valid direction
    time.sleep(0.02)
    assert link.snapshot() == []


def test_jog_noop_when_serial_closed():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink(is_open=False)
    assert _start_jog(plugin, 1) is True
    time.sleep(0.02)
    assert link.snapshot() == []


def test_jog_stopped_by_owner_ws_disconnect():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    _start_jog(plugin, 1, client_id=7)
    time.sleep(0.02)
    plugin.on_ws_disconnect(7)  # owner's socket dropped -> must stop the motor
    assert _released(link)
    n = len(link.snapshot())
    time.sleep(0.02)
    assert len(link.snapshot()) == n  # clock really stopped -- no further pulses


def test_jog_restart_switches_direction():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    _start_jog(plugin, 1)
    time.sleep(0.02)
    _start_jog(plugin, -1)  # re-press the other way without an explicit stop
    time.sleep(0.02)
    _stop_jog(plugin)
    assert _released(link)
    writes = link.snapshot()
    assert writes[0] == Command(n_steps=1).to_bytes()
    assert writes[-1] == RELEASE
    assert Command(n_steps=-1).to_bytes() in writes
    # The superseded forward thread must not have injected a stray release.
    assert writes.count(RELEASE) == 1


def test_jog_finally_release_is_atomic_with_start():
    # The generation compare and the coil release happen together under _lock,
    # so a concurrent start() cannot slip in between: block inside the release
    # write and check the lock is held.
    gate = threading.Event()
    in_release = threading.Event()

    def write(cmd):
        if cmd.to_bytes() == RELEASE:
            in_release.set()
            gate.wait(2.0)

    clock = JogClock(write=write)
    clock._generation = 1  # captured generation below is still current -> releases
    stop = threading.Event()
    stop.set()  # exit the pulse loop immediately, straight into the finally
    t = threading.Thread(target=lambda: clock._run(1, 0.001, stop, 1))
    t.start()
    try:
        assert in_release.wait(1.0)  # inside the locked release write
        # start() bumps the generation under _lock; while the release holds _lock
        # it must not be acquirable, proving the compare+release is atomic w.r.t. it.
        assert clock._lock.acquire(blocking=False) is False
    finally:
        gate.set()
    t.join(timeout=2.0)


def test_jog_superseded_thread_suppresses_release():
    # A thread whose captured generation is stale must not release coils a
    # newer jog owns.
    writes: list[bytes] = []
    clock = JogClock(write=lambda cmd: writes.append(cmd.to_bytes()))
    clock._generation = 2  # a newer jog has already taken over
    stop = threading.Event()
    stop.set()
    clock._run(1, 0.001, stop, generation=1)  # stale generation
    assert RELEASE not in writes


# ---- multi-client jog ownership (one shared motor, many browsers) ----


def test_jog_stop_ignored_from_non_owner():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    _start_jog(plugin, 1, client_id=1)  # operator A holds the button
    time.sleep(0.02)
    _stop_jog(plugin, client_id=2)  # operator B releases -> must NOT stop A
    time.sleep(0.02)
    assert RELEASE not in link.snapshot()  # still jogging
    _stop_jog(plugin, client_id=1)  # A releases -> stops
    assert _released(link)


def test_jog_other_client_disconnect_keeps_it_running():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    _start_jog(plugin, 1, client_id=1)
    time.sleep(0.02)
    plugin.on_ws_disconnect(2)  # an unrelated browser drops
    time.sleep(0.02)
    assert RELEASE not in link.snapshot()
    n = len(link.snapshot())
    assert wait_until(lambda: len(link.snapshot()) > n)  # A still being pulsed
    plugin.on_ws_disconnect(1)  # the owner drops -> stops
    assert _released(link)


def test_jog_takeover_by_second_client():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    _start_jog(plugin, 1, client_id=1)
    time.sleep(0.02)
    _start_jog(plugin, -1, client_id=2)  # B seizes the shared motor
    time.sleep(0.02)
    _stop_jog(plugin, client_id=1)  # A (no longer owner) releases -> ignored
    time.sleep(0.02)
    writes = link.snapshot()
    assert RELEASE not in writes  # B still jogging
    assert Command(n_steps=-1).to_bytes() in writes
    _stop_jog(plugin, client_id=2)  # the new owner releases
    assert _released(link)


def test_teardown_stops_jog_and_releases_before_close():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    _start_jog(plugin, 1, client_id=1)
    time.sleep(0.02)
    plugin.teardown()  # joins, flushes the release, then closes the link
    assert link.snapshot()[-1] == RELEASE  # release landed while still open
    assert not link.is_open


def test_jog_start_refused_while_closing():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink()
    plugin.teardown()  # marks the plugin closing (and closes the link)
    link.open(None, None)  # pretend the port came back after teardown
    assert _start_jog(plugin, 1) is True  # message is handled...
    time.sleep(0.02)
    assert link.snapshot() == []  # ...but no jog is spawned while closing
    assert plugin._jog_owner is None


class StallingLink(FakeLink):
    """FakeLink whose first write blocks until released -- simulates a serial
    write wedged past the teardown join timeout.
    """

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def write_command(self, command):
        if not self.entered.is_set():
            self.entered.set()
            self.release.wait(2.0)  # bounded so a broken test can't hang
        return super().write_command(command)


def test_stop_join_reports_wedged_thread(monkeypatch):
    # A thread wedged in a write past the join timeout cannot flush its release,
    # so stop(join=True) returns False and teardown must release the coils itself.
    monkeypatch.setattr(JogClock, "JOIN_TIMEOUT_S", 0.05)
    plugin = FlywheelPlugin()
    plugin._link = link = StallingLink()
    try:
        _start_jog(plugin, 1)
        assert link.entered.wait(1.0)  # clock thread is wedged in the first write
        assert plugin._jog.stop(join=True) is False
    finally:
        link.release.set()  # let the wedged thread finish and exit cleanly


def test_non_jog_message_not_handled():
    plugin = FlywheelPlugin()
    plugin._link = FakeLink()
    assert plugin.on_ws_message({"type": "something-else"}, 1) is False


# ------------------------------------------------------ contributed router


def _client(plugin) -> TestClient:
    app = FastAPI()
    app.include_router(plugin.api_router())
    return TestClient(app)


@pytest.mark.parametrize("is_open", [False, True], ids=["closed", "failed write"])
def test_a_command_that_does_not_reach_the_board_is_reported(monkeypatch, is_open):
    plugin = FlywheelPlugin()
    plugin._link = FakeLink(is_open=is_open)
    monkeypatch.setattr(plugin._link, "_write", lambda _data: False)
    events = []
    plugin.controller = SimpleNamespace(event=lambda *event: events.append(event))
    command = dict.fromkeys(COMMAND_FIELDS, 1)
    response = _client(plugin).post("/api/serial/command", json=command)
    assert response.status_code == 503
    assert not events  # the button's own answer says it

    plugin.on_first_frame(command)
    [(level, message)] = events
    assert level == "error"
    assert "did not reach the board" in message


def test_serial_command_endpoint_writes_when_open():
    plugin = FlywheelPlugin()
    plugin._link = link = FakeLink(is_open=True)
    response = _client(plugin).post(
        "/api/serial/command", json=dict.fromkeys(COMMAND_FIELDS, 2)
    )
    assert response.status_code == 200
    assert link.written == [Command(*([2] * 5)).to_bytes()]


def test_serial_command_endpoint_422_on_bad_payload():
    plugin = FlywheelPlugin()
    plugin._link = FakeLink(is_open=True)
    response = _client(plugin).post("/api/serial/command", json={"n_steps": 1})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Firmware provisioning: identity (sentinel), classification, flash, endpoints
# ---------------------------------------------------------------------------

from octacam.plugins.flywheel import _IDENTIFY_MARKER


def _plugin_with_fake(is_open=True):
    plugin = FlywheelPlugin()
    link = FakeLink(is_open=is_open)
    plugin._link = link
    return plugin, link


def _verify_with_banner(plugin, link, banner):
    link.banner = banner
    plugin._identify()


def test_identify_sentinel_is_a_harmless_release_command():
    # The identify query is n_steps=0 (release) + the marker in step_interval_us,
    # so old firmware just releases the coils. It must NOT decode as motion.
    sentinel = Command(n_steps=0, step_interval_us=_IDENTIFY_MARKER)
    assert sentinel.n_steps == 0  # old firmware -> release_motor(), no move
    assert len(sentinel.to_bytes()) == 8  # unchanged 8-byte wire format


def test_identify_current_and_outdated():
    plugin, link = _plugin_with_fake()
    _verify_with_banner(plugin, link, f"FLYWHEEL 1 {plugin.needed_build}")
    assert plugin.firmware_ok
    assert plugin.firmware_provisioning()["state"] == "current"

    _verify_with_banner(plugin, link, "FLYWHEEL 1")
    assert plugin.firmware_ok  # command protocol unchanged -> still drivable
    assert plugin.firmware_provisioning()["state"] == "outdated"


def test_identify_unidentified_still_drives():
    plugin, link = _plugin_with_fake()
    _verify_with_banner(plugin, link, None)  # old firmware: no reply
    assert plugin.firmware_ok
    prov = plugin.firmware_provisioning()
    assert prov["state"] == "unidentified"
    assert prov["needs_flash"] and not prov["safe_to_auto_flash"]


def test_flash_firmware_success():
    plugin, link = _plugin_with_fake()
    _verify_with_banner(plugin, link, None)  # out of date / unidentified
    link.banner = f"FLYWHEEL 1 {plugin.needed_build}"
    result = plugin.flash_firmware()
    assert result.ok
    assert plugin.firmware_provisioning()["needs_flash"] is False


def test_flash_refused_while_jogging():
    plugin, _link = _plugin_with_fake()
    plugin._jog_owner = 123  # a jog is active
    result = plugin.flash_firmware()
    assert not result.ok
    assert "jogging" in result.message


def test_firmware_and_flash_endpoints():
    plugin, link = _plugin_with_fake()
    _verify_with_banner(plugin, link, "FLYWHEEL 1")
    client = _client(plugin)
    body = client.get("/api/flywheel/firmware").json()
    assert body["state"] == "outdated" and body["needs_flash"] is True

    link.banner = f"FLYWHEEL 1 {plugin.needed_build}"
    flashed = client.post("/api/flywheel/flash", json={}).json()
    assert flashed["ok"] is True
    assert flashed["provisioning"]["needs_flash"] is False


def test_build_reads_fqbn_and_auto_flash():
    p = FlywheelPlugin.from_options(
        {"device": "/dev/ttyACM0", "fqbn": "arduino:avr:nano", "auto_flash": True}
    )
    assert p.auto_flash is True
    assert p.firmware_spec.fqbn == "arduino:avr:nano"


# --- headless arming (octacam record) --------------------------------------- #


def test_default_start_params_returns_the_configured_command():
    """The per-rig loop program must reach a headless `octacam record`.

    `options.command` only ever seeded the GUI tab: FlywheelPlugin implemented no
    `default_start_params`, so cli built no slice for it, `on_first_frame` found
    nothing in params and the motor silently never turned. That also broke
    relaunching a recording from its own config snapshot with `octacam record` --
    the whole point of the snapshot carrying the motion.
    """
    from dataclasses import asdict

    from octacam.plugins.flywheel import Command, FlywheelPlugin

    command = Command(
        n_steps=-2048, step_interval_us=1200, rest_duration_ms=500, n_repeats=5
    )
    plugin = FlywheelPlugin(device=None, command=command)
    slice_ = plugin.default_start_params(fps=100.0, duration_s=10.0)
    assert slice_ == asdict(command)
    # Round-trips through the same path on_first_frame uses.
    assert Command.parse(slice_) == command


def test_default_start_params_is_none_without_a_configured_command():
    """No `options.command` means no motion: the tab's defaults are a GUI
    affordance, and spinning an unconfigured motor from the CLI would be a
    surprise, not a default.
    """
    from octacam.plugins.flywheel import FlywheelPlugin

    assert FlywheelPlugin(device=None).default_start_params(100.0, 10.0) is None


def test_configured_command_arms_on_first_frame_headlessly():
    """End to end: the slice default_start_params contributes is the shape
    on_first_frame consumes, so the board actually gets written.
    """
    from octacam.plugins.flywheel import Command, FlywheelPlugin

    command = Command(n_steps=1024, step_interval_us=900)
    plugin = FlywheelPlugin(device=None, command=command)

    plugin._link = link = FakeLink()

    manager = PluginManager([plugin])
    manager.on_first_frame(manager.default_start_params(100.0, 10.0))
    assert link.written == [command.to_bytes()]


class _BoardSerial:
    """A pyserial double for the stepper board: it answers the identify sentinel
    with `banner` (None: an older, silent firmware) and records the rest.
    """

    in_waiting = 0

    def __init__(self, banner):
        self.is_open = True
        self.commands: list[bytes] = []
        self._banner = banner
        self._reply = b""

    def write(self, data) -> int:
        if bytes(data) == FlywheelLink.identify_query:
            self._reply = f"{self._banner}\n".encode() if self._banner else b""
        else:
            self.commands.append(bytes(data))
        return len(data)

    def read(self, n: int = 1) -> bytes:
        reply, self._reply = self._reply, b""
        if not reply:
            time.sleep(0.01)
        return reply

    def close(self) -> None:
        self.is_open = False


@pytest.mark.parametrize("banner", ["FLYWHEEL 1 abc12345", None])
def test_link_identify_answers_the_sentinel_and_still_takes_commands(
    monkeypatch, banner
):
    import serial

    board = _BoardSerial(banner)
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: board)
    link = FlywheelLink(lambda: None)
    link.open("/dev/fake", 115200)
    try:
        assert (
            link.identify(timeout=0.3) == banner
        )  # blocks for the reply or the timeout
        link.write_command(Command(n_steps=1))
        assert board.commands == [Command(n_steps=1).to_bytes()]
    finally:
        link.close()
