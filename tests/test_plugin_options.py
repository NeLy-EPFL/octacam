"""Misspelled plugin options are reported, at every level."""

import logging

import pytest

from octacam import plugins
from octacam.cli.doctor import _doctor_plugins, _Report
from octacam.config import load_config_dir

TYPOS = """
[[plugins]]
name = "triggerbox"
[plugins.options]
duty_percnt = 5
cameras = [{ pin = "D13", puls_us = 500 }]
lights = [{ channel = 1, mode = "strobe" }, { channel = 2, mdoe = "off" }]
dim = [{ pin = "D9", percnt = 50 }]

[[plugins]]
name = "flywheel"
[plugins.options]
comand = { n_steps = 100 }
command = { n_step = 100 }

[[plugins]]
name = "twophoton"
[plugins.options]
match_thorimag = false
delete_share_data = false

[[plugins]]
name = "closedloop"
[plugins.options]
anything = 1
"""
MISSPELLED = {
    "duty_percnt": "duty_percent",
    "puls_us": "pulse_us",
    "mdoe": "mode",
    "percnt": "percent",
    "comand": "command",
    "n_step": "n_steps",
    "match_thorimag": "match_thorimage",
}


def test_every_misspelled_plugin_option_is_reported(tmp_path, caplog):
    (tmp_path / "octacam_config.toml").write_text(TYPOS)
    config = load_config_dir(tmp_path)
    assert not caplog.records

    plugins.build_plugins(config)
    logged = [m for m in caplog.messages if m.startswith("Ignoring unknown key")]
    assert len(logged) == len(MISSPELLED)
    for wrong, right in MISSPELLED.items():
        assert any(f'"{wrong}"' in m and f'mean "{right}"?' in m for m in logged)

    report = _Report()
    _doctor_plugins(report, config, tmp_path)
    warned = [text for status, text in report.sections[0][1] if status == "warn"]
    assert set(logged) <= set(warned)


class Reads(dict):
    """A table that notes the keys it is asked for."""

    def __init__(self, *args):
        super().__init__(*args)
        self.keys_read = set()

    def get(self, key, default=None):
        self.keys_read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.keys_read.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.keys_read.add(key)
        return super().__contains__(key)


@pytest.mark.parametrize("name", plugins.PLUGIN_NAMES)
def test_every_option_a_plugin_reads_is_known(name, caplog):
    cls = plugins.plugin_class(name)
    assert cls.known_options is not None
    tables = {key: Reads() for key, keys in cls.known_options.items() if keys}
    options = Reads({key: [table] for key, table in tables.items()})
    if "command" in tables:
        options["command"] = tables["command"]
    with caplog.at_level(logging.CRITICAL, logger="octacam"):
        cls.from_options(options)
    assert options.keys_read <= set(cls.known_options)
    for key, table in tables.items():
        assert table.keys_read <= set(cls.known_options[key])
