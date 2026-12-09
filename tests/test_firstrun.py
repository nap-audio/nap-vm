# SPDX-License-Identifier: MIT
"""The first-install state machine: installing -> installed -> first boot -> guest ready -> ready."""

from __future__ import annotations

from pathlib import Path

import pytest

from nap_vm import firstrun
from nap_vm.config import Config

ROOT = Path(__file__).resolve().parents[1]


def _vm(tmp_path: Path) -> Path:
    vm = tmp_path / "vm"
    vm.mkdir()
    (vm / "data.img").write_bytes(b"")
    return vm


def test_setup_waits_while_the_install_vm_runs(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    firstrun.mark(vm, "installing", install_pid=4242)
    with pytest.raises(firstrun.FirstRunError, match="still installing"):
        firstrun.install_finished(
            vm, qemu_alive=lambda pid: pid == 4242, vm_state=lambda: "running"
        )
    assert firstrun.phase(vm) == "installing"
    assert (
        firstrun.install_finished(vm, qemu_alive=lambda pid: False, vm_state=lambda: "off")
        == "installed"
    )
    assert firstrun.phase(vm) == "installed"  # resumable: recorded


def test_another_running_vm_is_not_taken_for_a_finished_install(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    firstrun.mark(vm, "installing", install_pid=1)
    with pytest.raises(firstrun.FirstRunError, match="a VM is running"):
        firstrun.install_finished(vm, qemu_alive=lambda pid: False, vm_state=lambda: "running")


def test_a_disk_without_state_is_not_set_up(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    with pytest.raises(firstrun.FirstRunError, match="not made by `nap-vm install`"):
        firstrun.install_finished(vm, vm_state=lambda: "off")
    (vm / "data.img").unlink()
    with pytest.raises(firstrun.FirstRunError, match="nap-vm install --iso"):
        firstrun.install_finished(vm, vm_state=lambda: "off")


def test_phases_never_move_backwards(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    firstrun.mark(vm, "guest-ready")
    firstrun.mark(vm, "installed")
    assert firstrun.phase(vm) == "guest-ready"
    assert firstrun.reached(vm, "first-boot-verified") and not firstrun.reached(vm, "ready")
    firstrun.mark(vm, "installing", install_pid=9)  # a new install starts over
    assert firstrun.phase(vm) == "installing"


@pytest.mark.parametrize(
    ("out", "error"),
    [
        ("done\n", None),
        ("failed: drivers : pnputil exit 5", "reported failures"),
        ("missing", "did not finish"),
    ],
)
def test_first_logon_marker(out: str, error: str | None) -> None:
    if error is None:
        firstrun.check_first_logon(lambda ps: out)
    else:
        with pytest.raises(firstrun.FirstRunError, match=error):
            firstrun.check_first_logon(lambda ps: out)


def test_prepare_guest_initialises_l_mounts_shares_and_checks_both(
    monkeypatch, tmp_path: Path
) -> None:
    from nap_vm.vm import launcher

    done = []
    monkeypatch.setattr(
        launcher, "ensure_library_disk", lambda cfg: done.append("library") or "initialized L:"
    )
    monkeypatch.setattr(
        launcher, "ensure_shares", lambda cfg: done.append("shares") or "N: = downloads"
    )
    scripts = []
    cfg = Config()
    cfg.vm.dir = str(_vm(tmp_path))
    lines = firstrun.prepare_guest(cfg, exec_ps=lambda ps: scripts.append(ps) or "ok")
    assert done == ["library", "shares"] and lines == ["initialized L:", "N: = downloads"]
    assert "Test-Path 'N:\\'" in scripts[0] and "Test-Path 'L:\\'" in scripts[0]
    with pytest.raises(firstrun.FirstRunError, match="does not show"):
        firstrun.prepare_guest(cfg, exec_ps=lambda ps: "")


def test_install_records_the_installing_phase(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from nap_vm.vm import install, qemu

    class Proc:
        pid = 777
        returncode = None

        def poll(self):
            return None

    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    monkeypatch.setattr(qemu, "state", lambda: "off")
    monkeypatch.setattr(install, "editions", lambda iso, tmp: ["Windows 11 Pro"])
    monkeypatch.setattr(install, "build_media", lambda *a, **k: tmp_path / "m.iso")
    monkeypatch.setattr(qemu, "_prepare_files", lambda cfg: None)
    monkeypatch.setattr(install, "press_return", lambda *a: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: Proc())
    vm = tmp_path / "vm"
    install.install(Config(), iso, vm)
    assert firstrun.load(vm)["phase"] == "installing" and firstrun.load(vm)["install_pid"] == 777


def test_first_logon_writes_the_marker_and_switches_off() -> None:
    text = (ROOT / "guest" / "oem" / "vm-firstlogon.ps1").read_text()
    tail = text[text.rindex("if ($script:failed)") :]
    assert "firstlogon.done" in tail and tail.rstrip().endswith("Stop-Computer -Force")
