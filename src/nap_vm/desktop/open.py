# SPDX-License-Identifier: MIT
"""``nap-vm open``: run a Windows program (.exe) or installer (.msi) in the guest.

Only these two types are started (v0.1): no batch file, script or app package, so no
command interpreter ever parses a file name (``runnable_kind``).

The file (or, for a Setup.exe next to .msi files, its folder: ``stage_source``)
is staged (``nap_vm.transfer``), copied to a new folder ``C:\\ProgramData\\nap-vm\\runs\\<id>``,
SHA-256-checked there and started in the same guest step (``nap_vm.desktop.send``). The
staging folder lives in the shared folder (``nap_vm.vm.qemu.shares``, read-only to
Windows by default). Whether the running VM has the share is read from its
virtiofsd processes, never probed in the guest. Errors go to a desktop
notification: file managers start this without a terminal.

Nothing here runs on the Linux host: the file is started inside the VM.
The agent runs elevated (scheduled task NapVmAgent, RunLevel Highest) and what it
starts inherits that High-integrity token: installers start without a UAC
prompt (a prompt would sit on the secure desktop, which WGC cannot capture).
"""

from __future__ import annotations

import base64
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from nap_vm import fx, owned
from nap_vm.desktop.notify import send_notification
from nap_vm.paths import applications_dir, bundle_dir
from nap_vm.units import render_desktop_template

if TYPE_CHECKING:
    from nap_vm.vm.qemu import Share

EXTENSIONS = (".exe", ".msi")
REFUSED_HINT = (
    "nap-vm only starts .exe and .msi files in Windows; batch files, scripts (.bat, .cmd, "
    ".ps1, .vbs, .js) and app packages are refused. `nap-vm send` without --run copies "
    "it into Windows without starting it"
)


def runnable_kind(name: str) -> str:
    """``exe`` or ``msi`` for a file nap-vm may start; RuntimeError (before anything is
    copied) for anything else, lookalike extensions included."""
    suffix = PurePosixPath(name).suffix
    if suffix.isascii() and suffix.lower() in EXTENSIONS:
        return suffix.lower()[1:]
    raise RuntimeError(f"{name}: {REFUSED_HINT}")


DESKTOP_ENTRY = "nap-vm-open.desktop"


def _str(text: str) -> str:
    """A PowerShell expression for ``text`` (base64: no quoting or codepage issues)."""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}')))"


def to_guest(path: Path, share: Share) -> str:
    """``share.dir/a/b.exe`` -> ``N:\\a\\b.exe``."""
    return "\\".join([f"{share.letter}:", *path.relative_to(share.dir.resolve()).parts])


def _wait_drive_script(letter: str) -> str:
    """The guest mounts the shares at boot (task NapVmShares): wait for it after a boot."""
    return (
        f"for ($i = 0; $i -lt 30 -and -not (Test-Path '{letter}:\\'); $i++) {{ Start-Sleep 1 }}\n"
        f"if (-not (Test-Path '{letter}:\\')) {{ throw '{letter}: is not mounted; run: nap-vm vm start' }}"
    )


def _exec(script: str, timeout_s: int = 60) -> str:
    from nap_vm import daemon

    result = daemon.exec(script, timeout_s)
    if not result.ok:
        raise RuntimeError((result.stderr or result.stdout or "guest exec failed").strip()[:500])
    return result.stdout


def _tilde(path: Path) -> str:
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def stage_source(path: Path, share_dir: Path) -> Path:
    """What ``nap-vm open`` copies before running ``path``: the folder of a Setup.exe + .msi
    bundle (the setup needs its .msi files), else the file alone. Never the shared folder
    or the home folder as a whole."""
    folder = path.parent
    if (
        path.suffix.lower() == ".exe"
        and folder not in (share_dir, Path.home())
        and any(p.suffix.lower() == ".msi" and p.is_file() for p in folder.iterdir())
    ):
        return folder
    return path


def ready(cfg, share: Share) -> None:  # noqa: ANN001 - Config, imported lazily
    """VM up (booted or resumed, agent linked) with ``share`` mounted at its letter."""
    from nap_vm.vm import launcher, qemu

    launcher.start(cfg)  # off: boot; paused: resume; then wait for the agent link
    running = qemu.running_shares().get(share.tag)
    if running is None or running.resolve() != share.dir.resolve():
        raise RuntimeError(
            f"{_tilde(share.dir)} is not shared in this Windows run; "
            "restart Windows once: nap-vm off && nap-vm vm start"
        )
    _exec(_wait_drive_script(share.letter))


def open_file(path: Path, dry_run: bool = False) -> str:
    """Start ``path`` in the guest (VM started or resumed first); returns the guest path.
    ``dry_run``: only describe the plan (no VM, no notification).

    One notification, "Opening X in Windows…", replaced by staging progress or the error."""
    if dry_run:
        return _open(path, 0, dry_run=True)
    title = f"Opening {path.name} in Windows…"
    nid = send_notification(title, "")
    try:
        return _open(path, nid)
    except Exception as exc:
        send_notification(title, f"Failed: {exc}", urgency="critical", replace_id=nid)
        raise


def _open(path: Path, nid: int, dry_run: bool = False) -> str:  # noqa: ARG001 - nid: kept for callers
    from nap_vm import transfer
    from nap_vm.config import Config
    from nap_vm.desktop import send
    from nap_vm.vm import launcher, qemu

    runnable_kind(path.name)  # before anything is copied
    path = path.expanduser().absolute()
    cfg = Config.load()
    share = qemu.shares(cfg)[0]
    src = stage_source(path, share.dir.resolve())
    rel = path.relative_to(src.parent).as_posix()
    if dry_run or fx.DRY_RUN:
        return (
            f"stage {src}, copy it to {send.RUNS}\\<new>\\ and check its SHA-256 in Windows\n"
            f"run {send.RUNS}\\<new>\\{rel.replace('/', chr(92))} after the check, in the same step"
        )
    launcher.ensure_share(cfg)
    staged = transfer.stage(
        src,
        share.dir.resolve(),
        max_bytes=cfg.transfer.max_bytes(),
        max_files=cfg.transfer.max_files,
    )
    send.send_staged(staged, share, cfg, run=True, run_rel=rel, verb="Opening")
    return send.guest_path(send.RUNS, staged.id, rel)


def _entry_text() -> str:
    return (bundle_dir() / "data" / DESKTOP_ENTRY).read_text(encoding="utf-8")


def mime_types() -> list[str]:
    """The entry's ``MimeType=`` list."""
    line = next(ln for ln in _entry_text().splitlines() if ln.startswith("MimeType="))
    return [m for m in line.removeprefix("MimeType=").split(";") if m]


def install_entry() -> Path:
    """Install ``nap-vm-open.desktop`` (NoDisplay: it shows in "Open With" only)."""
    dest = applications_dir() / DESKTOP_ENTRY
    owned.write_text(dest, render_desktop_template(_entry_text()))
    return dest


def set_default() -> None:
    """Make ``nap-vm-open.desktop`` the default handler for Windows programs."""
    install_entry()
    fx.run(["xdg-mime", "default", DESKTOP_ENTRY, *mime_types()], why="make it the default handler")
