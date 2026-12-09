# SPDX-License-Identifier: MIT
"""`nap-vm open`/`send`: launcher per extension, staged copies checked by SHA-256 in Windows."""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import pytest

from nap_vm import transfer
from nap_vm.desktop import open as win_open
from nap_vm.vm import qemu


@pytest.fixture(autouse=True)
def toasts(monkeypatch) -> list[tuple[str, str, str]]:
    sent: list[tuple[str, str, str]] = []

    def fake(title, body, urgency="normal", replace_id=0):
        sent.append((title, body, urgency))
        return 7

    monkeypatch.setattr(win_open, "send_notification", fake)
    return sent


def test_to_guest() -> None:
    share = qemu.Share("downloads", Path("/home/u/Downloads"), "N", False)
    assert win_open.to_guest(share.dir / "Setup 1.exe", share) == r"N:\Setup 1.exe"
    assert win_open.to_guest(share.dir / "x" / "a.exe", share) == r"N:\x\a.exe"


@pytest.mark.parametrize(
    ("name", "kind"),
    [("a.exe", "exe"), ("b.MSI", "msi"), ("c.bat", None), ("d.cmd", None), ("e.msix", None)],
)
def test_only_exe_and_msi_have_a_launch_kind(name: str, kind) -> None:
    if kind:
        assert win_open.runnable_kind(name) == kind
    else:
        with pytest.raises(RuntimeError, match=r"only starts \.exe and \.msi"):
            win_open.runnable_kind(name)


class Guest:
    """Fake guest for the one verify-and-run call: decodes its arguments, checks the staged
    manifest and every file's hash like the real script, records the start."""

    def __init__(self, share_dir: Path) -> None:
        self.share_dir = share_dir
        self.scripts: list[str] = []
        self.tamper = False
        self.made: list[str] = []
        self.started: list[dict] = []

    def __call__(self, script: str, timeout: int = 60) -> str:
        self.scripts.append(script)
        if "-ManifestSha" not in script:
            return "ok" if "'ok'" in script else ""
        src, runs, run, *run_args = [
            base64.b64decode(s).decode()
            for s in re.findall(r"FromBase64String\('([^']*)'\)", script)
        ]
        kind = re.search(r"-Kind '([a-z]*)'", script)[1]
        assert "-App" not in script and "-ArgLine" not in script
        ident = re.search(r"-Id '([0-9a-f]{16})'", script)[1]
        sha = re.search(r"-ManifestSha '([0-9a-f]{64})'", script)[1]
        assert (runs, ident) not in self.made, "a guest folder was reused"
        self.made.append((runs, ident))
        root = self.share_dir.joinpath(*src.split("\\")[1:])
        manifest = (root / transfer.MANIFEST).read_bytes()
        assert hashlib.sha256(manifest).hexdigest() == sha
        lines = [ln.split("\t") for ln in manifest.decode().splitlines()]
        for digest, rel in lines:
            got = hashlib.sha256((root / rel).read_bytes()).hexdigest()
            if self.tamper or got != digest:
                raise RuntimeError(f"{rel} does not match what the host staged; nothing started")
        out = f"ok {len(lines)}\n"
        if run:
            self.started.append(
                {"run": run, "kind": kind, "args": run_args, "protect": "-Protect" in script}
            )
            out += "pid 7\n"
        return out


def _vm(monkeypatch, tmp_path: Path, running: dict[str, Path]) -> tuple[Guest, list[dict]]:
    shares = [qemu.Share("downloads", (tmp_path / "dl"), "N", True)]
    monkeypatch.setattr(qemu, "shares", lambda cfg: shares)
    monkeypatch.setattr("nap_vm.vm.launcher.start", lambda cfg: None)
    monkeypatch.setattr("nap_vm.vm.launcher.ensure_share", lambda cfg: tmp_path / "dl")
    monkeypatch.setattr(qemu, "running_shares", lambda: running)
    (tmp_path / "dl").mkdir()
    guest = Guest((tmp_path / "dl").resolve())
    monkeypatch.setattr(win_open, "_exec", guest)
    monkeypatch.setattr("nap_vm.daemon.request", lambda *a, **k: pytest.fail("path-based launch"))
    return guest, guest.started


def _ids(text: str) -> str:
    return re.sub(r"\\[0-9a-f]{16}\\", r"\\<id>\\", text)


def test_open_copies_checks_and_runs_the_file_in_one_guest_step(
    tmp_path: Path, monkeypatch, toasts
) -> None:
    guest, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "dl"})
    exe = tmp_path / "dl" / "a b.exe"
    exe.write_bytes(b"MZ")
    exe.chmod(0o644)
    got = win_open.open_file(exe)
    assert _ids(got) == r"C:\ProgramData\nap-vm\runs\<id>\a b.exe"
    assert runs == [{"run": "a b.exe", "kind": "exe", "args": [], "protect": True}]
    assert len([s for s in guest.scripts if "-ManifestSha" in s]) == 1
    assert toasts[0] == ("Opening a b.exe in Windows…", "", "normal")
    assert not (tmp_path / "dl" / transfer.STAGING).exists()  # staging removed afterwards
    assert exe.stat().st_mode & 0o777 == 0o644


def test_open_works_for_files_outside_the_shared_folder(tmp_path: Path, monkeypatch) -> None:
    _, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "dl"})
    exe = tmp_path / "elsewhere.exe"
    exe.write_bytes(b"MZ")
    assert _ids(win_open.open_file(exe)).endswith(r"\<id>\elsewhere.exe")
    assert len(runs) == 1


def test_open_starts_nothing_when_the_copy_in_windows_differs(
    tmp_path: Path, monkeypatch, toasts
) -> None:
    guest, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "dl"})
    guest.tamper = True
    exe = tmp_path / "dl" / "a.exe"
    exe.write_bytes(b"MZ")
    with pytest.raises(RuntimeError, match="does not match"):
        win_open.open_file(exe)
    assert not runs and toasts[-1][2] == "critical"
    assert not (tmp_path / "dl" / transfer.STAGING).exists()


def test_open_refuses_a_fake_exe(tmp_path: Path, monkeypatch) -> None:
    guest, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "dl"})
    exe = tmp_path / "dl" / "a.exe"
    exe.write_text("#!/bin/sh\necho not windows\n")
    with pytest.raises(transfer.TransferError, match="not a .exe file"):
        win_open.open_file(exe)
    assert not runs and not any("-ManifestSha" in s for s in guest.scripts)


def test_open_asks_for_a_restart_when_the_vm_lacks_the_share(
    tmp_path: Path, monkeypatch, toasts
) -> None:
    _, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "other"})
    exe = tmp_path / "dl" / "a.exe"
    exe.write_bytes(b"MZ")
    with pytest.raises(RuntimeError, match="restart Windows once: nap-vm off && nap-vm vm start"):
        win_open.open_file(exe)
    assert "Failed:" in toasts[-1][1] and not runs


def test_entry_mime_types_and_install() -> None:
    types = win_open.mime_types()
    assert {"application/x-msdownload", "application/x-msi"} <= set(types)
    assert not any("bat" in t or "msix" in t or "appx" in t for t in types)
    text = win_open.install_entry().read_text()
    assert re.search(r"^Exec=/\S+ open %f$", text, re.M) and "NoDisplay=true" in text


def test_open_rejects_non_windows_files(tmp_path: Path) -> None:
    doc = tmp_path / "notes.txt"
    doc.write_text("x")
    with pytest.raises(RuntimeError, match=r"only starts \.exe and \.msi"):
        win_open.open_file(doc)


def _notator(tmp_path: Path) -> Path:
    bundle = tmp_path / "dl" / "Notator_Installer" / "Notator"
    (bundle / "Additional Content").mkdir(parents=True)
    (bundle / "Setup.exe").write_bytes(b"MZ")
    (bundle / "Notator6.msi").write_bytes(b"x" * 2**20)
    (bundle / "Additional Content" / "install_extra.exe").write_bytes(b"MZ")
    return bundle


def test_stage_source(tmp_path: Path) -> None:
    dl = tmp_path / "dl"
    bundle = _notator(tmp_path)
    assert win_open.stage_source(bundle / "Setup.exe", dl) == bundle  # Setup.exe + .msi
    assert win_open.stage_source(bundle / "Notator6.msi", dl) == bundle / "Notator6.msi"
    (dl / "a.exe").write_bytes(b"MZ")
    (dl / "b.msi").write_bytes(b"x")
    assert win_open.stage_source(dl / "a.exe", dl) == dl / "a.exe"  # never the whole share
    (dl / "c.bat").write_bytes(b"x")
    assert win_open.stage_source(dl / "c.bat", dl) == dl / "c.bat"


def test_open_stages_a_bundle_and_runs_it_after_the_check(
    tmp_path: Path, monkeypatch, toasts
) -> None:
    guest, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "dl"})
    bundle = _notator(tmp_path)
    plan = win_open.open_file(bundle / "Setup.exe", dry_run=True)
    assert plan.splitlines() == [
        f"stage {bundle}, copy it to C:\\ProgramData\\nap-vm\\runs\\<new>\\ and check its SHA-256 in Windows",
        r"run C:\ProgramData\nap-vm\runs\<new>\Notator\Setup.exe after the check, in the same step",
    ]
    assert not guest.scripts and not toasts
    got = win_open.open_file(bundle / "Setup.exe")
    assert _ids(got) == r"C:\ProgramData\nap-vm\runs\<id>\Notator\Setup.exe"
    assert runs[0]["run"] == "Notator/Setup.exe" and runs[0]["kind"] == "exe"


def test_the_guest_call_carries_the_staged_manifest_digest(tmp_path: Path) -> None:
    from nap_vm.desktop import send

    s = _staged(tmp_path, {"B/Setup.exe": b"MZ"})
    script = send.guest_script(s, r"N:\.nap-vm-transfer\x", send.RUNS, "Top/B/Setup.exe")
    assert f"-ManifestSha '{s.manifest_sha}'" in script and f"-Id '{s.id}'" in script
    assert script.rstrip().endswith("-Protect") and "-HoldSeconds 20" in script
    plain = send.guest_script(s, r"N:\.nap-vm-transfer\x", send.INBOX)
    assert not plain.rstrip().endswith("-Protect") and plain.rstrip().endswith("-HoldSeconds 0")


def _staged(tmp_path: Path, files: dict[str, bytes]) -> transfer.Staged:
    share = tmp_path / f"share{len(list(tmp_path.glob('share*')))}"
    share.mkdir()
    top = share / "Top"
    for rel, data in files.items():
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        (top / rel).write_bytes(data)
    return transfer.stage(top, share.resolve(), max_bytes=1 << 30, max_files=100)


def test_pick_installer(tmp_path: Path) -> None:
    from nap_vm.desktop import send

    s = _staged(tmp_path, {"B/Setup.exe": b"MZ", "B/extra/install_x.exe": b"MZ", "B/a.msi": b"m"})
    assert send.pick_installer(s) == "Top/B/Setup.exe"
    s = _staged(tmp_path, {"B/extra/install_x.exe": b"MZ", "B/a.msi": b"m"})
    assert send.pick_installer(s) == "Top/B/extra/install_x.exe"
    s = _staged(tmp_path, {"B/a.msi": b"m", "B/readme.txt": b"t"})
    assert send.pick_installer(s) == "Top/B/a.msi"
    s = _staged(tmp_path, {"B/readme.txt": b"t"})
    assert send.pick_installer(s) is None


def test_the_guests_answer_must_confirm_every_file(tmp_path: Path) -> None:
    from nap_vm.desktop import send

    s = _staged(tmp_path, {"a.exe": b"MZ", "d/b.msi": b"m"})
    assert send.parse_result(s, "ok 2\npid 9\n", run=True) == 9
    with pytest.raises(transfer.TransferError, match="did not confirm"):
        send.parse_result(s, "ok 1\npid 9\n", run=True)
    with pytest.raises(transfer.TransferError, match="did not report a started process"):
        send.parse_result(s, "ok 2\n", run=True)


def test_send_copies_checks_and_runs(tmp_path: Path, monkeypatch, toasts) -> None:
    from nap_vm.desktop import send

    guest, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "dl"})
    top = _notator(tmp_path).parent
    dry = send.send([top], run=True, dry_run=True)
    assert dry[0].startswith(f"stage {top}, copy it to C:\\ProgramData\\nap-vm\\runs\\<new>")
    assert not guest.scripts
    lines = send.send([top], run=True)
    assert (
        _ids(lines[0])
        == r"C:\ProgramData\nap-vm\runs\<id>\Notator_Installer (SHA-256 checked in Windows)"
    )
    assert (
        _ids(lines[1])
        == r"run C:\ProgramData\nap-vm\runs\<id>\Notator_Installer\Notator\Setup.exe (pid 7)"
    )
    send.send([top])  # a plain send goes to L:, unprotected, nothing started
    assert guest.made[-1][0] == r"L:\nap-vm-inbox" and len(runs) == 1
    assert len(set(guest.made)) == 2
    assert not (tmp_path / "dl" / transfer.STAGING).exists()


def test_send_refuses_a_tree_with_a_symlink_to_host_data(tmp_path: Path, monkeypatch) -> None:
    from nap_vm.desktop import send

    guest, runs = _vm(monkeypatch, tmp_path, {"downloads": tmp_path / "dl"})
    top = _notator(tmp_path).parent
    (tmp_path / "id_ed25519").write_text("private key")
    (top / "key").symlink_to(tmp_path / "id_ed25519")
    with pytest.raises(transfer.TransferError, match="symlink"):
        send.send([top])
    assert not guest.scripts and not runs


def test_send_entries_install(monkeypatch) -> None:
    from nap_vm.desktop import send

    monkeypatch.setattr(send.shutil, "which", lambda name: "/usr/bin/nautilus")
    installed = send.install_entries()
    paths = {p.name: p for p in installed if "kio" not in p.parts}
    text = paths["nap-vm-send.desktop"].read_text()
    assert re.search(r"^Exec=/\S+ send %F$", text, re.M) and "inode/directory;" in text
    install = paths["nap-vm-install.desktop"].read_text()
    assert re.search(r"^Exec=/\S+ send --run %f$", install, re.M)
    assert set(win_open.mime_types()) <= set(re.search("MimeType=(.*)", install)[1].split(";"))
    script = paths[send.NAUTILUS_SCRIPT]
    assert script.parent.name == "scripts" and script.stat().st_mode & 0o111
    assert re.search(r'^exec /\S+ send "\$@"$', script.read_text(), re.M)
    assert not any("kio" in p.parts for p in installed)
