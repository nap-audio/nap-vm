# SPDX-License-Identifier: MIT
"""v0.1 starts only .exe and .msi in Windows, as typed launches (review R3-B1).

No shell ever parses a staged file name: the guest script derives the program from the
verified file (the .exe itself, or msiexec with an argument list for an .msi) and builds
the command line itself with CommandLineToArgvW quoting. Batch files, scripts, app
packages and anything else are refused before anything is copied."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from nap_vm import transfer
from nap_vm.desktop import open as win_open
from nap_vm.desktop import send
from nap_vm.vm import qemu

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "guest" / "scripts" / "verify-and-run.ps1"
PWSH = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="pwsh not installed")

REFUSED = [
    "Setup.bat",
    "run.CMD",
    "install.ps1",
    "x.vbs",
    "x.js",
    "app.msix",
    "app.appx",
    "readme.txt",
    "Setup.\u0435\u0445\u0435",  # Cyrillic "exe" lookalike
    "Setup\uff0eexe",  # fullwidth dot
    "Setup.exe\u200b",  # zero-width space after the extension
    "Setup.exe.bat",
]
HOSTILE_OK = [
    "R&D.exe",
    "x^y.exe",
    "%PATH%.exe",
    "it's.exe",
    "a&calc&.msi",
    "\u00fc & \u00f1 (1).msi",
    "!x!.exe",
]


@pytest.fixture
def no_copy(monkeypatch, tmp_path: Path):
    share = qemu.Share("downloads", tmp_path / "share", "N", True)
    monkeypatch.setattr(qemu, "shares", lambda cfg: [share])
    monkeypatch.setattr("nap_vm.vm.launcher.ensure_share", lambda cfg: pytest.fail("share touched"))
    monkeypatch.setattr(transfer, "stage", lambda *a, **k: pytest.fail("copied"))
    monkeypatch.setattr(win_open, "send_notification", lambda *a, **k: 1)
    return share


@pytest.mark.parametrize("name", REFUSED)
def test_send_run_refuses_anything_but_exe_and_msi_before_copying(
    tmp_path: Path, no_copy, name: str
) -> None:
    f = tmp_path / name
    f.write_bytes(b"MZ echo hi")
    with pytest.raises(RuntimeError, match=r"only starts \.exe and \.msi"):
        send.send([f], run=True)


@pytest.mark.parametrize("name", REFUSED)
def test_open_refuses_anything_but_exe_and_msi_before_copying(
    tmp_path: Path, no_copy, name: str
) -> None:
    f = tmp_path / name
    f.write_bytes(b"MZ echo hi")
    with pytest.raises(RuntimeError, match=r"only starts \.exe and \.msi"):
        win_open.open_file(f)


def test_a_folder_with_only_a_batch_installer_has_nothing_to_run(tmp_path: Path) -> None:
    top = tmp_path / "share" / "Bundle"
    top.mkdir(parents=True)
    (top / "Setup.bat").write_bytes(b"@echo off")
    (top / "install.cmd").write_bytes(b"@echo off")
    staged = transfer.stage(top, (tmp_path / "share").resolve(), max_bytes=1 << 20, max_files=10)
    assert send.pick_installer(staged) is None


def test_the_desktop_entries_offer_no_scripts_or_packages() -> None:
    for name in ("nap-vm-open.desktop", "nap-vm-install.desktop"):
        text = (ROOT / "data" / name).read_text()
        for mime in ("x-bat", "msdos-batch", "msdos-program", "msix", "appx"):
            assert mime not in text, (name, mime)


def _staged_one(tmp_path: Path, name: str) -> transfer.Staged:
    share = tmp_path / "share"
    share.mkdir(exist_ok=True)
    src = tmp_path / "in" / name
    src.parent.mkdir(exist_ok=True)
    src.write_bytes(b"MZ" if name.lower().endswith(".exe") else bytes.fromhex("d0cf11e0a1b11ae1"))
    return transfer.stage(src, share.resolve(), max_bytes=1 << 20, max_files=10)


@pytest.mark.parametrize("name", HOSTILE_OK)
def test_hostile_names_reach_the_guest_only_as_data(tmp_path: Path, name: str) -> None:
    staged = _staged_one(tmp_path, name)
    script = send.guest_script(staged, r"N:\.nap-vm-transfer\x", send.RUNS, name, ["a b", "x&y"])
    call = script[script.rindex("\n}") :]  # the parameters after the pinned script body
    assert name not in call  # only base64
    kind = "msi" if name.endswith(".msi") else "exe"
    assert f"-Kind '{kind}'" in call
    assert "-App" not in call and "-ArgLine" not in call
    body = SCRIPT.read_text().lower()
    for word in ("cmd.exe", "cmd /c", "invoke-expression", "iex ", "useshellexecute = $true"):
        assert word not in body


def test_the_guest_script_is_pinned_by_its_hash(tmp_path: Path, monkeypatch) -> None:
    assert hashlib.sha256(SCRIPT.read_bytes()).hexdigest() == send.GUEST_SCRIPT_SHA256
    fake = tmp_path / "bundle"
    (fake / "guest" / "scripts").mkdir(parents=True)
    (fake / "guest" / "scripts" / "verify-and-run.ps1").write_text(
        SCRIPT.read_text() + "\nStart-Process cmd.exe\n"
    )
    monkeypatch.setattr(send, "bundle_dir", lambda: fake)
    staged = _staged_one(tmp_path, "Setup.exe")
    with pytest.raises(RuntimeError, match="does not match"):
        send.guest_script(staged, r"N:\x", send.RUNS, "Setup.exe")


@pytest.mark.parametrize("name", ["new\nline.exe", "a|b.exe", 'q"uote.exe', "a<b>.msi"])
def test_names_windows_cannot_hold_are_refused_before_anything_runs(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(transfer.TransferError, match="does not allow"):
        _staged_one(tmp_path, name)


def _run_typed(staged: transfer.Staged, runs: Path, rel: str, kind: str, extra: list[str]):
    """The real script under PowerShell 7 with a Starter that records what would start."""
    starter = "{ param($FileName, $Arguments) ConvertTo-Json -Compress @($FileName, $Arguments) }"
    s = win_open._str
    args = "@(" + ",".join(s(a) for a in extra) + ")" if extra else "@()"
    cmd = (
        f"& '{SCRIPT}' -Src {s(str(staged.root))} -Runs {s(str(runs))} -Id '{staged.id}' "
        f"-ManifestSha '{staged.manifest_sha}' -Run {s(rel)} -Kind '{kind}' -RunArgs {args} "
        f"-HoldSeconds 0 -Starter {starter}"
    )
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=120)  # fmt: skip


@needs_pwsh
@pytest.mark.parametrize("name", HOSTILE_OK)
def test_the_guest_starts_exactly_the_verified_file_with_an_argument_list(
    tmp_path: Path, name: str
) -> None:
    staged = _staged_one(tmp_path, name)
    runs = tmp_path / "runs"
    kind = "msi" if name.endswith(".msi") else "exe"
    done = _run_typed(staged, runs, name, kind, ["a b", "x&y", 'q"z', "", "%PATH%"])
    assert done.returncode == 0, done.stderr
    line = next(ln for ln in done.stdout.splitlines() if ln.startswith("["))
    program, arguments = json.loads(line)
    target = str(runs / staged.id / name)
    extra = '"a b" "x&y" "q\\"z" "" "%PATH%"'
    if kind == "exe":
        assert program == target and arguments == extra
    else:
        assert program.lower().endswith("msiexec.exe") and name not in program
        assert arguments == f'/i "{target}" {extra}'


@needs_pwsh
def test_the_guest_refuses_a_kind_that_does_not_match_the_file(tmp_path: Path) -> None:
    staged = _staged_one(tmp_path, "Setup.exe")
    done = _run_typed(staged, tmp_path / "runs", "Setup.exe", "msi", [])
    assert done.returncode != 0 and "[" not in done.stdout
    staged = _staged_one(tmp_path, "x.msi")
    done = _run_typed(staged, tmp_path / "runs2", "x.msi", "bat", [])
    assert done.returncode != 0 and "[" not in done.stdout


def test_doctor_and_readme_say_what_is_started(capsys) -> None:
    from nap_vm import cli

    cli.main(["doctor"])
    assert "starts only .exe and .msi" in capsys.readouterr().out
    readme = (ROOT / "README.md").read_text()
    assert "nap-vm starts only\n  `.exe` and `.msi` files" in readme
