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


def test_a_missing_trigger_board_names_the_way_without_it(tmp_path):
    # The board only runs the lights here; another device triggers the cameras.
    (tmp_path / "octacam_config.toml").write_text(
        f'backend = "fake"\n[record]\ndirectory = "{tmp_path / "data"}"\n'
        'trigger_source = "external"\n'
        '[[plugins]]\nname = "triggerbox"\ndevice = "/dev/ttyMISSING"\n'
    )
    result = CliRunner().invoke(app, ["record", str(tmp_path), "--duration", "1"])
    assert result.exit_code == 1
    assert "add --no-plugins" in result.output


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_a_lock_file_of_another_user_still_locks(tmp_path):
    path = locks._lock_path(tmp_path)
    path.write_text("")
    path.chmod(0o444)
    try:
        with (
            locks.instance_lock(tmp_path),
            pytest.raises(locks.RigInUse),
            locks.instance_lock(tmp_path),
        ):
            pass
    finally:
        path.unlink()
