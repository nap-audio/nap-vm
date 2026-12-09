# SPDX-License-Identifier: MIT
"""Deletion is bound to the file nap-vm created, not to its name (review R3-B2).

Sol's two repros, with inert files: `install --retry` must not delete a data.img
created independently at the recorded name, and `uninstall --purge` must not delete a
library disk (or VM file) replaced between the preview and the deletion."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nap_vm import firstrun, uninstall
from nap_vm.config import Config
from nap_vm.vm import install
from ownership import own, own_library
from test_lifecycle import _vm_dir_made_by_install, host  # noqa: F401 - fixture
from test_recovery import _fake_install, _Proc


def _replace(path: Path, data: bytes) -> None:
    """Another file at the same name: a different inode (kept alive so it is never reused)."""
    keep = path.with_name(path.name + ".orig-inode")
    os.rename(path, keep)
    path.write_bytes(data)


def _interrupted_install(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    vm = tmp_path / "vm"

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    _fake_install(monkeypatch, tmp_path, interrupted)
    with pytest.raises(KeyboardInterrupt):
        install.install(Config(), iso, vm)
    return iso, vm


def test_retry_never_deletes_a_data_img_it_did_not_create(tmp_path: Path, monkeypatch) -> None:
    iso, vm = _interrupted_install(tmp_path, monkeypatch)
    _replace(vm / "data.img", b"restored from backup")
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError, match="data.img"):
        install.install(Config(), iso, vm, retry=True)
    assert (vm / "data.img").read_bytes() == b"restored from backup"


def test_retry_still_clears_its_own_files(tmp_path: Path, monkeypatch) -> None:
    iso, vm = _interrupted_install(tmp_path, monkeypatch)
    before = (vm / "data.img").stat().st_ino
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    install.install(Config(), iso, vm, retry=True)
    assert firstrun.load(vm)["phase"] == "installing"
    assert (vm / "data.img").exists() and not list(vm.glob(".nap-vm-delete-*"))
    del before


def test_purge_does_not_select_a_replaced_vm_file(tmp_path: Path, monkeypatch) -> None:
    _, vm = _interrupted_install(tmp_path, monkeypatch)
    _replace(vm / "data.img", b"someone else's disk")
    files, _ = uninstall.vm_files(vm, None)
    assert vm / "data.img" not in [f.path for f in files]


def _purge(cfg: Config, ask) -> int:
    return uninstall.run(cfg, purge=True, remove_config=False, ask=ask, remove_command=False)


@pytest.fixture
def made(host: Path) -> Path:  # noqa: F811
    return _vm_dir_made_by_install()


def test_purge_keeps_a_library_replaced_during_the_confirmation(made: Path, capsys) -> None:
    from nap_vm.vm import qemu

    cfg = Config()
    lib = qemu.library_disk_path(cfg)
    lib.parent.mkdir(parents=True, exist_ok=True)
    lib.write_bytes(b"lib")
    own_library(made, lib)

    def ask(question: str) -> str:
        _replace(lib, b"a different disk")
        return uninstall.CONFIRM_WORD

    _purge(cfg, ask)
    assert lib.read_bytes() == b"a different disk"
    assert "changed since" in capsys.readouterr().out


def test_purge_keeps_an_external_library_replaced_during_the_confirmation(
    made: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "big-disk" / "library.qcow2"
    outside.parent.mkdir()
    outside.write_bytes(b"samples")
    own_library(made, outside)
    cfg = Config()
    cfg.vm.library_disk = str(outside)
    answers = iter([uninstall.CONFIRM_WORD, "library.qcow2"])

    def ask(question: str) -> str:
        answer = next(answers)
        if answer == "library.qcow2":
            _replace(outside, b"another disk")
        return answer

    _purge(cfg, ask)
    assert outside.read_bytes() == b"another disk"


def test_purge_keeps_a_vm_disk_replaced_during_the_confirmation(made: Path) -> None:
    def ask(question: str) -> str:
        _replace(made / "data.img", b"restored")
        return uninstall.CONFIRM_WORD

    _purge(Config(), ask)
    assert (made / "data.img").read_bytes() == b"restored"


def test_a_swap_between_the_check_and_the_unlink_is_caught(tmp_path: Path, monkeypatch) -> None:
    from nap_vm import safedelete

    d = tmp_path / "d"
    d.mkdir()
    f = d / "data.img"
    f.write_bytes(b"ours")
    ident = safedelete.identify(f)

    def swap(dirfd: int, name: str) -> None:
        _replace(f, b"theirs")

    monkeypatch.setattr(safedelete, "_before_rename", swap)
    with pytest.raises(safedelete.NotOurs):
        safedelete.remove(f, ident)
    assert f.read_bytes() == b"theirs" and not list(d.glob(".nap-vm-delete-*"))


def test_remove_refuses_links_and_other_types(tmp_path: Path) -> None:
    from nap_vm import safedelete

    target = tmp_path / "t"
    target.write_bytes(b"x")
    ident = safedelete.identify(target)
    link = tmp_path / "l"
    link.symlink_to(target)
    with pytest.raises(safedelete.NotOurs):
        safedelete.remove(link, ident)
    assert target.exists() and link.is_symlink()


def test_a_name_recorded_without_an_identity_is_not_deleted_by_retry(
    tmp_path: Path, monkeypatch
) -> None:
    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    vm = tmp_path / "vm"
    vm.mkdir()
    firstrun.mark(vm, "preparing", files=["data.img"])  # crashed between name and identity
    (vm / "data.img").write_bytes(b"whose?")
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError, match="cannot prove"):
        install.install(Config(), iso, vm, retry=True)
    assert (vm / "data.img").read_bytes() == b"whose?"


def test_purge_refuses_while_windows_runs(made: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "running")
    assert _purge(Config(), lambda q: pytest.fail("asked")) == 1
    assert (made / "data.img").exists() and "Stop it first" in capsys.readouterr().out


def test_nothing_is_adopted_when_the_install_ends(tmp_path: Path) -> None:
    vm = tmp_path / "vm"
    vm.mkdir()
    firstrun.mark(vm, "preparing", files=["windows.tpm"])
    firstrun.mark(vm, "installing", install_pid=0)
    (vm / "windows.tpm").write_bytes(b"tpm")
    firstrun.install_finished(vm, qemu_alive=lambda pid: False, vm_state=lambda: "off")
    assert firstrun.owned_ident(vm, "windows.tpm") is None


def test_install_media_nap_vm_did_not_write_is_left_alone(tmp_path: Path) -> None:
    from nap_vm.vm import launcher

    vm = tmp_path / "vm"
    vm.mkdir()
    firstrun.mark(vm, "preparing", files=["unattend.iso"])
    (vm / "unattend.iso").write_bytes(b"x")
    own(vm, "unattend.iso", frozen=True)
    _replace(vm / "unattend.iso", b"someone's iso")
    launcher._remove_install_media(vm)
    assert (vm / "unattend.iso").read_bytes() == b"someone's iso"
    _replace(vm / "unattend.iso", b"y")  # nap-vm's own, recorded: removed
    os.unlink(vm / "unattend.iso")
    (vm / "unattend.iso").write_bytes(b"z")
    own(vm, "unattend.iso", frozen=True)
    launcher._remove_install_media(vm)
    assert not (vm / "unattend.iso").exists()
