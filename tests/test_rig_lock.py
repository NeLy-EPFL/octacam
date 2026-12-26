"""`record` and `benchmark` own the rig as the GUI does."""

import os

import pytest
from typer.testing import CliRunner

from octacam import locks
from octacam.cli import app


@pytest.mark.parametrize("command", ["record", "benchmark"])
def test_a_command_that_opens_the_rig_owns_it(tmp_path, monkeypatch, command):
    (tmp_path / "octacam_config.toml").write_text('backend = "fake"\n')
    opened = []

    def open_rig(config, config_dir, backend=None):
        opened.append(locks.holder(tmp_path))
        raise RuntimeError("no cameras in this test")

    monkeypatch.setattr(f"octacam.cli.{command}.open_rig", open_rig)
    with locks.instance_lock(tmp_path):
        result = CliRunner().invoke(app, [command, str(tmp_path)])
    assert result.exit_code == 1
    assert f"(pid {os.getpid()}) is already running for this config" in result.output
    assert not opened

    CliRunner().invoke(app, [command, str(tmp_path)])
    assert opened == [str(os.getpid())]
    assert locks.holder(tmp_path) is None  # freed when the command ends
