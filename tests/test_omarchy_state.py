# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import stat

import pytest

from nap_vm.omarchy import state as omarchy_state
from nap_vm.omarchy.state import (
    get_menu_placement,
    load_state,
    save_state,
    set_menu_placement,
    state_path,
)


def test_defaults_when_file_missing() -> None:
    assert not state_path().exists()
    assert load_state() == {"schema": 1, "menu_placement": "apps"}
    assert get_menu_placement() == "apps"


def test_state_path_lives_under_nap_vm_config_dir() -> None:
    assert state_path().name == "omarchy.json"
    assert state_path().parent.name == "nap-vm"


def test_save_state_is_private_and_json() -> None:
    saved = save_state({"mode": "desktop", "menu_placement": "both"})  # stale keys are dropped

    path = state_path()
    assert saved == {"schema": 1, "menu_placement": "both"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8")) == saved
    assert not list(path.parent.glob(".omarchy.json.*")), "temp file leaked"


def test_corrupt_or_foreign_values_fall_back_to_defaults() -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    path.write_text("{not json", encoding="utf-8")
    assert load_state() == omarchy_state.default_state()

    path.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert load_state() == omarchy_state.default_state()

    path.write_text(
        json.dumps({"schema": 1, "menu_placement": "everywhere"}),
        encoding="utf-8",
    )
    assert load_state() == omarchy_state.default_state()


def test_setter_round_trips() -> None:
    set_menu_placement("windows-apps")
    assert get_menu_placement() == "windows-apps"
    assert load_state() == {"schema": 1, "menu_placement": "windows-apps"}


def test_setter_rejects_unknown_values_without_writing() -> None:
    with pytest.raises(ValueError):
        set_menu_placement("sidebar")
    assert not state_path().exists()
