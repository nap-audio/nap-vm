# SPDX-License-Identifier: MIT
"""Shared folder default, token privacy, guest ACL/firewall checks, bounded cache reads and
docs that match the verified scope (review R2-6, R2-7, lead decision on the share)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from nap_vm import download, owned
from nap_vm.config import Config
from nap_vm.paths import cache_dir, home

ROOT = Path(__file__).resolve().parents[1]


# --- the shared folder: a dedicated nap-vm folder by default, Downloads only on request


def test_the_default_share_is_a_dedicated_folder() -> None:
    from nap_vm.vm import qemu

    assert qemu.downloads_share(Config()) == home() / "nap-vm" / "share"
    assert qemu.shares(Config())[0].readonly is True


def test_starting_creates_the_share_and_uninstall_keeps_it_while_it_has_files() -> None:
    from nap_vm.vm import launcher

    cfg = Config()
    share = launcher.ensure_share(cfg)
    assert share.is_dir() and owned.status(share) == "ours"
    (share / "MyInstaller.exe").write_bytes(b"MZ")
    assert owned.remove(share).startswith("skipped")
    assert (share / "MyInstaller.exe").exists()
    (share / "MyInstaller.exe").unlink()
    assert owned.remove(share) == owned.REMOVED and not share.exists()


def test_watching_downloads_is_an_explicit_setting_and_doctor_says_so(tmp_path: Path) -> None:
    from nap_vm import deps, watch

    cfg = Config()
    assert watch.watch_dir(cfg) == home() / "nap-vm" / "share"
    assert deps.share_notes(cfg) == []
    downloads = home() / "Downloads"
    downloads.mkdir()
    cfg.auto_install.watch_dir = str(downloads)
    assert watch.watch_dir(cfg) == downloads  # outside the share is fine: files are staged
    cfg.vm.downloads_share = str(downloads)
    notes = deps.share_notes(cfg)
    assert any("Windows can read" in n for n in notes) and any("watches" in n for n in notes)


# --- R2-6: token privacy, guest ACLs, firewall result, wording


def test_the_token_fails_closed_when_it_cannot_be_private(monkeypatch) -> None:
    from nap_vm import token

    path = token.token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("abc")
    os.chmod(path, 0o644)
    monkeypatch.setattr(token.os, "chmod", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="0600"):
        token.ensure_agent_token()


def test_guest_scripts_lock_down_oem_and_check_the_firewall_rule() -> None:
    first = (ROOT / "guest" / "oem" / "vm-firstlogon.ps1").read_text()
    acl = first[first.index("icacls C:\\OEM") :]
    assert (
        "/inheritance:r" in acl
        and "*S-1-5-18:(OI)(CI)F" in acl
        and "*S-1-5-32-544:(OI)(CI)F" in acl
    )
    assert first.index("icacls C:\\OEM") < first.index("agent_token.txt")
    restart = (ROOT / "guest" / "oem" / "agent-restart.ps1").read_text()
    add = restart[restart.index("firewall add rule") :]
    assert "$LASTEXITCODE" in add[:400] and "throw" in add[:400]


def test_the_readme_describes_the_handshake_without_overclaiming() -> None:
    readme = (ROOT / "README.md").read_text()
    assert "no confidentiality or message integrity after it" in readme


# --- R2-7: bounded cache reads, claims matching the verified scope


def test_an_oversized_cache_file_is_never_read_in_full(monkeypatch) -> None:
    data = b"pinned"
    sha = hashlib.sha256(data).hexdigest()
    cache_dir().mkdir(parents=True, exist_ok=True)
    (cache_dir() / "f").write_bytes(b"x" * 4096)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail(f"read {self} in full"))

    class Resp:
        headers = {}

        def __init__(self, u):
            self.u, self.left = u, data

        def geturl(self):
            return self.u

        def read(self, n=-1):
            out, self.left = self.left, b""
            return out

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    got = download.fetch(
        "https://x.test/f", sha, max_bytes=64, cache_name="f", opener=lambda u, timeout: Resp(u)
    )
    assert got == data


def test_readme_claims_match_what_was_verified() -> None:
    readme = (ROOT / "README.md").read_text()
    assert "Every piece is tested" not in readme
    assert "not run yet" in readme.split("\n## ")[0]  # the CI badge is labelled
    assert readme.index("## What Windows can reach") < readme.index("## Quickstart")
    assert "starts the AudioGridder server installer" in readme
    assert "SystemRestore" in readme and "automatic maintenance" in readme
    brief = (ROOT / "AGENT-BRIEFING.md").read_text()
    assert "README.md#what-windows-can-reach-trust-model" in brief
