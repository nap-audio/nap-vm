# SPDX-License-Identifier: MIT
"""Sol's round-6 repros (review R6-B1 to R6-B4), with inert fixtures.

Every deletion path: lstat only, one link, a regular file, an exact name, an identity
recorded at creation. Every refusal before the first change in the VM directory."""

from __future__ import annotations

import hashlib
import os
import socket
import stat
import subprocess
from pathlib import Path

import pytest

from nap_vm import firstrun, uninstall
from nap_vm.config import Config
from nap_vm.vm import install, qemu
from test_lifecycle import host  # noqa: F401 - fixture
from test_recovery import _fake_install, _Proc

ROOT = Path(__file__).resolve().parents[1]


def _install(tmp_path: Path, monkeypatch, vm: Path, popen=None, retry: bool = False) -> None:
    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    real = subprocess.Popen
    _fake_install(monkeypatch, tmp_path, popen or (lambda *a, **k: _Proc()))
    cfg = Config()
    cfg.vm.tpm = True
    try:
        install.install(cfg, iso, vm, retry=retry)
    finally:
        monkeypatch.setattr(subprocess, "Popen", real)


def _interrupted(tmp_path: Path, monkeypatch, vm: Path) -> None:
    def interrupted(*a, **k):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _install(tmp_path, monkeypatch, vm, popen=interrupted)


def _installed(tmp_path: Path, monkeypatch) -> Path:
    vm = Config().vm.vm_dir()
    _install(tmp_path, monkeypatch, vm)
    firstrun.install_finished(vm, qemu_alive=lambda pid: False, vm_state=lambda: "off")
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "off")
    return vm


def _purge(capsys) -> str:
    rc = uninstall.run(Config(), purge=True, remove_config=False,
                       ask=lambda q: uninstall.CONFIRM_WORD, remove_command=False)  # fmt: skip
    out = capsys.readouterr().out
    assert rc == 0, out
    return out


def _not_proven(out: str) -> str:
    return out.split("not proven to be nap-vm's", 1)[1].split("These hold")[0]


def _digest(path: Path, size: int) -> str:
    """sha256 of a small file (streamed, 1 MiB chunks), or of its first and last 64 KiB:
    the fixture's disk image is a large sparse file and must never be read whole."""
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        if size <= 1 << 20:
            while chunk := handle.read(1 << 20):
                h.update(chunk)
        else:
            h.update(handle.read(64 << 10))
            handle.seek(max(size - (64 << 10), 0))
            h.update(handle.read(64 << 10))
    return h.hexdigest()


def _snapshot(root: Path) -> dict:
    """Type, mode, size, inode, link count, link target and a bounded content digest."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            st = os.lstat(p)
            link = os.readlink(p) if stat.S_ISLNK(st.st_mode) else None
            digest = _digest(p, st.st_size) if stat.S_ISREG(st.st_mode) else None
            out[str(p.relative_to(root))] = (
                stat.S_IFMT(st.st_mode), st.st_mode, st.st_size, st.st_ino, st.st_nlink, link, digest,
            )  # fmt: skip
    return out


# R6-B1: hard links


def test_purge_keeps_a_hard_link_with_a_swtpm_name(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = _installed(tmp_path, monkeypatch)
    other = tmp_path / "independent.bin"
    other.write_bytes(b"independent")
    os.link(other, vm / "tpm" / "TMP2-00.volatilestate")
    out = _purge(capsys)
    assert os.lstat(vm / "tpm" / "TMP2-00.volatilestate").st_nlink == 2
    assert str(vm / "tpm" / "TMP2-00.volatilestate") in _not_proven(out)
    assert (vm / "tpm").is_dir()


def test_retry_keeps_a_hard_link_with_a_swtpm_name(tmp_path: Path, monkeypatch) -> None:
    vm = tmp_path / "vm"
    _interrupted(tmp_path, monkeypatch, vm)
    other = tmp_path / "independent.bin"
    other.write_bytes(b"independent")
    os.link(other, vm / "tpm" / "TMP2-00.volatilestate")
    with pytest.raises(RuntimeError, match="TMP2-00.volatilestate"):
        _install(tmp_path, monkeypatch, vm, retry=True)
    assert os.lstat(vm / "tpm" / "TMP2-00.volatilestate").st_nlink == 2


def test_a_second_link_made_after_selection_stops_the_deletion(tmp_path: Path, monkeypatch) -> None:
    from nap_vm import safedelete

    d = tmp_path / "d"
    d.mkdir()
    f = d / "tpm2-00.permall"
    f.write_bytes(b"state")
    ident = safedelete.identify(f)
    monkeypatch.setattr(
        safedelete, "_before_rename", lambda dirfd, name: os.link(f, tmp_path / "x")
    )
    with pytest.raises(safedelete.NotOurs):
        safedelete.remove(f, ident)
    assert f.read_bytes() == b"state"


# R6-B2: symlinks are listed by their own path, never resolved


def test_purge_lists_an_alias_link_by_its_own_path(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = _installed(tmp_path, monkeypatch)
    (vm / "tpm" / "tpm2-00.permall").write_bytes(b"state")
    (vm / "tpm" / "TMP2-00.permall").symlink_to("tpm2-00.permall")
    out = _purge(capsys)
    assert (vm / "tpm" / "TMP2-00.permall").is_symlink()
    assert str(vm / "tpm" / "TMP2-00.permall") in _not_proven(out)


def test_a_self_link_does_not_abort_purge_and_is_listed(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = _installed(tmp_path, monkeypatch)
    (vm / "tpm" / "TMP2-00.permall").symlink_to("TMP2-00.permall")
    out = _purge(capsys)
    assert (vm / "tpm" / "TMP2-00.permall").is_symlink()
    assert str(vm / "tpm" / "TMP2-00.permall") in _not_proven(out)


# R6-B3: the state marker is not rewritten during purge


def test_a_full_purge_allows_an_ordinary_reinstall(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = _installed(tmp_path, monkeypatch)
    for name in ("tpm2-00.permall", ".lock"):
        (vm / "tpm" / name).write_bytes(b"s")
    _purge(capsys)
    assert not firstrun.state_path(vm).exists() and not vm.exists()
    _install(tmp_path, monkeypatch, vm)  # ordinary install, no --retry
    assert firstrun.load(vm)["phase"] == "installing"


# R6-B4: refusals before any change


def test_retry_refuses_a_regular_vnc_sock_before_changing_anything(
    tmp_path: Path, monkeypatch
) -> None:
    vm = tmp_path / "vm"
    _interrupted(tmp_path, monkeypatch, vm)
    (vm / "tpm" / "tpm2-00.permall").write_bytes(b"state")
    (vm / "vnc.sock").write_text("not a socket")
    before = _snapshot(vm)
    with pytest.raises(RuntimeError, match="not nap-vm's"):
        _install(tmp_path, monkeypatch, vm, retry=True)
    assert _snapshot(vm) == before


def test_retry_refuses_kept_entries_before_deleting_anything(tmp_path: Path, monkeypatch) -> None:
    vm = tmp_path / "vm"
    _interrupted(tmp_path, monkeypatch, vm)
    (vm / "tpm" / "tpm2-00.permall").write_bytes(b"state")
    (vm / "tpm" / "manual-backup.bin").write_bytes(b"backup")
    before = _snapshot(vm)
    with pytest.raises(RuntimeError, match="manual-backup.bin"):
        _install(tmp_path, monkeypatch, vm, retry=True)
    assert _snapshot(vm) == before


def test_retry_passes_with_a_stale_qemu_socket(tmp_path: Path, monkeypatch) -> None:
    vm = tmp_path / "vm"
    _interrupted(tmp_path, monkeypatch, vm)
    monkeypatch.chdir(vm)  # bind by a short relative name (AF_UNIX path limit)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind("vnc.sock")
    monkeypatch.chdir(tmp_path)
    _install(tmp_path, monkeypatch, vm, retry=True)
    assert firstrun.load(vm)["phase"] == "installing"


# Minors


def test_docs_say_a_file_under_a_swtpm_name_counts_as_swtpms() -> None:
    readme = (ROOT / "README.md").read_text()
    assert "(for example a TPM state file you copied there)" not in readme
    assert "under one of swtpm's own names" in readme
    assert "everything in it is nap-vm's" not in (qemu.tpm_dir.__doc__ or "")


# General rule, other deletion sites: never a file with a second hard link


def test_owned_remove_keeps_a_recorded_file_with_a_second_link(tmp_path: Path) -> None:
    from nap_vm import owned

    f = tmp_path / "apps" / "nap-vm-x.desktop"
    owned.write_text(f, "[Desktop Entry]\n")
    os.link(f, tmp_path / "mine.desktop")
    assert owned.remove(f).startswith("skipped")
    assert f.exists() and os.lstat(f).st_nlink == 2


def test_config_cleanup_keeps_a_config_file_with_a_second_link(
    host: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    from nap_vm.paths import config_dir

    cfg_file = config_dir() / "config"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text("[vm]\n")
    os.link(cfg_file, tmp_path / "my-dotfiles-config")
    uninstall.run(Config(), remove_config=True, ask=lambda q: "", remove_command=False)
    assert cfg_file.exists() and (tmp_path / "my-dotfiles-config").read_text() == "[vm]\n"
