# SPDX-License-Identifier: MIT
"""Absolute, correctly encoded command paths in unit and desktop files."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from nap_vm import units

ROOT = Path(__file__).resolve().parents[1]


def test_command_is_absolute_without_path(monkeypatch) -> None:
    assert units.nap_vm_exe() == Path.home() / ".local" / "bin" / "nap-vm"
    monkeypatch.setenv("NAP_VM_SELF", "relative/nap-vm")  # ignored: not absolute
    assert units.nap_vm_exe().is_absolute()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/home/u/.local/bin/nap-vm", "/home/u/.local/bin/nap-vm"),
        ("/home/u/apps;local/nap-vm", '"/home/u/apps;local/nap-vm"'),
        ("/home/u/a b/nap-vm", '"/home/u/a b/nap-vm"'),
        ("/home/u/100%/nap-vm", "/home/u/100%%/nap-vm"),
        ('/home/u/q"x/nap-vm', '"/home/u/q\\\\"x/nap-vm"'),
        ("/home/u/$HOME/nap-vm", '"/home/u/\\\\$HOME/nap-vm"'),
    ],
)
def test_desktop_exec_encoding(path: str, expected: str) -> None:
    assert units.desktop_arg(path) == expected


def test_control_characters_are_refused() -> None:
    with pytest.raises(ValueError):
        units.desktop_arg("/a\tb")
    with pytest.raises(ValueError):
        units.systemd_arg("/a\nb")


def test_systemd_quoting() -> None:
    assert units.systemd_arg("/a b/100%/$x") == '"/a b/100%%/$$x"'


@pytest.mark.parametrize("prefix", ["/opt/apps;local", "/opt/apps%U", "/opt/my apps", "/opt/q'x"])
def test_rendered_desktop_entries_validate(tmp_path: Path, monkeypatch, prefix: str) -> None:
    tool = shutil.which("desktop-file-validate")
    if not tool:
        pytest.skip("desktop-file-validate not installed")
    monkeypatch.setenv("NAP_VM_SELF", f"{prefix}/bin/nap-vm")
    for name in ("nap-vm-open.desktop", "nap-vm-send.desktop", "nap-vm-install.desktop"):
        text = units.render_desktop_template((ROOT / "data" / name).read_text())
        out = tmp_path / name
        out.write_text(text)
        done = subprocess.run([tool, str(out)], capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "%f" in text or "%F" in text  # the field code survives


def test_units_render_with_absolute_quoted_paths(monkeypatch) -> None:
    monkeypatch.setenv("NAP_VM_SELF", "/opt/my apps/nap-vm")
    for name in ("nap-vm.service", "nap-vmd.service", "nap-vm-watch.service"):
        text = units.render_unit((ROOT / "data" / "systemd" / name).read_text())
        assert "@NAP_VM" not in text
        exec_lines = [ln for ln in text.splitlines() if ln.startswith(("ExecStart=", "ExecStop="))]
        assert exec_lines and all(ln.split("=", 1)[1].startswith('"/') for ln in exec_lines)
