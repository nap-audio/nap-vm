# SPDX-License-Identifier: MIT
"""Auto-install of downloads: opt-in, asks about exact staged bytes, runs only in the VM."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from nap_vm import fx, transfer, watch
from nap_vm.config import Config


def _cfg(tmp_path: Path, enabled: bool = True) -> Config:
    cfg = Config()
    cfg.vm.downloads_share = str(tmp_path / "dl")
    (tmp_path / "dl").mkdir(exist_ok=True)
    cfg.auto_install.enabled = enabled
    return cfg


MSI = bytes.fromhex("d0cf11e0a1b11ae1")


def _old(path: Path, data: bytes = b"MZ") -> Path:
    path.write_bytes(data)
    past = time.time() - 60
    os.utime(path, (past, past))
    return path


def test_off_by_default_does_nothing(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, enabled=False)
    _old(Path(cfg.vm.downloads_share) / "x.exe")
    sent = []
    assert watch.once(cfg, prompt=lambda s: True, deliver=lambda *a, **k: sent.append(a)) == [
        "auto-install is off ([auto_install] enabled = false)"
    ]
    assert sent == []
    assert Config().auto_install.enabled is False


def test_only_finished_exe_and_msi_are_offered(tmp_path: Path) -> None:
    dl = _cfg(tmp_path).vm.downloads_share
    d = Path(dl)
    _old(d / "Setup.EXE")
    _old(d / "plugin.msi")
    _old(d / "notes.txt")
    _old(d / "empty.exe", b"")
    _old(d / "partial.exe")
    _old(d / "partial.exe.part")
    (d / "fresh.exe").write_bytes(b"MZ")  # just written: still settling
    (d / "link.exe").symlink_to(d / "plugin.msi")
    (d / "sub").mkdir()
    _old(d / "sub" / "deep.exe")
    ready, settling = watch.candidates(d, {})
    assert [p.name for p in ready] == ["Setup.EXE", "plugin.msi"]
    assert sorted(p.name for p in settling) == ["empty.exe", "fresh.exe", "partial.exe"]


def _deliver(log: list):
    def deliver(staged, share, cfg, run=False, **kw):
        log.append((staged.name, staged.item.read_bytes(), dict(staged.files), run))
        transfer.discard(staged)
        return ["sent"]

    return deliver


def test_declined_files_are_asked_once_and_accepted_ones_run_in_the_vm(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    d = Path(cfg.vm.downloads_share)
    _old(d / "yes.exe")
    no = _old(d / "no.msi", MSI)
    asked, sent = [], []

    def prompt(staged) -> bool:
        asked.append(staged.name)
        return staged.name == "yes.exe"

    watch.once(cfg, prompt=prompt, deliver=_deliver(sent), sleep=lambda s: None)
    assert asked == ["no.msi", "yes.exe"]
    assert [(n, b, r) for n, b, _, r in sent] == [("yes.exe", b"MZ", True)]
    watch.once(cfg, prompt=prompt, deliver=_deliver(sent), sleep=lambda s: None)
    assert asked == ["no.msi", "yes.exe"]  # never asked twice
    _old(no, MSI + b"new version")
    watch.once(cfg, prompt=prompt, deliver=_deliver(sent), sleep=lambda s: None)
    assert asked[-1] == "no.msi"  # a changed file is a new download
    assert not (d / transfer.STAGING).exists()  # declined copies are removed


def test_consent_binds_to_the_staged_bytes_not_the_name(tmp_path: Path) -> None:
    """The file is swapped while the question is open: what runs is what was shown."""
    cfg = _cfg(tmp_path)
    f = _old(Path(cfg.vm.downloads_share) / "plugin.exe", b"MZ the real installer")
    shown, sent = [], []

    def prompt(staged) -> bool:
        shown.append(dict(staged.files))
        f.write_bytes(b"MZ swapped while you looked")  # replaced inside the share
        return True

    watch.once(cfg, prompt=prompt, deliver=_deliver(sent), sleep=lambda s: None)
    assert sent[0][1] == b"MZ the real installer"
    assert (
        sent[0][2]
        == shown[0]
        == {"plugin.exe": hashlib.sha256(b"MZ the real installer").hexdigest()}
    )


def test_a_fake_installer_or_a_link_is_never_offered(tmp_path: Path, tmp_path_factory) -> None:
    cfg = _cfg(tmp_path)
    d = Path(cfg.vm.downloads_share)
    _old(d / "script.exe", b"#!/bin/sh\nrm -rf ~\n")
    other = tmp_path_factory.mktemp("o") / "real.exe"
    other.write_bytes(b"MZ")
    (d / "link.exe").symlink_to(other)
    lines = watch.once(
        cfg,
        prompt=lambda s: pytest.fail("asked"),
        deliver=lambda *a, **k: pytest.fail("sent"),
        sleep=lambda s: None,
    )
    assert lines == ["not offered: script.exe: not really a .exe file; not offered"]
    assert not (d / transfer.STAGING).exists()


def test_the_question_shows_size_and_sha256(monkeypatch, tmp_path: Path) -> None:
    import subprocess as sp

    calls = []
    monkeypatch.setattr(
        watch.subprocess,
        "run",
        lambda argv, **kw: calls.append(argv) or sp.CompletedProcess(argv, 0, "skip\n", ""),
    )
    staged = transfer.Staged(tmp_path, "a.exe", {"a.exe": "ab" * 32}, 3 * 2**20)
    assert watch.ask(staged) is False
    assert "3.0 MB, SHA-256 abababababababab…" in calls[0][-1]


def test_waits_for_a_settling_download(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    f = Path(cfg.vm.downloads_share) / "late.exe"
    f.write_bytes(b"MZ")
    slept = []

    def sleep(s: float) -> None:
        slept.append(s)
        past = time.time() - 60
        os.utime(f, (past, past))

    asked = []
    watch.once(cfg, prompt=lambda s: asked.append(s.name) or False, deliver=None, sleep=sleep)
    assert slept and asked == ["late.exe"]


def test_dry_run_asks_nobody_and_remembers_nothing(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path)
    _old(Path(cfg.vm.downloads_share) / "a.exe")
    monkeypatch.setattr(fx, "DRY_RUN", True)
    lines = watch.once(cfg, prompt=lambda s: pytest.fail("asked in a dry-run"), deliver=None)
    assert lines == ["would stage a.exe and ask: install it in Windows?"]
    assert not watch.seen_path().exists()


def test_watch_dir_must_be_absolute(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.auto_install.watch_dir = str(tmp_path / "elsewhere")
    assert watch.watch_dir(cfg) == tmp_path / "elsewhere"  # files are staged, so any folder
    cfg.auto_install.watch_dir = "relative"
    with pytest.raises(RuntimeError, match="absolute"):
        watch.watch_dir(cfg)


def test_ask_needs_an_explicit_install_click(monkeypatch, tmp_path: Path) -> None:
    import subprocess as sp

    answers = iter([sp.CompletedProcess([], 0, "install\n", ""), sp.CompletedProcess([], 0, "skip\n", ""),
                    sp.CompletedProcess([], 0, "\n", ""), sp.CompletedProcess([], 2, "", "unknown option")])  # fmt: skip
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return next(answers) if "--wait" in argv else sp.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(watch.subprocess, "run", run)
    f = transfer.Staged(tmp_path, "<b>x.exe", {"<b>x.exe": "0" * 64}, 2)
    assert watch.ask(f) is True
    assert watch.ask(f) is False
    assert watch.ask(f) is False  # notification dismissed
    assert watch.ask(f) is False  # no action support: only a hint, never an install
    assert "&lt;b&gt;x.exe" in calls[0][-2]


def test_units_watch_the_folder(tmp_path: Path, monkeypatch) -> None:
    from nap_vm.paths import systemd_user_dir

    ran = []
    monkeypatch.setattr(fx, "run", lambda argv, **kw: ran.append(argv))
    cfg = _cfg(tmp_path)
    watch.install_units(cfg)
    path_unit = (systemd_user_dir() / "nap-vm-watch.path").read_text()
    assert f"PathChanged={tmp_path / 'dl'}" in path_unit
    assert ["systemctl", "--user", "enable", "--now", "nap-vm-watch.path"] in ran
    watch.remove_units()
    assert not (systemd_user_dir() / "nap-vm-watch.path").exists()
