# SPDX-License-Identifier: MIT
"""Sol's round-7 repro (review R7-B1): a redirected config folder never aborts uninstall."""

from __future__ import annotations

import os
from pathlib import Path

from nap_vm import owned, uninstall
from nap_vm.config import Config
from nap_vm.paths import applications_dir, config_dir, state_dir
from test_lifecycle import host  # noqa: F401 - fixture


def test_a_symlinked_config_folder_is_kept_and_uninstall_finishes(
    host: Path,  # noqa: F811
    tmp_path: Path,
    capsys,
) -> None:
    dotfiles = tmp_path / "dotfiles" / "nap-vm"
    dotfiles.mkdir(parents=True)
    (dotfiles / "config").write_text("[vm]\n")
    cfg_dir = config_dir()
    if os.path.lexists(cfg_dir):
        for p in cfg_dir.iterdir():
            (dotfiles / p.name).write_bytes(p.read_bytes())
            p.unlink()
        cfg_dir.rmdir()
    cfg_dir.parent.mkdir(parents=True, exist_ok=True)
    cfg_dir.symlink_to(dotfiles)
    entry = applications_dir() / "nap-vm-test.desktop"
    owned.write_text(entry, "[Desktop Entry]\n")  # recorded, removed early in uninstall
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "watch-seen.json").write_text("{}")  # cleaned late in uninstall

    rc = uninstall.run(Config(), remove_config=True, ask=lambda q: "", remove_command=False)

    out = capsys.readouterr().out
    assert rc == 0
    assert not entry.exists()  # the earlier step
    assert not (state_dir() / "watch-seen.json").exists()  # the later step still ran
    assert cfg_dir.is_symlink() and (dotfiles / "config").read_text() == "[vm]\n"
    assert f"kept your config in {cfg_dir}" in out and "link" in out
    assert f"delete {cfg_dir}" not in out  # no deletion announced that did not happen


def test_readme_names_the_private_file_limitations() -> None:
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    assert "## Known limitations" in readme
    assert "Do not link or replace `nap-vm-state.json`" in readme
    assert "Do not hard-link `owned.json`" in readme
    assert "deleted as a whole" not in readme
    assert "before changing anything in the VM\ndirectory" in readme
