# SPDX-License-Identifier: MIT
"""Staging walks the tree through directory descriptors (review R2-5).

Every entry is opened relative to its parent's descriptor without following
links; a directory swapped for a link, or a file swapped for a FIFO, between the
listing and the open is refused, and the copy never reads from where the link
points. Windows aliases (names equal ignoring case) and paths too long for the
guest are refused before anything is copied."""

from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from nap_vm import transfer


@pytest.fixture
def share(tmp_path: Path) -> Path:
    d = tmp_path / "share"
    d.mkdir()
    return d.resolve()


def _stage(src: Path, share: Path) -> transfer.Staged:
    return transfer.stage(src, share, max_bytes=1 << 30, max_files=100)


def test_a_directory_swapped_for_a_link_mid_walk_is_never_followed(
    share: Path, tmp_path: Path, monkeypatch
) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_ed25519").write_text("PRIVATE KEY")
    top = share / "Bundle"
    (top / "sub").mkdir(parents=True)
    (top / "sub" / "ok.txt").write_text("fine")

    def swap(dirfd: int, name: str) -> None:
        if name == "sub":
            os.rename(top / "sub", top / "sub.old")
            os.symlink(secret, top / "sub")

    monkeypatch.setattr(transfer, "_before_open", swap)
    with pytest.raises(transfer.TransferError):
        _stage(top, share)
    assert not any(
        "PRIVATE" in p.read_text() for p in share.rglob("*") if p.is_file() and not p.is_symlink()
    )


def test_a_file_swapped_for_a_fifo_is_refused_without_blocking(share: Path, monkeypatch) -> None:
    top = share / "Bundle"
    top.mkdir()
    (top / "Setup.exe").write_bytes(b"MZ")

    def swap(dirfd: int, name: str) -> None:
        if name == "Setup.exe":
            os.unlink(top / "Setup.exe")
            os.mkfifo(top / "Setup.exe")

    monkeypatch.setattr(transfer, "_before_open", swap)
    signal.signal(signal.SIGALRM, lambda *a: pytest.fail("blocked opening a FIFO"))
    signal.alarm(5)
    try:
        with pytest.raises(transfer.TransferError, match="not a regular file"):
            _stage(top, share)
    finally:
        signal.alarm(0)


@pytest.mark.parametrize("names", [("Setup.exe", "setup.EXE"), ("Data", "data")])
def test_names_equal_on_windows_are_refused(share: Path, names: tuple[str, str]) -> None:
    top = share / "Bundle"
    top.mkdir()
    for n in names:
        if "." in n:
            (top / n).write_bytes(b"MZ")
        else:
            (top / n).mkdir()
    with pytest.raises(transfer.TransferError, match="same name on Windows"):
        _stage(top, share)


def test_paths_too_long_for_windows_are_refused_before_copying(share: Path) -> None:
    top = share / "Bundle"
    deep = top
    for n in range(4):
        deep = deep / ("x" * 60 + str(n))
    deep.mkdir(parents=True)
    (deep / "a.dll").write_bytes(b"x")
    with pytest.raises(transfer.TransferError, match="too long for Windows"):
        _stage(top, share)
    assert not (share / transfer.STAGING).exists()


def test_config_cannot_raise_the_file_limit_past_what_the_guest_checks() -> None:
    from nap_vm.config import Config

    cfg = Config.parse("[transfer]\nmax_files = 999999\n")
    assert cfg.transfer.max_files == transfer.MAX_FILES
