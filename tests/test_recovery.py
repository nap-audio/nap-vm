# SPDX-License-Identifier: MIT
"""First install: refuse before any side effect, and recover from interruptions (review R2-2)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from nap_vm import cli, firstrun
from nap_vm.config import Config
from nap_vm.vm import install, launcher, qemu

ROOT = Path(__file__).resolve().parents[1]


def _vm_dir(tmp_path: Path) -> Path:
    vm = tmp_path / "vm"
    Config.update({("vm", "dir"): str(vm)})
    return vm


def test_setup_refuses_an_active_install_before_touching_anything(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import nap_vm.omarchy.setup as setup_mod
    from nap_vm.paths import state_dir, systemd_user_dir

    vm = _vm_dir(tmp_path)
    vm.mkdir()
    (vm / "data.img").write_bytes(b"")
    firstrun.mark(vm, "installing", install_pid=4242)
    (state_dir() / "log").unlink()  # written by the line above, not by setup
    monkeypatch.setattr(firstrun, "_qemu_alive", lambda pid: True)
    monkeypatch.setattr(qemu, "state", lambda: "running")
    monkeypatch.setattr(cli, "_check_deps", lambda stages: True)
    monkeypatch.setattr(
        setup_mod, "install_daemon", lambda cfg: pytest.fail("daemon built/restarted")
    )
    assert cli.main(["setup"]) == 1
    assert "still installing" in capsys.readouterr().err
    assert not systemd_user_dir().exists() and not (state_dir() / "log").exists()


def _fake_install(monkeypatch, tmp_path: Path, popen) -> None:
    monkeypatch.setattr(qemu, "state", lambda: "off")
    monkeypatch.setattr(install, "editions", lambda iso, tmp: ["Windows 11 Pro"])
    monkeypatch.setattr(install, "build_media", lambda *a, **k: tmp_path / "m.iso")
    monkeypatch.setattr(qemu, "_prepare_files", lambda cfg: None)
    monkeypatch.setattr(install, "press_return", lambda *a: None)
    monkeypatch.setattr(subprocess, "Popen", popen)


class _Proc:
    pid = 777
    returncode = None

    def poll(self):
        return None


def test_an_install_interrupted_before_qemu_is_recorded_and_retryable(
    tmp_path: Path, monkeypatch
) -> None:
    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    vm = tmp_path / "vm"

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    _fake_install(monkeypatch, tmp_path, interrupted)
    with pytest.raises(KeyboardInterrupt):
        install.install(Config(), iso, vm)
    state = firstrun.load(vm)
    assert state["phase"] == "preparing" and "data.img" in state["files"]
    with pytest.raises(firstrun.FirstRunError, match="--retry"):
        firstrun.install_finished(vm, vm_state=lambda: "off")
    with pytest.raises(RuntimeError, match="--retry"):
        install.install(Config(), iso, vm)
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    install.install(Config(), iso, vm, retry=True)
    assert firstrun.load(vm)["phase"] == "installing"


def test_retry_refuses_a_vm_that_already_booted_into_windows(tmp_path: Path, monkeypatch) -> None:
    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    vm = tmp_path / "vm"
    vm.mkdir()
    (vm / "data.img").write_bytes(b"windows")
    firstrun.mark(vm, "first-boot-verified")
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError, match="already set up"):
        install.install(Config(), iso, vm, retry=True)
    assert (vm / "data.img").read_bytes() == b"windows"


def test_retry_never_touches_a_directory_install_did_not_create(
    tmp_path: Path, monkeypatch
) -> None:
    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    vm = tmp_path / "vm"
    vm.mkdir()
    (vm / "data.img").write_bytes(b"someone else's")
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError, match="not made by"):
        install.install(Config(), iso, vm, retry=True)
    assert (vm / "data.img").read_bytes() == b"someone else's"


def test_cli_install_has_retry() -> None:
    args = cli._build_parser().parse_args(["install", "--iso", "/x.iso", "--retry"])
    assert args.retry is True


def test_library_init_reconciles_each_step_and_refuses_foreign_volumes() -> None:
    s = launcher.LIBRARY_INIT_PS
    assert (
        "if ($d.PartitionStyle -eq 'RAW') {\n    Initialize-Disk" in s
    )  # only the disk label is RAW-gated
    # partition, drive letter and file system are each checked on their own, so a retry after
    # an interruption between Initialize-Disk and Format-Volume completes the job
    assert "Get-Partition -DiskNumber $d.Number" in s and "New-Partition" in s
    assert "Set-Partition" in s and "-NewDriveLetter L" in s
    assert "Format-Volume" in s and "$v.FileSystem -eq 'NTFS'" in s
    assert "throw" in s[s.index("Get-Partition") :] and "not nap-vm's" in s


def test_first_logon_records_a_missing_agent_as_a_failure() -> None:
    text = (ROOT / "guest" / "oem" / "vm-firstlogon.ps1").read_text()
    verify = text[text.index("Step 'verify'") :]
    assert "else { Fail 'verify : nap-vm-agent is not running' }" in verify


def test_an_agent_timeout_on_the_first_boot_points_to_the_console_and_log() -> None:
    from types import SimpleNamespace

    from nap_vm.omarchy.setup import run_setup

    cfg = SimpleNamespace(vm=SimpleNamespace(dir="/v", vm_dir=lambda: Path("/v")))
    result = run_setup(
        cfg=cfg, timeout=0, clock=lambda: 0.0, sleep=lambda s: None, vm_configured=lambda: True,
        install_gate=lambda c: "installed", start=lambda c: None, link_ready=lambda c: False,
        record=lambda c, p: None,
    )  # fmt: skip
    assert result["stage"] == "wait-agent"
    assert "nap-vm vm console" in result["error"] and "firstlogon" in result["error"]
