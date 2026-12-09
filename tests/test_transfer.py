# SPDX-License-Identifier: MIT
"""Staging for the VM: exact bytes, a new folder, no links, Windows-safe names, limits."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

import pytest

from nap_vm import fx, owned, transfer

MB = 1 << 20


@pytest.fixture
def share(tmp_path: Path) -> Path:
    d = tmp_path / "dl"
    d.mkdir()
    return d.resolve()


def _stage(src: Path, share: Path, **kw) -> transfer.Staged:
    kw.setdefault("max_bytes", 64 * MB)
    kw.setdefault("max_files", 100)
    return transfer.stage(src, share, **kw)


def test_a_file_is_copied_into_a_new_read_only_folder_with_its_sha256(share: Path) -> None:
    src = share / "Setup.exe"
    src.write_bytes(b"MZ installer")
    a = _stage(src, share)
    b = _stage(src, share)
    assert a.root != b.root and a.root.parent == share / transfer.STAGING
    assert a.item.read_bytes() == b"MZ installer"
    assert a.files == {"Setup.exe": hashlib.sha256(b"MZ installer").hexdigest()}
    assert not a.item.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    assert owned.status(a.root) == "ours"
    transfer.discard(a)
    transfer.discard(b)
    assert not (share / transfer.STAGING).exists()
    assert src.read_bytes() == b"MZ installer"  # the source is never touched


def test_a_folder_keeps_its_tree_and_every_file_is_hashed(share: Path) -> None:
    src = share / "Bundle"
    (src / "data").mkdir(parents=True)
    (src / "Setup.exe").write_bytes(b"MZ")
    (src / "data" / "a.msi").write_bytes(b"msi")
    staged = _stage(src, share)
    assert sorted(staged.files) == ["Bundle/Setup.exe", "Bundle/data/a.msi"]
    assert (staged.item / "data" / "a.msi").read_bytes() == b"msi"
    assert staged.size == 5


def test_symlinks_are_refused_at_the_top_and_inside(share: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("host data")
    (share / "link.exe").symlink_to(secret)
    with pytest.raises(transfer.TransferError, match="symlink"):
        _stage(share / "link.exe", share)
    folder = share / "Bundle"
    folder.mkdir()
    (folder / "Setup.exe").write_bytes(b"MZ")
    (folder / "x.dat").symlink_to(secret)
    with pytest.raises(transfer.TransferError, match="symlink"):
        _stage(folder, share)
    (folder / "x.dat").unlink()
    (folder / "sub").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(transfer.TransferError, match="symlink"):
        _stage(folder, share)
    assert not (share / transfer.STAGING).exists() or not any((share / transfer.STAGING).iterdir())


def test_special_files_are_refused(share: Path) -> None:
    folder = share / "Bundle"
    folder.mkdir()
    os.mkfifo(folder / "pipe")
    with pytest.raises(transfer.TransferError, match="not a regular file"):
        _stage(folder, share)


@pytest.mark.parametrize(
    "name",
    [
        "a:b.exe",
        "CON",
        "nul.txt",
        "COM1.log",
        "trail.",
        "trail ",
        "q?.msi",
        "back\\slash.exe",
        "tab\there",
    ],
)
def test_names_windows_cannot_hold_are_refused_in_every_component(share: Path, name: str) -> None:
    with pytest.raises(transfer.TransferError):
        transfer.check_name(name)
    folder = share / "Bundle"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / name).write_bytes(b"x")
    with pytest.raises(transfer.TransferError):
        _stage(folder, share)


def test_size_and_file_count_limits(share: Path) -> None:
    big = share / "big.exe"
    big.write_bytes(b"MZ" + b"\0" * (2 * MB))
    with pytest.raises(transfer.TransferError, match="limit"):
        _stage(big, share, max_bytes=MB)
    folder = share / "many"
    folder.mkdir()
    for n in range(5):
        (folder / f"f{n}").write_bytes(b"x")
    with pytest.raises(transfer.TransferError, match="more than 3 files"):
        _stage(folder, share, max_files=3)


def test_free_space_is_checked_first(share: Path, monkeypatch) -> None:
    src = share / "a.exe"
    src.write_bytes(b"MZ")
    monkeypatch.setattr(transfer.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    with pytest.raises(transfer.TransferError, match="not enough free space"):
        _stage(src, share)
    assert not (share / transfer.STAGING).exists()


def test_a_file_that_changes_while_it_is_copied_is_refused(share: Path, monkeypatch) -> None:
    src = share / "a.exe"
    src.write_bytes(b"MZ original")
    real = os.fstat
    calls = []

    def fstat(fd):
        st = real(fd)
        calls.append(st)
        if len(calls) == 2:  # the check after copying: pretend it was modified meanwhile
            return os.stat_result((*st[:8], st.st_mtime + 5, st.st_ctime))
        return st

    monkeypatch.setattr(transfer.os, "fstat", fstat)
    with pytest.raises(transfer.TransferError, match="changed while it was copied"):
        _stage(src, share)
    assert not (share / transfer.STAGING).exists()  # the partial copy is gone


def test_kind_is_checked_by_content() -> None:
    assert transfer.kind_ok("a.exe", b"MZ\x90\x00")
    assert not transfer.kind_ok("a.exe", b"#!/bin/sh")
    assert transfer.kind_ok("a.msi", bytes.fromhex("d0cf11e0a1b11ae1"))
    assert not transfer.kind_ok("a.msi", b"PK\x03\x04")
    assert transfer.kind_ok("a.bat", b"@echo off")


def test_stage_bytes_checks_the_digest_again(share: Path) -> None:
    with pytest.raises(transfer.TransferError, match="not the pinned"):
        transfer.stage_bytes(b"MZ", "s.exe", share, sha256="0" * 64)
    staged = transfer.stage_bytes(b"MZ", "s.exe", share, sha256=hashlib.sha256(b"MZ").hexdigest())
    assert staged.item.read_bytes() == b"MZ"


def test_a_staging_parent_that_is_a_symlink_is_refused(share: Path, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (share / transfer.STAGING).symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    (share / "a.exe").write_bytes(b"MZ")
    with pytest.raises(transfer.TransferError, match="symlink"):
        _stage(share / "a.exe", share)


def test_dry_run_copies_nothing(share: Path, monkeypatch) -> None:
    (share / "a.exe").write_bytes(b"MZ")
    monkeypatch.setattr(fx, "DRY_RUN", True)
    staged = _stage(share / "a.exe", share)
    assert staged.name == "a.exe" and not (share / transfer.STAGING).exists()
