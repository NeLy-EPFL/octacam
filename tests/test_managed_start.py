"""A managed take whose trigger cannot fire: refused, or stopped when the board does
not arm.
"""

import json

import pytest
from helpers import wait_until
from test_triggerbox_board import PtyBoard
from typer.testing import CliRunner

from octacam.cameras import CameraSystem
from octacam.cli import app
from octacam.cli.doctor import _doctor_plugins, _Report
from octacam.config import RecordingSettings, load_config_dir
from octacam.controller import RecordingController, StartResult
from octacam.plugins.base import PluginManager
from octacam.plugins.triggerbox.plugin import TriggerboxPlugin
from octacam.plugins.triggerbox.protocol import PROTOCOL_VERSION

ARM = {"triggerbox": {"fps": 50, "duration_ms": 60_000}}


@pytest.fixture
def board():
    board = PtyBoard()
    yield board
    board.unplug()


@pytest.fixture
def start(tmp_path):
    """`start(plugins, params)` starts a managed take on fake cameras: the controller
    and the result.
    """
    opened = []

    def start(plugins, params, fps=50.0):
        manager = PluginManager(plugins)
        manager.setup_all()
        controller = RecordingController(
            CameraSystem(backend="fake"),
            RecordingSettings(
                fps=fps,
                duration_s=60,
                save_dir=str(tmp_path / "take"),
                trigger_source="managed",
                save_method="raw",
            ),
            plugins=manager,
            auto_preview=False,
        )
        opened.append((controller, manager))
        return controller, controller.start_recording(plugin_params=params)

    yield start
    for controller, manager in opened:
        controller.close()
        manager.teardown_all()


@pytest.mark.parametrize(
    ("version", "params", "reason"),
    [
        (PROTOCOL_VERSION, {}, '"Arm with recording" is off'),
        (PROTOCOL_VERSION + 1, ARM, "is incompatible with this octacam"),
        (None, ARM, "is not connected"),
    ],
    ids=["not-armed", "firmware", "unplugged"],
)
def test_a_take_the_board_cannot_trigger_is_refused(
    board, start, tmp_path, version, params, reason
):
    board.version = version
    device = board.device if version else "/dev/ttyMISSING"
    controller, result = start([TriggerboxPlugin(device=device)], params)
    assert result.status == StartResult.ERROR
    assert result.message.startswith("triggerbox: ")
    assert reason in result.message
    assert controller.state == "idle"
    assert not (tmp_path / "take").exists()


def test_a_managed_take_without_a_trigger_plugin_is_refused(start):
    _controller, result = start([], {})
    assert result.status == StartResult.ERROR
    assert 'name = "triggerbox"' in result.message


def test_a_take_whose_board_does_not_arm_is_stopped(board, start):
    board.reject = "Eu"
    controller, _result = start([TriggerboxPlugin(device=board.device)], ARM)
    wait_until(lambda: not controller.recording_active, timeout=3)
    errors = [e["message"] for e in controller.events if e["level"] == "error"]
    assert errors[0] == "Recording stopped: the triggerbox did not arm"


@pytest.mark.parametrize(("fps", "real"), [(12.5, 12), (29.97, 30), (60, 60)], ids=str)
def test_a_take_says_the_rate_its_board_really_runs_at(
    board, start, tmp_path, fps, real
):
    params = {"triggerbox": {"fps": round(fps), "duration_ms": 60_000}}
    controller, result = start([TriggerboxPlugin(device=board.device)], params, fps)
    assert result.ok
    summary = tmp_path / "take" / "octacam_recording" / "recording_summary.json"
    assert json.loads(summary.read_text())["fps_target"] == real
    told = [e["message"] for e in controller.events if "cannot run at" in e["message"]]
    assert bool(told) == (fps != real)
    assert not told or told[0].endswith(f"this take runs at {real} fps")


def test_an_unknown_plugin_name_is_a_usage_error():
    result = CliRunner().invoke(app, ["record", "nowhere", "--plugin", "nosuch"])
    assert result.exit_code == 2
    assert "nosuch" in result.output
    assert "triggerbox" in result.output


@pytest.mark.parametrize(
    ("plugins", "errors"),
    [("", 1), ('[[plugins]]\nname = "triggerbox"\n', 0)],
    ids=["missing", "present"],
)
def test_doctor_reports_a_managed_config_without_a_trigger_plugin(
    tmp_path, plugins, errors
):
    (tmp_path / "octacam_config.toml").write_text(
        f'[record]\ntrigger_source = "managed"\n{plugins}'
    )
    report = _Report()
    _doctor_plugins(report, load_config_dir(tmp_path), tmp_path)
    assert report.counts()[0] == errors
