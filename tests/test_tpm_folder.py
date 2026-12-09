# SPDX-License-Identifier: MIT
"""In nap-vm's own folders only the files nap-vm can account for are deleted (review R5-B1).

The TPM folder: only swtpm's own state and lock files, by exact name. The media build
folder: only the install media. Anything else there stays, with the folder, and is
listed as not proven to be nap-vm's; purge names every file it deletes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from nap_vm import firstrun, uninstall
from nap_vm.config import Config
from nap_vm.vm import install
from test_lifecycle import host  # noqa: F401 - fixture
from test_recovery import _fake_install, _Proc

ROOT = Path(__file__).resolve().parents[1]


def _install(tmp_path: Path, monkeypatch, vm: Path, popen=None, retry=False, **fakes) -> None:
    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    real = subprocess.Popen
    _fake_install(monkeypatch, tmp_path, popen or (lambda *a, **k: _Proc()))
    for name, value in fakes.items():
        monkeypatch.setattr(install, name, value)
    cfg = Config()
    cfg.vm.tpm = True
    try:
        install.install(cfg, iso, vm, retry=retry)
    finally:
        monkeypatch.setattr(subprocess, "Popen", real)


def _purge(capsys) -> str:
    rc = uninstall.run(Config(), purge=True, remove_config=False,
                       ask=lambda q: uninstall.CONFIRM_WORD, remove_command=False)  # fmt: skip
    assert rc == 0
    return capsys.readouterr().out


def test_purge_keeps_an_unrelated_file_in_the_tpm_folder(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = Config().vm.vm_dir()
    _install(tmp_path, monkeypatch, vm)
    firstrun.install_finished(vm, qemu_alive=lambda pid: False, vm_state=lambda: "off")
    (vm / "tpm" / "tpm2-00.permall").write_bytes(b"swtpm state")
    (vm / "tpm" / ".lock").write_bytes(b"")
    (vm / "tpm" / "manual-backup.bin").write_bytes(b"independent TPM backup")
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "off")
    out = _purge(capsys)
    assert (vm / "tpm" / "manual-backup.bin").read_bytes() == b"independent TPM backup"
    assert not (vm / "tpm" / "tpm2-00.permall").exists() and not (vm / "tpm" / ".lock").exists()
    preview = out[: out.index("deleted")] if "deleted" in out else out
    assert f"{vm / 'tpm' / 'tpm2-00.permall'} (" in preview  # the exact files, not 'tpm (size)'
    assert f"{vm / 'tpm'} (" not in preview.split("not proven")[0]
    assert "not proven to be nap-vm's" in out and str(vm / "tpm" / "manual-backup.bin") in out


def test_purge_removes_the_tpm_folder_when_it_holds_only_swtpm_files(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = Config().vm.vm_dir()
    _install(tmp_path, monkeypatch, vm)
    for name in ("tpm2-00.permall", "tpm2-00.volatilestate", "TMP2-00.permall", ".lock"):
        (vm / "tpm" / name).write_bytes(b"s")
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "off")
    _purge(capsys)
    assert not (vm / "tpm").exists()


def test_retry_keeps_an_unrelated_file_in_the_tpm_folder_and_changes_nothing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    vm = tmp_path / "vm"

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _install(tmp_path, monkeypatch, vm, popen=interrupted)
    (vm / "tpm" / "tpm2-00.permall").write_bytes(b"swtpm state")
    (vm / "tpm" / "manual-backup.bin").write_bytes(b"independent TPM backup")
    capsys.readouterr()
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError, match="manual-backup.bin"):
        install.install(Config(), tmp_path / "win.iso", vm, retry=True)
    assert (vm / "tpm" / "manual-backup.bin").read_bytes() == b"independent TPM backup"
    # round 7: the refusal comes before the first deletion
    assert (vm / "tpm" / "tpm2-00.permall").read_bytes() == b"swtpm state"
    assert "removed" not in capsys.readouterr().out


def test_a_link_with_a_swtpm_name_is_not_deleted(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = Config().vm.vm_dir()
    _install(tmp_path, monkeypatch, vm)
    target = tmp_path / "elsewhere.bin"
    target.write_bytes(b"keep")
    (vm / "tpm" / "tpm2-00.permall").symlink_to(target)
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "off")
    out = _purge(capsys)
    assert (vm / "tpm" / "tpm2-00.permall").is_symlink() and target.read_bytes() == b"keep"
    assert "not proven" in out


def test_retry_leaves_a_users_file_in_the_media_build_folder(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    vm = tmp_path / "vm"

    def media_then_crash(work, *a, **k):
        (work / "unattend.iso").write_bytes(b"media")
        (work / "notes.txt").write_text("mine")
        raise KeyboardInterrupt

    cleanup = install._remove_work_dir
    monkeypatch.setattr(install, "_remove_work_dir", lambda vm_dir: None)  # killed: no cleanup
    with pytest.raises(KeyboardInterrupt):
        _install(tmp_path, monkeypatch, vm, build_media=media_then_crash)
    monkeypatch.setattr(install, "_remove_work_dir", cleanup)
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError, match="notes.txt"):
        install.install(Config(), tmp_path / "win.iso", vm, retry=True)
    assert (vm / install.MAKE_DIR / "notes.txt").read_text() == "mine"
    assert (vm / install.MAKE_DIR / "unattend.iso").exists()  # refused before any deletion


def test_install_refuses_a_file_named_like_the_vnc_socket(tmp_path: Path, monkeypatch) -> None:
    vm = tmp_path / "vm"
    vm.mkdir()
    (vm / "vnc.sock").write_text("not a socket")
    with pytest.raises(RuntimeError, match="not nap-vm's"):
        _install(tmp_path, monkeypatch, vm)
    assert (vm / "vnc.sock").read_text() == "not a socket"


def test_the_readme_says_how_the_tpm_folder_is_owned() -> None:
    readme = (ROOT / "README.md").read_text()
    assert "only swtpm's own state files" in readme


def test_retry_removes_and_names_swtpm_files_when_nothing_else_is_there(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    vm = tmp_path / "vm"

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _install(tmp_path, monkeypatch, vm, popen=interrupted)
    (vm / "tpm" / "tpm2-00.permall").write_bytes(b"swtpm state")
    capsys.readouterr()
    _install(tmp_path, monkeypatch, vm, retry=True)
    assert f"removed {vm / 'tpm' / 'tpm2-00.permall'}" in capsys.readouterr().out
    assert firstrun.load(vm)["phase"] == "installing"
