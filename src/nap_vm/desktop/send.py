# SPDX-License-Identifier: MIT
"""``nap-vm send``: copy files or folders into Windows, check them there, optionally run one.

Every transfer is staged first (``nap_vm.transfer``: exact bytes, a fresh
folder, a SHA-256 per file and a manifest). Then one PowerShell run inside
Windows (guest/scripts/verify-and-run.ps1) copies the staged folder from the
share drive into a NEW folder, hashes every file through a handle that denies
writers, compares the hashes with the manifest and, for ``--run``, starts the
installer from that folder while the handles are still held. Verification and
start are one step in Windows: no second lookup by path happens in between.

Destinations: ``--run`` (and ``nap-vm open``) use ``C:\\ProgramData\\nap-vm\\runs\\<id>``,
which only SYSTEM and Administrators may change; a plain ``send`` uses
``L:\\nap-vm-inbox\\<id>``. Existing folders are never reused or replaced.
The guest copies with ``Copy-Item``: sequential reads over virtiofs work, while
Windows paging reads of big files there fail ("Error performing inpage
operation" from big MSIs).
"""

from __future__ import annotations

import fnmatch
import hashlib
import shlex
import shutil
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from nap_vm import fx, owned, transfer
from nap_vm.desktop import open as win_open
from nap_vm.paths import applications_dir, bundle_dir
from nap_vm.units import nap_vm_exe, render_desktop_template

if TYPE_CHECKING:
    from nap_vm.transfer import Staged
    from nap_vm.vm.qemu import Share

INBOX = r"L:\nap-vm-inbox"
RUNS = r"C:\ProgramData\nap-vm\runs"
GUEST_SCRIPT = ("guest", "scripts", "verify-and-run.ps1")
HOLD_S = 20  # handles stay open this long after the start, while the installer opens its files
DESKTOP_ENTRIES = ("nap-vm-send.desktop", "nap-vm-install.desktop")
NAUTILUS_SCRIPT = "Send to Windows"
# --run in a sent folder: the first pattern with a match wins, shallowest path first.
INSTALLER_PATTERNS = ("setup.exe", "install*.exe", "*.msi")
# SHA-256 of guest/scripts/verify-and-run.ps1: the only script nap-vm runs to start a
# program; a changed copy in the installed bundle is refused (tests keep this in step).
GUEST_SCRIPT_SHA256 = "dff670f0b5d9cc8a370242eb1c84a31b09e85e0c08a3e9536c27fc19a4cb3e61"


def pick_installer(staged: Staged) -> str | None:
    """What ``send --run`` starts (a key of ``staged.files``): a Windows program itself, or in
    a folder the shallowest Setup.exe, then install*.exe, then *.msi (case-insensitive)."""
    names = sorted(staged.files, key=lambda p: (p.count("/"), p.lower()))
    if len(names) == 1 and names[0] == staged.name:
        try:
            win_open.runnable_kind(names[0])
        except RuntimeError:
            return None
        return names[0]
    for pattern in INSTALLER_PATTERNS:
        hit = next(
            (p for p in names if fnmatch.fnmatch(PurePosixPath(p).name.lower(), pattern)), None
        )
        if hit is not None:
            return hit
    return None


def guest_path(root: str, staged_id: str, rel: str) -> str:
    return "\\".join([root, staged_id, *PurePosixPath(rel).parts])


def guest_script(
    staged: Staged, src_guest: str, root: str, run_rel: str = "", extra: list[str] | None = None
) -> str:
    """The one PowerShell run that copies, verifies and (with ``run_rel``) starts.

    The script body is the shipped, hash-pinned verify-and-run.ps1; everything that comes
    from a file name or the user reaches it only as base64-decoded string data
    (``-Src``, ``-Run``, ``-RunArgs`` as an array). The script itself derives the program
    from the verified file and ``-Kind`` (exe or msi) and quotes the arguments: no
    command text is built from file names here."""
    raw = bundle_dir().joinpath(*GUEST_SCRIPT).read_bytes()
    if hashlib.sha256(raw).hexdigest() != GUEST_SCRIPT_SHA256:
        raise RuntimeError(
            f"{bundle_dir().joinpath(*GUEST_SCRIPT)} does not match the copy nap-vm shipped; "
            "reinstall nap-vm (./install.sh)"
        )
    body = raw.decode("utf-8")
    kind = win_open.runnable_kind(run_rel) if run_rel else ""
    s = win_open._str
    run_args = "@(" + ",".join(s(a) for a in (extra or [])) + ")"
    return (
        f"& {{\n{body}\n}} -Src {s(src_guest)} -Runs {s(root)} -Id '{staged.id}' "
        f"-ManifestSha '{staged.manifest_sha}' -Run {s(run_rel)} -Kind '{kind}' "
        f"-RunArgs {run_args} -HoldSeconds {HOLD_S if run_rel else 0}"
        + (" -Protect" if root == RUNS else "")
    )


def parse_result(staged: Staged, output: str, run: bool) -> int | None:
    """The guest's answer: ``ok <files>`` (and ``pid <n>`` after a start); anything else fails."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    if f"ok {len(staged.files)}" not in lines:
        raise transfer.TransferError(
            f"Windows did not confirm the copy ({output.strip()[:200]!r}); nothing started"
        )
    if not run:
        return None
    pid = next(
        (ln.split()[1] for ln in lines if ln.startswith("pid ") and ln.split()[1].isdigit()), None
    )
    if pid is None:
        raise transfer.TransferError(
            f"Windows did not report a started process ({output.strip()[:200]!r})"
        )
    return int(pid)


def check_runnable(staged: Staged, rel: str) -> None:
    """The file to start must start like what its name says (MZ for .exe, OLE for .msi)."""
    path = staged.root / rel
    with path.open("rb") as handle:
        head = handle.read(8)
    if not transfer.kind_ok(rel, head):
        raise transfer.TransferError(
            f"{rel}: the content is not a {PurePosixPath(rel).suffix} file; not started"
        )


def send_staged(
    staged: Staged,
    share: Share,
    cfg,  # noqa: ANN001 - Config
    *,
    run: bool,
    run_args: list[str] | None = None,
    run_rel: str | None = None,
    verb: str = "Sending",
) -> list[str]:
    """Copy ``staged`` into Windows and verify it there (VM started if needed); with ``run``,
    start ``run_rel`` (default: ``pick_installer``) in the same guest step. The staging folder
    on the host is removed afterwards either way."""
    target = (run_rel or pick_installer(staged)) if run else ""
    if run and not target:
        raise RuntimeError(f"{staged.name}: no installer (Setup.exe, install*.exe, *.msi) to run")
    root = RUNS if run else INBOX
    lines = []
    nid = win_open.send_notification(f"{verb} {transfer.describe(staged)} to Windows…", "")
    try:
        if target:
            if target not in staged.files:
                raise transfer.TransferError(f"{target} is not one of the staged files")
            check_runnable(staged, target)
        win_open.ready(cfg, share)
        script = guest_script(staged, win_open.to_guest(staged.root, share), root, target, run_args)
        pid = parse_result(staged, win_open._exec(script, 1800 + HOLD_S), run)
        folder = guest_path(root, staged.id, "")
        win_open.send_notification(
            f"Sent: {folder}", "checked (SHA-256) in Windows", replace_id=nid
        )
        lines.append(f"{folder}\\{staged.name} (SHA-256 checked in Windows)")
        if target:
            lines.append(f"run {guest_path(root, staged.id, target)} (pid {pid})")
            fx.log(f"started in the VM after verification: {target} pid {pid}")
    except Exception as exc:
        win_open.send_notification(
            f"{verb} {staged.name} failed", str(exc), urgency="critical", replace_id=nid
        )
        raise
    finally:
        transfer.discard(staged)
    return lines


def send(
    paths: list[Path], run: bool = False, dry_run: bool = False, run_args: list[str] | None = None
) -> list[str]:
    """Stage each path, copy and check it in Windows; ``run``: start each one's installer
    there. Returns the printed lines (the plan when ``dry_run``)."""
    from nap_vm.config import Config
    from nap_vm.vm import launcher, qemu

    cfg = Config.load()
    share = qemu.shares(cfg)[0]
    lines = []
    for raw in paths:
        path = raw.expanduser().absolute()
        root = RUNS if run else INBOX
        if dry_run or fx.DRY_RUN:
            lines.append(
                f"stage {path}, copy it to {root}\\<new>\\ and check its SHA-256 in Windows"
            )
            if run:
                lines.append(
                    "run its installer there after the check, in the same step (never on Linux)"
                )
            continue
        if run and not path.is_dir():
            win_open.runnable_kind(path.name)  # before anything is copied
        launcher.ensure_share(cfg)
        staged = transfer.stage(
            path,
            share.dir.resolve(),
            max_bytes=cfg.transfer.max_bytes(),
            max_files=cfg.transfer.max_files,
        )
        lines += send_staged(staged, share, cfg, run=run, run_args=run_args)
    return lines


def install_entries() -> list[Path]:
    """Install "Send to Windows" (any files/folders) and "Install in Windows" (installers)
    for Open With, plus the Scripts menu of Nautilus (Omarchy's file manager)."""
    out = []
    for name in DESKTOP_ENTRIES:
        text = (bundle_dir() / "data" / name).read_text(encoding="utf-8")
        dest = applications_dir() / name
        owned.write_text(dest, render_desktop_template(text))
        out.append(dest)
    if shutil.which("nautilus"):
        exe = shlex.quote(str(nap_vm_exe()))
        script = f'#!/bin/sh\n# Nautilus passes the selection as arguments.\nexec {exe} send "$@"\n'
        dest = applications_dir().parent / "nautilus" / "scripts" / NAUTILUS_SCRIPT
        owned.write_text(dest, script, 0o755)
        out.append(dest)
    return out
