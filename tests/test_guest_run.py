# SPDX-License-Identifier: MIT
"""Verify-and-run in the guest is one step on the same bytes (review R2-1, R2-4).

The guest script (guest/scripts/verify-and-run.ps1) copies a staged folder into a
new private folder, opens every file with a deny-write share mode, hashes the open
handles against the staged manifest, and only then starts the program while the
handles are held. These tests run the real script with PowerShell 7 when `pwsh` is
installed (the Windows-only ACL step is skipped off Windows)."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

from nap_vm import transfer
from nap_vm.desktop import send

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "guest" / "scripts" / "verify-and-run.ps1"
PWSH = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="pwsh not installed")


def _stage(tmp_path: Path, files: dict[str, bytes]) -> transfer.Staged:
    share = tmp_path / "share"
    top = share / "src" / "Bundle"
    for rel, data in files.items():
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        (top / rel).write_bytes(data)
    return transfer.stage(top, share.resolve(), max_bytes=1 << 30, max_files=transfer.MAX_FILES)


def _run(staged: transfer.Staged, runs: Path, run_rel: str = "", manifest_sha: str | None = None):
    starter = '{ param($FileName, $Arguments) "STARTED $FileName" }'
    kind = run_rel.rsplit(".", 1)[-1].lower() if run_rel else ""
    cmd = (
        f"& '{SCRIPT}' -Src '{staged.root}' -Runs '{runs}' -Id '{staged.id}' "
        f"-ManifestSha '{manifest_sha or staged.manifest_sha}' -Run '{run_rel}' "
        f"-Kind '{kind}' -HoldSeconds 0 -Starter {starter}"
    )
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=600)  # fmt: skip


def test_the_guest_script_exists_and_never_starts_by_a_second_path_lookup() -> None:
    text = SCRIPT.read_text()
    # every file is hashed from a handle that denies writers, and the handles live until after start
    assert "[IO.FileShare]::Read" in text and "ComputeHash($h)" in text
    assert text.index("ComputeHash") < text.index("& $Starter") < text.index("finally")
    assert (
        text.index("ComputeHash")
        < text.index("[Diagnostics.Process]::Start")
        < text.index("finally")
    )
    assert "Dispose()" in text[text.index("finally") :]


@needs_pwsh
def test_verified_bundle_starts_from_the_private_copy(tmp_path: Path) -> None:
    staged = _stage(tmp_path, {"Setup.exe": b"MZ setup", "data/a.msi": b"msi"})
    runs = tmp_path / "runs"
    done = _run(staged, runs, "Bundle/Setup.exe")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.split()
    assert "ok" in done.stdout and "STARTED" in done.stdout
    assert (runs / staged.id / "Bundle" / "Setup.exe").read_bytes() == b"MZ setup"
    assert lines.count("STARTED") == 1


@needs_pwsh
def test_a_changed_file_is_rejected_before_anything_starts(tmp_path: Path) -> None:
    staged = _stage(tmp_path, {"Setup.exe": b"MZ setup"})
    (staged.item / "Setup.exe").chmod(0o644)
    (staged.item / "Setup.exe").write_bytes(b"MZ swapped after staging")
    done = _run(staged, tmp_path / "runs", "Bundle/Setup.exe")
    assert done.returncode != 0 and "STARTED" not in done.stdout
    assert "does not match" in (done.stdout + done.stderr)


@needs_pwsh
def test_an_extra_file_or_a_forged_manifest_is_rejected(tmp_path: Path) -> None:
    staged = _stage(tmp_path, {"Setup.exe": b"MZ"})
    (staged.item / "planted.dll").write_bytes(b"x")
    done = _run(staged, tmp_path / "runs", "Bundle/Setup.exe")
    assert done.returncode != 0 and "STARTED" not in done.stdout
    staged2 = _stage(tmp_path / "b", {"Setup.exe": b"MZ"})
    done = _run(staged2, tmp_path / "runs", "Bundle/Setup.exe", manifest_sha="0" * 64)
    assert done.returncode != 0 and "STARTED" not in done.stdout


@needs_pwsh
def test_an_existing_destination_is_never_reused(tmp_path: Path) -> None:
    staged = _stage(tmp_path, {"Setup.exe": b"MZ"})
    (tmp_path / "runs" / staged.id).mkdir(parents=True)
    done = _run(staged, tmp_path / "runs", "Bundle/Setup.exe")
    assert done.returncode != 0 and "never reuses" in (done.stdout + done.stderr)


@needs_pwsh
def test_the_run_target_must_be_in_the_manifest(tmp_path: Path) -> None:
    staged = _stage(tmp_path, {"Setup.exe": b"MZ"})
    done = _run(staged, tmp_path / "runs", "Bundle/Other.exe")
    assert done.returncode != 0 and "STARTED" not in done.stdout


def test_send_with_run_verifies_and_starts_in_one_guest_step(tmp_path: Path, monkeypatch) -> None:
    from nap_vm.config import Config
    from nap_vm.desktop import open as win_open
    from nap_vm.vm import qemu

    share = qemu.Share("downloads", (tmp_path / "s").resolve(), "N", True)
    (tmp_path / "s").mkdir()
    scripts = []
    monkeypatch.setattr(win_open, "ready", lambda cfg, sh: None)
    monkeypatch.setattr(win_open, "_exec", lambda s, t=60: scripts.append(s) or "ok 1\npid 42\n")
    monkeypatch.setattr(
        "nap_vm.daemon.request", lambda *a, **k: pytest.fail("a second, path-based launch")
    )
    src = tmp_path / "s" / "Setup.exe"
    src.write_bytes(b"MZ")
    staged = transfer.stage(src, share.dir, max_bytes=1 << 20, max_files=10)
    lines = send.send_staged(staged, share, Config(), run=True)
    assert len(scripts) == 1 and "verify" in scripts[0].lower()
    assert any("pid 42" in line for line in lines)


@needs_pwsh
@pytest.mark.slow
def test_the_largest_allowed_folder_fits_the_guest_report(tmp_path: Path) -> None:
    """MAX_FILES files with long Windows-style names: the guest compares against the
    manifest itself and reports one bounded line, never one line per file."""
    long = ("Very Long Plugin Folder Name With Spaces " * 2).rstrip()
    files = {f"{long}/{n // 500:02d}/sample {n:05d}.wav": b"" for n in range(transfer.MAX_FILES)}
    staged = _stage(tmp_path, files)
    done = _run(staged, tmp_path / "runs")
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == f"ok {transfer.MAX_FILES}"
    assert len(done.stdout) < 100


def test_manifest_is_written_with_the_staging(tmp_path: Path) -> None:
    staged = _stage(tmp_path, {"Setup.exe": b"MZ"})
    manifest = staged.root / transfer.MANIFEST
    assert hashlib.sha256(manifest.read_bytes()).hexdigest() == staged.manifest_sha
    assert manifest.read_text().splitlines() == [
        f"{hashlib.sha256(b'MZ').hexdigest()}\tBundle/Setup.exe"
    ]
