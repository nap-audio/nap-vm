# SPDX-License-Identifier: MIT
"""VM lifecycle on top of ``nap_vm.vm.qemu``: unit install, start/wait, console hint."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from nap_vm import fx, owned
from nap_vm.config import Config
from nap_vm.paths import bundle_dir, systemd_user_dir
from nap_vm.token import token_path
from nap_vm.units import render_unit
from nap_vm.vm import qemu

START_TIMEOUT_S = 300


class VmError(RuntimeError):
    pass


def unit_path() -> Path:
    return systemd_user_dir() / qemu.UNIT


def daemon_dropin(cfg: Config) -> str:
    """nap-vmd.service drop-in carrying the config values the daemon reads from env.

    ``NAP_VM_SHARES`` (``N=/home/u/Downloads``) maps clipboard files between host
    paths and the guest's share drive."""
    vm = cfg.vm
    shares = ";".join(f"{s.letter}={s.dir.resolve()}" for s in qemu.shares(cfg))
    quoted = shares.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return (
        f"[Service]\nEnvironment=NAP_VM_IDLE_PAUSE_S={vm.idle_pause_s}\n"
        f"Environment=NAP_VM_RAM_GB={vm.ram_gb}\n"
        f'Environment="NAP_VM_SHARES={quoted}"\n'
        f'Environment="NAP_VM_TOKEN_FILE={_unit_quote(str(token_path()))}"\n'
    )


def _unit_quote(value: str) -> str:
    """A value inside a double-quoted systemd ``Environment=`` assignment."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def write_daemon_dropin(cfg: Config, unit_dir: Path | None = None) -> bool:
    """Write nap-vmd.service.d/nap-vm.conf; True when it changed (caller daemon-reloads)."""
    dest = (unit_dir or unit_path().parent) / "nap-vmd.service.d" / "nap-vm.conf"
    return owned.write_text(dest, daemon_dropin(cfg)) in (owned.CREATED, owned.UPDATED)


def install_unit(cfg: Config) -> bool:
    """Install/update the VM user unit and nap-vmd's drop-in, daemon-reload; True when changed."""
    template = (bundle_dir() / "data" / "systemd" / qemu.UNIT).read_text(encoding="utf-8")
    changed = owned.write_text(unit_path(), render_unit(template)) in (owned.CREATED, owned.UPDATED)
    changed = write_daemon_dropin(cfg) or changed
    if changed:
        fx.run(["systemctl", "--user", "daemon-reload"], why="load the changed units", timeout=30)
    return changed


def _remove_install_media(vm_dir: Path) -> None:
    """Delete the install media nap-vm wrote (it holds secrets), checked by identity;
    a file nap-vm did not write there is left alone and mentioned."""
    from nap_vm import firstrun, safedelete

    path = vm_dir / "unattend.iso"
    if not os.path.lexists(path):
        return
    ident = firstrun.owned_ident(vm_dir, "unattend.iso")
    try:
        if ident is None:
            raise safedelete.NotOurs(f"{path}: not written by nap-vm install")
        safedelete.remove(path, ident)
        firstrun.forget(vm_dir, "unattend.iso")
    except (safedelete.NotOurs, OSError) as exc:
        fx.say(f"left {path} in place: {exc}")


def ensure_share(cfg: Config) -> Path:
    """The shared folder exists: nap-vm's own one is created (and removed by ``uninstall``
    only while empty); a folder you configured must already exist."""
    path = qemu.downloads_share(cfg)
    if not cfg.vm.downloads_share:
        if owned.own_dir(path) == owned.SKIP_FOREIGN:
            raise VmError(
                f"{path} is in the way (not a folder nap-vm made); move it or set [vm] downloads_share"
            )
    elif not path.is_dir():
        raise VmError(f"[vm] downloads_share {path} does not exist")
    return path


def start(cfg: Config, *, wait: bool = True, timeout: float = START_TIMEOUT_S) -> None:
    """Start the unit (QEMU's ``exec-qemu`` entry point creates the /dev/shm/nap-vm files) and wait for the agent."""
    vm_dir = cfg.vm.vm_dir()
    if not (vm_dir / "data.img").is_file():
        raise VmError(f"no Windows VM in {vm_dir}; run `nap-vm install --iso PATH` first")
    install_unit(cfg)
    st = qemu.state()
    if st == "off":
        _remove_install_media(vm_dir)  # holds key, password, token
        ensure_share(cfg)  # virtiofsd needs the folder
        ident = qemu.ensure_library_image(cfg)  # before boot: argv only attaches existing images
        if ident is not None:
            from nap_vm import firstrun

            firstrun.record_library(vm_dir, qemu.library_disk_path(cfg), ident)
    if st == "paused":
        resume()
    elif st == "off":
        qemu.start()
    if wait:
        wait_for_agent(cfg, timeout)


def resume() -> None:
    """``cont`` a paused VM; nap-vmd resyncs the guest clock, which stood still meanwhile."""
    from nap_vm import daemon

    qemu.resume()
    daemon.wake()


def wait_for_agent(cfg: Config, timeout: float) -> None:
    """Rust agent readiness: nap-vmd reports its agent link up. Fails fast when nap-vmd
    refuses the agent (protocol mismatch) or the VM unit died."""
    from nap_vm import daemon

    try:
        daemon.ensure_running(link=False)
        daemon.resume()  # a paused daemon (after `off`) reconnects on demand
    except daemon.DaemonError as exc:
        raise VmError(str(exc)) from exc
    deadline = time.monotonic() + timeout
    while True:
        current = daemon.state()
        if current is not None and current.get("link") == "up":
            return
        if current is not None and (why := daemon.link_error(current)):
            raise VmError(f"nap-vmd refuses the agent: {why}; run `nap-vm agent deploy`")
        if not qemu.unit_active():
            raise VmError(f"{qemu.UNIT} is not running; see `systemctl --user status {qemu.UNIT}`")
        if time.monotonic() >= deadline:
            raise VmError(
                f"Windows did not get ready within {timeout:.0f} s (agent link down); "
                "check `nap-vm vm status` and `nap-vm vm console`"
            ) from None
        time.sleep(2)


# Where `open` and `send --run` verify and start programs (nap_vm.desktop.send.RUNS);
# folders older than 7 days are removed when Windows starts.
STAGE_DIR = r"C:\ProgramData\nap-vm\runs"

# Idempotent, elevated (the agent runs with RunLevel Highest). Each step is checked on its own,
# so a run interrupted between Initialize-Disk and Format-Volume is finished by the next one:
# disk label (only a RAW disk gets one), one data partition (created when there is none),
# drive letter L (set when missing), NTFS "Library" (formatted only when the volume has no file
# system). Anything else on that disk, or another volume on L:, stops without changes.
LIBRARY_INIT_PS = rf"""$ErrorActionPreference = 'Stop'
$d = Get-Disk | Where-Object {{ "$($_.SerialNumber)".Trim() -eq '{qemu.LIBRARY_SERIAL}' }}
if (-not $d) {{ throw 'library disk not attached' }}
if ($d.IsOffline) {{ Set-Disk -Number $d.Number -IsOffline $false }}
if ($d.IsReadOnly) {{ Set-Disk -Number $d.Number -IsReadOnly $false }}
if ($d.PartitionStyle -eq 'RAW') {{
    Initialize-Disk -Number $d.Number -PartitionStyle GPT
    $d = Get-Disk -Number $d.Number
}}
$parts = @(Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | Where-Object {{ $_.Type -ne 'Reserved' }})
if ($parts.Count -gt 1) {{ throw "the library disk has $($parts.Count) partitions: not nap-vm's layout; nothing changed" }}
if ($parts.Count -eq 0) {{ $p = New-Partition -DiskNumber $d.Number -UseMaximumSize; 'created the L: partition' }}
else {{ $p = $parts[0] }}
if ("$($p.DriveLetter)" -ne 'L') {{
    if (Get-Volume -DriveLetter L -ErrorAction SilentlyContinue) {{ throw "L: belongs to another volume, not nap-vm's library; nothing changed" }}
    Set-Partition -DiskNumber $d.Number -PartitionNumber $p.PartitionNumber -NewDriveLetter L
}}
$v = Get-Volume -DriveLetter L
if (-not $v.FileSystem) {{
    Format-Volume -DriveLetter L -FileSystem NTFS -NewFileSystemLabel Library -Confirm:$false | Out-Null
    'initialized L:'
}} elseif ($v.FileSystem -eq 'NTFS') {{ 'L: ready' }}
else {{ throw "L: has $($v.FileSystem), not nap-vm's NTFS library; nothing changed" }}
Get-ChildItem -LiteralPath '{STAGE_DIR}' -ErrorAction SilentlyContinue |
    Where-Object {{ $_.CreationTime -lt (Get-Date).AddDays(-7) }} |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
"""

LIBRARY_STATUS_PS = (
    "Get-Volume -DriveLetter L -ErrorAction Stop | "
    "Select-Object FileSystemLabel, FileSystem, Size, SizeRemaining | ConvertTo-Json -Compress"
)


def ensure_library_disk(cfg: Config) -> str:
    """Guest side of the library disk (needs the agent link); returns the script's output."""
    from nap_vm import daemon

    if qemu.library_disk_path(cfg) is None:
        return ""
    result = daemon.exec(LIBRARY_INIT_PS, timeout_s=120)
    if not result.ok:
        raise VmError(f"library disk init failed: {(result.stderr or result.stdout).strip()[:500]}")
    return result.stdout.strip()


def ensure_shares(cfg: Config) -> str:
    """Guest side of the virtiofs shares: mount each at its configured letter now and at
    every boot (guest/oem/virtiofs-setup.ps1; needs the agent link); returns its output."""
    from nap_vm import daemon

    spec = ",".join(f"{s.tag}={s.letter}" for s in qemu.shares(cfg))
    script = (bundle_dir() / "guest" / "oem" / "virtiofs-setup.ps1").read_text(encoding="utf-8")
    result = daemon.exec(f"& {{\n{script}\n}} -Shares '{spec}'", timeout_s=120)
    if not result.ok or "FAILED" in result.stdout:
        raise VmError(f"virtiofs shares: {(result.stderr or result.stdout).strip()[:500]}")
    return result.stdout.strip()


def _gib(n: float) -> str:
    return f"{n / 2**30:.1f} GiB"


def library_status(cfg: Config) -> str:
    """Host image (virtual / allocated) and, with the VM running, the guest's L: volume."""
    from nap_vm import daemon

    path = qemu.library_disk_path(cfg)
    if path is None:
        return "Library disk: disabled ([vm] library_disk is empty)"
    if not path.is_file():
        return f"Library disk: {path} not created yet (`nap-vm vm start` creates it)"
    info = json.loads(
        subprocess.run(
            ["qemu-img", "info", "-U", "--output=json", str(path)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    lines = [
        f"Image:  {path}",
        f"Host:   {_gib(info['virtual-size'])} virtual, {_gib(path.stat().st_blocks * 512)} allocated",
    ]
    if qemu.state() == "off":
        return "\n".join([*lines, "Guest:  VM off"])
    result = daemon.exec(LIBRARY_STATUS_PS, timeout_s=30)
    if not result.ok:
        return "\n".join(
            [*lines, f"Guest:  L: not available ({(result.stderr or result.stdout).strip()[:200]})"]
        )
    v = json.loads(result.stdout)
    size, free = v["Size"], v["SizeRemaining"]
    lines.append(
        f"Guest:  L: {v['FileSystemLabel']} {v['FileSystem']}, {_gib(size)} size, {_gib(size - free)} used, {_gib(free)} free"
    )
    return "\n".join(lines)


def console_hint(cfg: Config) -> str:
    sock = cfg.vm.vm_dir() / "vnc.sock"
    return (
        f"VNC unix socket: {sock}\n"
        f"View it with a VNC client, e.g.: socat TCP-LISTEN:5900,bind=127.0.0.1,fork UNIX-CONNECT:{sock}"
        " and connect a viewer to 127.0.0.1:5900"
    )
