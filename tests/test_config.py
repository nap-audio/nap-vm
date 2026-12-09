# SPDX-License-Identifier: MIT
"""~/.config/nap-vm/config: documented defaults, comment-keeping updates."""

from __future__ import annotations

import tomllib
from pathlib import Path

from nap_vm import fx
from nap_vm.config import DEFAULTS_TOML, Config, set_values

ROOT = Path(__file__).resolve().parents[1]


def test_documented_defaults_are_the_real_defaults() -> None:
    assert Config.parse(DEFAULTS_TOML).to_dict() == Config().to_dict()
    # every key is documented
    data = tomllib.loads(DEFAULTS_TOML)
    for section, values in Config().to_dict().items():
        if isinstance(values, dict):
            assert set(values) == set(data[section]), section


def test_example_file_is_the_documented_defaults() -> None:
    assert (ROOT / "data" / "config.example").read_text() == DEFAULTS_TOML


def test_safe_defaults() -> None:
    cfg = Config()
    assert cfg.auto_install.enabled is False  # opt-in only
    assert cfg.clap_rack.enabled is False
    assert cfg.audiogridder.enabled is True
    assert cfg.integration.launcher and cfg.integration.applet
    assert cfg.vm.image == "" and cfg.vm.product_key_file == ""  # no edition, no key assumed
    assert cfg.vm.vm_dir().is_absolute()


def test_set_values_keeps_comments_and_adds_missing_keys() -> None:
    text = set_values(DEFAULTS_TOML, {("auto_install", "enabled"): True, ("vm", "cores"): 6,
                                      ("vm", "new_key"): "x", ("extra", "k"): 1})  # fmt: skip
    assert "# Offer to install .exe/.msi files" in text
    data = tomllib.loads(text)
    assert data["auto_install"]["enabled"] is True and data["vm"]["cores"] == 6
    assert data["vm"]["new_key"] == "x" and data["extra"]["k"] == 1


def test_update_writes_0600_and_dry_run_writes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(fx, "DRY_RUN", True)
    assert Config.update({("vm", "cores"): 2}).vm.cores == 2
    assert not Config.path().exists()
    monkeypatch.setattr(fx, "DRY_RUN", False)
    Config.update({("vm", "cores"): 2})
    assert Config.load().vm.cores == 2
    assert Config.path().stat().st_mode & 0o777 == 0o600


def test_a_corrupt_config_falls_back_to_defaults() -> None:
    Config.path().parent.mkdir(parents=True, exist_ok=True)
    Config.path().write_text("[vm\ncores = ")
    assert Config.load().to_dict() == Config().to_dict()
