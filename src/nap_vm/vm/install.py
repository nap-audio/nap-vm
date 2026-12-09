# SPDX-License-Identifier: MIT
"""Unattended Windows install from the user's own ISO into a NEW VM directory.

``install`` builds the disk, firmware vars and a small "NAP_VM" media ISO
(autounattend.xml + drivers + agent), then runs QEMU with both ISOs attached.
No ISO, licence or product key ships with nap-vm. The edition is whatever the
user picks from their ISO (``[vm] image`` or an interactive choice). A product
key is only used when ``[vm] product_key_file`` names one; it is only ever
written into the generated autounattend.xml (inside the media ISO, deleted on
the first normal start).
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape

from nap_vm import download, firstrun, fx, owned, safedelete
from nap_vm.config import Config
from nap_vm.paths import bundle_dir, cache_dir, cargo_target_dir
from nap_vm.token import ensure_agent_token
from nap_vm.vm import qemu
from nap_vm.vm.qmp import QMP

MEDIA_LABEL = "NAP_VM"
# Pinned virtio-win release (the "stable" URL moves and redirects to plain http).
VIRTIO_URL = (
    "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/archive-virtio/"
    "virtio-win-0.1.302-1/virtio-win-0.1.302.iso"
)
VIRTIO_SHA256 = "303f7ae40dad495d6ae474fdc571df58958a4dbc5c37a522d80f9a203867949d"
VIRTIO_ISO = "virtio-win-0.1.302.iso"
MAX_DOWNLOAD = 2 << 30  # bytes; the largest pinned file (the driver ISO) is ~0.9 GB
# The stable virtio-win ISO ships no ivshmem driver; the pinned 0.1.161 prewhql
# zip does (Win10/amd64). Fetched at install time so no driver binary lands in git.
IVSHMEM_URL = (
    "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/upstream-virtio/"
    "virtio-win10-prewhql-0.1-161.zip"
)
IVSHMEM_SHA256 = "e99f15320b5617c64784776ef4803248eefe1607d6e636948df618dee9909dd8"
IVSHMEM_ZIP = "virtio-win10-prewhql-0.1-161.zip"
# The signed MttVDD virtual display (MIT): the agent makes it primary at the host
# mode. Signed package, so no signer import is needed. Fetched at build time.
VDD_URL = (
    "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/25.7.23/"
    "VirtualDisplayDriver-x86.Driver.Only.zip"
)
VDD_SHA256 = "e24210692b442b39af763536330ce78b423f19342b7a7792c26de3944e418b3a"
VDD_ZIP = "VirtualDisplayDriver-x86.Driver.Only.zip"
# WinFsp (GPLv3 with FLOSS exception), the user-mode file system virtiofs.exe runs on.
WINFSP_URL = "https://github.com/winfsp/winfsp/releases/download/v2.1/winfsp-2.1.25156.msi"
WINFSP_SHA256 = "073a70e00f77423e34bed98b86e600def93393ba5822204fac57a29324db9f7a"
WINFSP_MSI = "winfsp-2.1.25156.msi"
# viofs: the virtiofs driver and its virtiofs.exe (guest/oem/virtiofs-setup.ps1).
DRIVERS = ("viostor", "vioscsi", "NetKVM", "Balloon", "viofs", "ivshmem")
AGENT_EXE = Path("x86_64-pc-windows-gnu/release/nap-vm-agent.exe")  # below cargo_target_dir()
# Windows Setup has no stable letter for the media CD; try the likely ones.
CD_LETTERS = "DEFGH"


def read_key(cfg: Config) -> str | None:
    """The product key from ``[vm] product_key_file``; None (no key in the answer file) when unset."""
    name = cfg.vm.product_key_file
    if not name:
        return None
    path = Path(name).expanduser()
    if not path.is_absolute():
        raise RuntimeError(f"[vm] product_key_file must be an absolute path, not {name!r}")
    key = path.read_text(encoding="utf-8").strip()
    return key or None


LABCONFIG = "".join(
    f'<RunSynchronousCommand wcm:action="add"><Order>{n}</Order><Path>reg add HKLM\\SYSTEM\\Setup\\LabConfig /v {v} /t REG_DWORD /d 1 /f</Path></RunSynchronousCommand>'
    for n, v in enumerate(("BypassTPMCheck", "BypassSecureBootCheck", "BypassRAMCheck"), 1)
)


WINDOWS_TZ = {
    "UTC": "UTC",
    "Europe/Berlin": "W. Europe Standard Time",
    "Europe/Vienna": "W. Europe Standard Time",
    "Europe/Zurich": "W. Europe Standard Time",
    "Europe/Amsterdam": "W. Europe Standard Time",
    "Europe/Paris": "Romance Standard Time",
    "Europe/London": "GMT Standard Time",
    "America/New_York": "Eastern Standard Time",
    "America/Chicago": "Central Standard Time",
    "America/Denver": "Mountain Standard Time",
    "America/Los_Angeles": "Pacific Standard Time",
}


def windows_timezone() -> str:
    """Host timezone as a Windows name; UTC when unknown."""
    try:
        out = subprocess.run(
            ["timedatectl", "show", "-p", "Timezone", "--value"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip
    except (OSError, subprocess.CalledProcessError):
        return "UTC"
    if out not in WINDOWS_TZ:
        print(f"nap-vm: host timezone {out!r} is not mapped; guest uses UTC", file=sys.stderr)
        return "UTC"
    return WINDOWS_TZ[out]


def autounattend(
    key: str | None,
    password: str,
    image_name: str,
    bypass_checks: bool = False,
    timezone: str = "UTC",
) -> str:
    """The answer file (pure). ``key`` and ``password`` must not be logged."""
    run_sync = f"<RunSynchronous>{LABCONFIG}</RunSynchronous>" if bypass_checks else ""
    product_key = (
        f"<ProductKey><Key>{escape(key)}</Key><WillShowUI>OnError</WillShowUI></ProductKey>"
        if key
        else ""
    )
    paths = "".join(
        f'<PathAndCredentials wcm:action="add" wcm:keyValue="{n}"><Path>{c}:\\{MEDIA_LABEL.lower()}\\drivers\\{d}</Path></PathAndCredentials>'
        for n, (c, d) in enumerate(((c, d) for c in CD_LETTERS for d in DRIVERS), 1)
    )
    ps = f"& ((Get-Volume -FileSystemLabel {MEDIA_LABEL}).DriveLetter + ':\\{MEDIA_LABEL.lower()}\\firstlogon.ps1')"
    cmd = escape(f'powershell -NoProfile -ExecutionPolicy Bypass -Command "{ps}"')
    first_logon = (
        '<SynchronousCommand wcm:action="add"><Order>1</Order><Description>nap-vm</Description>'
        f"<CommandLine>{cmd}</CommandLine></SynchronousCommand>"
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
 <settings pass="windowsPE">
  <component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
   <SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
   <InputLocale>en-US</InputLocale><SystemLocale>en-US</SystemLocale><UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
  </component>
  <component name="Microsoft-Windows-PnpCustomizationsWinPE" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
   <DriverPaths>{paths}</DriverPaths>
  </component>
  <component name="Microsoft-Windows-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
   {run_sync}
   <DiskConfiguration><WillShowUI>OnError</WillShowUI>
    <Disk wcm:action="add"><DiskID>0</DiskID><WillWipeDisk>true</WillWipeDisk>
     <CreatePartitions>
      <CreatePartition wcm:action="add"><Order>1</Order><Type>EFI</Type><Size>100</Size></CreatePartition>
      <CreatePartition wcm:action="add"><Order>2</Order><Type>MSR</Type><Size>16</Size></CreatePartition>
      <CreatePartition wcm:action="add"><Order>3</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
     </CreatePartitions>
     <ModifyPartitions>
      <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Format>FAT32</Format><Label>System</Label></ModifyPartition>
      <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID></ModifyPartition>
      <ModifyPartition wcm:action="add"><Order>3</Order><PartitionID>3</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter></ModifyPartition>
     </ModifyPartitions>
    </Disk>
   </DiskConfiguration>
   <ImageInstall><OSImage>
    <InstallFrom><MetaData wcm:action="add"><Key>/IMAGE/NAME</Key><Value>{escape(image_name)}</Value></MetaData></InstallFrom>
    <InstallTo><DiskID>0</DiskID><PartitionID>3</PartitionID></InstallTo>
    <WillShowUI>OnError</WillShowUI>
   </OSImage></ImageInstall>
   <UserData><AcceptEula>true</AcceptEula>{product_key}</UserData>
  </component>
 </settings>
 <settings pass="oobeSystem">
  <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
   <OOBE><HideEULAPage>true</HideEULAPage><HideOnlineAccountScreens>true</HideOnlineAccountScreens><HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE><ProtectYourPC>3</ProtectYourPC><SkipMachineOOBE>true</SkipMachineOOBE><SkipUserOOBE>true</SkipUserOOBE><NetworkLocation>Work</NetworkLocation></OOBE>
   <UserAccounts><LocalAccounts><LocalAccount wcm:action="add"><Name>nap-vm</Name><Group>Administrators</Group><Password><Value>{escape(password)}</Value><PlainText>true</PlainText></Password></LocalAccount></LocalAccounts></UserAccounts>
   <AutoLogon><Enabled>true</Enabled><LogonCount>999999</LogonCount><Username>nap-vm</Username><Password><Value>{escape(password)}</Value><PlainText>true</PlainText></Password></AutoLogon>
   <TimeZone>{escape(timezone)}</TimeZone>
   <FirstLogonCommands>{first_logon}</FirstLogonCommands>
  </component>
 </settings>
</unattend>
"""


def install_argv(cfg: Config, iso: Path, media: Path) -> list[str]:
    """Install-time VM argv (no virtiofs, library disk or scream receiver) plus both ISOs as CD drives (pure)."""
    out = qemu.argv(cfg, install=True)
    for n, (name, path) in enumerate((("winiso", iso), ("media", media))):
        out += [
            "-drive", f"file={path},media=cdrom,if=none,id={name},format=raw,readonly=on",
            "-device", f"ide-cd,drive={name},bus=ide.{n},bootindex={n + 1}",
        ]  # fmt: skip
    return out


def editions(iso: Path, tmp: Path) -> list[str]:
    """Image (edition) names inside ``iso`` (extracts install.wim/esd into ``tmp``)."""
    members = subprocess.run(
        ["7z", "l", "-ba", str(iso), "sources/install.*"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    wim = re.search(r"sources/install\.(?:wim|esd)", members)
    if not wim:
        raise RuntimeError(f"{iso} has no sources/install.wim|esd: is it a Windows install ISO?")
    subprocess.run(
        ["7z", "x", "-y", f"-o{tmp}", str(iso), wim.group()], check=True, capture_output=True
    )
    info = subprocess.run(
        ["wiminfo", str(tmp / wim.group())], check=True, capture_output=True, text=True
    ).stdout
    return re.findall(r"^Name:\s+(.+)$", info, re.M)


def choose_edition(names: list[str], wanted: str, ask=None) -> str:  # noqa: ANN001
    """The edition to install: ``wanted`` ([vm] image) when the ISO has it, the only one,
    or the user's pick (``ask(prompt) -> str``). No edition is assumed."""
    if not names:
        raise RuntimeError("the ISO lists no Windows editions")
    if wanted:
        if wanted in names:
            return wanted
        raise RuntimeError(
            f"[vm] image = {wanted!r} is not in this ISO; it has: {', '.join(names)}"
        )
    if len(names) == 1:
        return names[0]
    if ask is None:
        raise RuntimeError(
            "the ISO has several editions; set [vm] image to one of: " + ", ".join(names)
        )
    menu = "\n".join(f"  {n}) {name}" for n, name in enumerate(names, 1))
    answer = ask(f"Which Windows edition (your licence decides)?\n{menu}\nNumber: ").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(names):
        raise RuntimeError(f"no edition picked ({answer!r})")
    return names[int(answer) - 1]


def _cache_dir() -> Path:
    cache = cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def _fetch(url: str, dest: Path, sha256: str) -> Path:
    """The pinned file in the cache: HTTPS on every hop, size-bounded, SHA-256 checked
    (``nap_vm.download``); recorded as nap-vm's so ``uninstall`` removes it."""
    return download.fetch_to(url, sha256, dest, max_bytes=MAX_DOWNLOAD)


def _virtio_iso() -> Path:
    return _fetch(VIRTIO_URL, _cache_dir() / VIRTIO_ISO, VIRTIO_SHA256)


def _ivshmem_zip() -> Path:
    return _fetch(IVSHMEM_URL, _cache_dir() / IVSHMEM_ZIP, IVSHMEM_SHA256)


def _vdd_zip() -> Path:
    return _fetch(VDD_URL, _cache_dir() / VDD_ZIP, VDD_SHA256)


def _stage_vdd(dest: Path) -> None:
    """Signed MttVDD virtual display driver flat under ``dest/vdd``."""
    src = dest / "VirtualDisplayDriver"
    subprocess.run(
        ["7z", "x", "-y", f"-o{dest}", str(_vdd_zip()), "VirtualDisplayDriver/*"],
        capture_output=True,
    )
    if not (src / "MttVDD.inf").is_file():
        raise RuntimeError("no MttVDD.inf in the pinned VirtualDisplayDriver zip")
    shutil.move(src, dest / "vdd.flat")
    (dest / "vdd.flat").rename(dest / "vdd")


def _stage_drivers(virtio: Path, dest: Path) -> None:
    patterns = [f"{d}/w11/amd64/*" for d in DRIVERS]
    # rc 1 = a pattern matched nothing; ivshmem is not in every virtio-win release.
    subprocess.run(["7z", "x", "-y", f"-o{dest}", str(virtio), *patterns], capture_output=True)
    for d in DRIVERS:
        if d == "ivshmem":
            continue
        src = dest / d / "w11" / "amd64"
        if not src.is_dir():
            raise RuntimeError(f"{virtio} has no {d}/w11/amd64")
        # DriverPaths wants the dir holding the .inf, so flatten w11/amd64.
        shutil.move(src, dest / f"{d}.flat")
        shutil.rmtree(dest / d)
        (dest / f"{d}.flat").rename(dest / d)
    _stage_ivshmem(dest)


def _stage_ivshmem(dest: Path) -> None:
    """ivshmem driver flat under ``dest/ivshmem``: the stable ISO when it has one
    (extracted above), else the pinned prewhql zip (Win10/amd64)."""
    src = dest / "ivshmem" / "w11" / "amd64"
    if not src.is_dir():
        subprocess.run(
            ["7z", "x", "-y", f"-o{dest}", str(_ivshmem_zip()), "Win10/amd64/ivshmem*"],
            capture_output=True,
        )
        src = dest / "Win10" / "amd64"
    if not src.is_dir():
        raise RuntimeError("no ivshmem driver in virtio-win.iso or the pinned prewhql zip")
    shutil.move(src, dest / "ivshmem.flat")
    shutil.rmtree(dest / "ivshmem", ignore_errors=True)
    shutil.rmtree(dest / "Win10", ignore_errors=True)
    (dest / "ivshmem.flat").rename(dest / "ivshmem")


def build_agent(root: Path) -> Path:
    """Cross-compile the Rust guest agent (needs the x86_64-pc-windows-gnu target and MinGW)."""
    fx.run(
        ["cargo", "build", "--release", "--target", "x86_64-pc-windows-gnu", "-p", "nap-vm-agent"],
        why="build the guest agent that runs inside Windows",
        cwd=root,
        env=owned.build_env(),
    )
    return cargo_target_dir() / AGENT_EXE


# [guest] options -> flag files on the media (guest/oem/vm-firstlogon.ps1 reads them).
GUEST_FLAGS = {
    "disable_vbs": "disable-vbs.flag",
    "defender_agent_exclusion": "defender-agent-exclusion.flag",
}


def guest_flags(cfg: Config) -> list[str]:
    """The flag files for the chosen ``[guest]`` concessions (none by default)."""
    return [name for key, name in GUEST_FLAGS.items() if getattr(cfg.guest, key)]


def build_media(
    vm_dir: Path,
    iso: Path,
    key: str | None,
    password: str,
    image: str,
    bypass_checks: bool = False,
    flags: list[str] | None = None,
) -> Path:
    """Stage payload and write ``vm_dir/unattend.iso``."""
    root = bundle_dir()
    agent = build_agent(root)
    out = vm_dir / "unattend.iso"
    with tempfile.TemporaryDirectory(prefix="nap-vm-media-") as tmp_s:
        tmp = Path(tmp_s)
        stage = tmp / "media"
        payload = stage / MEDIA_LABEL.lower()
        payload.mkdir(parents=True)
        _stage_drivers(_virtio_iso(), payload / "drivers")
        _stage_vdd(payload)
        shutil.copy(agent, payload / "nap-vm-agent.exe")
        shutil.copy(
            _fetch(WINFSP_URL, _cache_dir() / WINFSP_MSI, WINFSP_SHA256), payload / "winfsp.msi"
        )
        for name, src in (
            ("install-agent.ps1", "install-agent.ps1"),
            ("agent-restart.ps1", "agent-restart.ps1"),
            ("vdd-install.ps1", "vdd-install.ps1"),
            ("virtiofs-setup.ps1", "virtiofs-setup.ps1"),
            ("firstlogon.ps1", "vm-firstlogon.ps1"),
        ):
            shutil.copy(root / "guest" / "oem" / src, payload / name)
        (payload / "agent_token.txt").write_text(ensure_agent_token())
        for flag in flags or []:
            (payload / flag).write_text("set by nap-vm from ~/.config/nap-vm/config [guest]\n")
        (stage / "autounattend.xml").write_text(
            autounattend(key, password, image, bypass_checks, windows_timezone())
        )
        subprocess.run(
            ["xorriso", "-as", "mkisofs", "-quiet", "-J", "-R", "-V", MEDIA_LABEL, "-o", str(out), str(stage)],
            check=True,
        )  # fmt: skip
    out.chmod(0o600)
    return out


KEY_SPAN_S = 15.0
KEY_INTERVAL_S = 0.5


def key_schedule(span: float = KEY_SPAN_S, interval: float = KEY_INTERVAL_S) -> list[float]:
    """Offsets (s after QEMU start) of the Return presses that dismiss "Press any key to boot from CD"."""
    return [i * interval for i in range(int(span / interval) + 1)]


def press_return(sock: Path, schedule: list[float], proc: subprocess.Popen[bytes]) -> None:
    """Send ``ret`` via QMP at each offset; stops early if QEMU exits."""
    start = time.monotonic()
    qmp: QMP | None = None
    try:
        for at in schedule:
            while (wait := start + at - time.monotonic()) > 0:
                time.sleep(wait)
            if proc.poll() is not None:
                return
            try:
                qmp = qmp or QMP(sock)
                qmp.command("send-key", keys=[{"type": "qcode", "data": "ret"}])
            except (OSError, ConnectionError):
                qmp = None  # socket not up yet, retry on the next tick
    finally:
        if qmp:
            qmp.close()


# Files ``install`` creates in the VM directory; ``uninstall --purge`` deletes only these.
VM_FILES = (
    "data.img", "windows.vars", "tpm", "unattend.iso", "install.log",
    "nap-vm.password", "vnc.sock", "nap-vm-state.json",
)  # fmt: skip
MAKE_DIR = firstrun.MAKE_DIR  # private folder the install media are built in (holds secrets)
# What ``install`` itself creates; each must not exist beforehand (never adopted).
# vnc.sock: QEMU unlinks that path before it binds its socket there (util/qemu-sockets.c).
CREATES = (
    "nap-vm.password", "windows.vars", "unattend.iso", "data.img", "install.log", MAKE_DIR,
    "vnc.sock",
)  # fmt: skip


def _left_socket(path: Path) -> bool:
    """A socket QEMU left at vnc.sock (it replaces that itself); anything else is in the way."""
    return path.name == "vnc.sock" and stat.S_ISSOCK(os.lstat(path).st_mode)


def _remove_work_dir(vm_dir: Path) -> None:
    """Remove the media build folder's own file (the install media) and the folder, only if
    it is the one install created (recorded); anything else in there stays."""
    ident = firstrun.owned_dir(vm_dir, MAKE_DIR)
    if ident is not None:
        firstrun.clear_dir(vm_dir, MAKE_DIR, ident)


def plan(cfg: Config, iso: Path, vm_dir: Path) -> list[str]:
    """What ``install`` would do, one line each (the dry-run output)."""
    lines = []
    if not iso.is_file():
        lines.append(f"note: {iso} does not exist (a real install stops here)")
    if (vm_dir / "data.img").exists():
        lines.append(f"note: {vm_dir}/data.img exists (a real install refuses to overwrite it)")
    lines += [
        f"read the Windows editions from {iso} (7z + wiminfo); use [vm] image or ask",
        f"create {vm_dir} (mode 0700)",
        f"create {vm_dir / 'data.img'}: {cfg.vm.disk_gb} GB sparse disk",
        f"copy the OVMF firmware variables to {vm_dir / 'windows.vars'}",
        "build the guest agent: cargo build --release --target x86_64-pc-windows-gnu -p nap-vm-agent",
        f"download (pinned, cached in {cache_dir()}): virtio-win drivers, IVSHMEM driver, "
        "MttVDD virtual display, WinFsp",
        f"write {vm_dir / 'unattend.iso'} (answer file, drivers, agent, first-logon scripts)",
        (
            f"use the product key from {cfg.vm.product_key_file}"
            if cfg.vm.product_key_file
            else "use no product key (Windows Setup may ask for one in the VM console)"
        ),
        f"Windows settings from [guest]: {', '.join(guest_flags(cfg)) or 'Windows defaults (VBS and Defender unchanged)'}",
        f"start QEMU for the unattended install; log in {vm_dir / 'install.log'}",
        f"record phase 'installing' in {vm_dir / 'nap-vm-state.json'}; Windows switches itself off "
        "when the first logon is done, then `nap-vm setup` continues",
    ]
    cfg.vm.dir = str(vm_dir)
    try:
        argv = install_argv(cfg, iso, vm_dir / "unattend.iso")
        lines.append("QEMU: " + fx.quote(argv))
    except RuntimeError as exc:
        lines.append(f"QEMU: (cannot build the command line here: {exc})")
    return lines


def _retry_plan(
    vm_dir: Path,
) -> tuple[list[tuple[Path, safedelete.Ident]], list[tuple[str, safedelete.Ident, list]]]:
    """``--retry``, checks only (nothing changes here): the files the interrupted install
    created that may go (recorded identity still matches: lstat, one link, a regular file),
    and nap-vm's own folders with the files it may delete in them, by exact name. Anything
    else at a recorded name or inside those folders (a restored backup, a link, a file
    someone put there, a name created without a recorded identity) is a refusal, raised
    here, before the first deletion."""
    state = firstrun.load_valid(vm_dir)
    if state is not None and firstrun.reached(vm_dir, "first-boot-verified"):
        raise RuntimeError(
            f"the VM in {vm_dir} is already set up (Windows booted); --retry only redoes an "
            "unfinished install. To start from scratch: nap-vm uninstall --purge"
        )
    if state is None or not firstrun.dir_matches(vm_dir):
        raise RuntimeError(
            f"{vm_dir} was not made by nap-vm install (no valid {firstrun.STATE_FILE} for this "
            "directory); nothing there is touched"
        )
    pid = int(state.get("install_pid", 0) or 0)
    if pid and firstrun._qemu_alive(pid):  # noqa: SLF001
        raise RuntimeError("the install VM is still running; stop it first (nap-vm off)")
    kept, files, folders = [], [], []
    for name in state["files"]:
        path = vm_dir / name
        if not os.path.lexists(path):
            continue
        ident = firstrun.owned_ident(vm_dir, name)
        try:
            if ident is None:
                raise safedelete.NotOurs(f"{path}: nap-vm cannot prove it created this file")
            safedelete.check(path, ident)
        except (safedelete.NotOurs, OSError) as exc:
            kept.append(f"{path} ({exc})")
            continue
        files.append((path, ident))
    for name in state.get("dirs") or {}:
        path = vm_dir / name
        if not os.path.lexists(path):
            continue
        ident = firstrun.owned_dir(vm_dir, name)
        try:
            if ident is None:
                raise safedelete.NotOurs(f"{path}: nap-vm cannot prove it created this folder")
            ours, others = firstrun.dir_contents(vm_dir, name, ident)
        except (safedelete.NotOurs, OSError) as exc:
            kept.append(f"{path} ({exc})")
            continue
        kept += [f"{other} (not one of nap-vm's own files in {path})" for other in others]
        folders.append((name, ident, ours))
    if kept:
        raise RuntimeError(
            "--retry stopped before changing anything; these are not (provably) the files the "
            "interrupted install created:\n  "
            + "\n  ".join(kept)
            + "\nMove them away yourself if you no longer need them, then run --retry again."
        )
    return files, folders


def _apply_retry(vm_dir: Path, files: list, folders: list) -> None:
    """Delete what ``_retry_plan`` selected, each re-checked right before it goes (lstat,
    one link, regular file, recorded identity); says each file it removes."""
    for path, ident in files:
        safedelete.remove(path, ident)
        fx.say(f"removed {path} (left by the interrupted install)")
    for name, ident, ours in folders:
        for path, file_ident in ours:
            safedelete.remove(path, file_ident)
            fx.say(f"removed {path} (left by the interrupted install)")
        firstrun.remove_empty_dir(vm_dir, name, ident)
        fx.say(f"removed {vm_dir / name} (left by the interrupted install)")


def install(
    cfg: Config,
    iso: Path,
    vm_dir: Path,
    *,
    ask=None,
    bypass_checks: bool | None = None,  # noqa: ANN001
    retry: bool = False,
) -> subprocess.Popen[bytes] | None:
    """Create ``vm_dir``, start the unattended install and return the running QEMU (~15 s later).

    The state file is written first and every file is recorded before it is created
    (``firstrun``), so an interrupted install is redone with ``retry`` and nothing else
    is ever deleted. Dry-run: print the plan, return None. Progress: ``nap-vm vm status``."""
    iso = iso.expanduser().absolute()
    vm_dir = vm_dir.expanduser().absolute()
    if fx.DRY_RUN:
        for line in plan(cfg, iso, vm_dir):
            fx.would(line) if not line.startswith(("note:", "QEMU:")) else fx.say(line)
        return None
    if qemu.state() != "off":
        raise RuntimeError("a VM is running; stop it first (nap-vm off)")
    leftover = (vm_dir / "data.img").exists() or firstrun.state_path(vm_dir).exists()
    if leftover and not retry:
        raise RuntimeError(
            f"{vm_dir}/data.img exists; refusing to overwrite it. If an earlier install was "
            f"interrupted: {firstrun.RETRY}"
        )
    if not iso.is_file():
        raise RuntimeError(f"Windows ISO {iso} not found")
    # Every check and refusal first; the VM directory changes only after all of them.
    key = read_key(cfg)
    bypass = cfg.vm.bypass_checks if bypass_checks is None else bypass_checks
    with tempfile.TemporaryDirectory(prefix="nap-vm-iso-") as tmp:
        image = choose_edition(editions(iso, Path(tmp)), cfg.vm.image, ask)
    fx.say(f"Windows edition: {image}")
    files, folders = _retry_plan(vm_dir) if leftover else ([], [])
    going = {p.name for p, _ in files} | {name for name, _, _ in folders}
    names = [*CREATES, *([firstrun.TPM_DIR] if cfg.vm.tpm else [])]
    in_the_way = [
        n
        for n in names
        if n not in going and os.path.lexists(vm_dir / n) and not _left_socket(vm_dir / n)
    ]
    if in_the_way:
        raise RuntimeError(
            "these are in the way and not nap-vm's (they were there before this install); "
            "nap-vm never takes over a file it did not create. Move them away, then install "
            "again:\n  " + "\n  ".join(str(vm_dir / n) for n in in_the_way)
        )
    if leftover:
        _apply_retry(vm_dir, files, folders)
    vm_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    firstrun.mark(vm_dir, "preparing", files=[], ids={}, dirs={}, install_pid=0)  # before any file
    password = secrets.token_urlsafe(18)
    fd = firstrun.create(vm_dir, "nap-vm.password")
    with os.fdopen(fd, "w", closefd=False) as handle:
        handle.write(password)
    firstrun.seal(vm_dir, "nap-vm.password", fd)
    os.close(fd)
    with (
        open(qemu.find_ovmf()[1], "rb") as src,
        os.fdopen(firstrun.create(vm_dir, "windows.vars"), "wb") as dst,
    ):
        shutil.copyfileobj(src, dst)
    # The media are built in a private folder and copied into a file install creates.
    work = firstrun.make_dir(vm_dir, MAKE_DIR)
    try:
        media = build_media(work, iso, key, password, image, bypass, guest_flags(cfg))
        if media.parent == work:
            firstrun.create_from(vm_dir, "unattend.iso", media, frozen=True)
            media = vm_dir / "unattend.iso"
    finally:
        _remove_work_dir(vm_dir)
    with os.fdopen(firstrun.create(vm_dir, "data.img"), "wb") as img:  # QEMU opens it at start
        img.truncate(cfg.vm.disk_gb * 2**30)
    if cfg.vm.tpm:
        firstrun.make_dir(vm_dir, firstrun.TPM_DIR)  # swtpm keeps its state in there
    cfg.vm.dir, cfg.vm.tpm = str(vm_dir), cfg.vm.tpm
    qemu._prepare_files(cfg)  # noqa: SLF001
    fx.log(f"install: QEMU for {image} in {vm_dir}")
    with os.fdopen(firstrun.create(vm_dir, "install.log"), "ab") as log:
        proc = subprocess.Popen(
            install_argv(cfg, iso, media), stdout=log, stderr=log, start_new_session=True
        )
    press_return(qemu.qmp_socket(), key_schedule(), proc)
    if proc.poll() is not None:
        raise RuntimeError(
            f"QEMU exited ({proc.returncode}); see {vm_dir}/install.log, then {firstrun.RETRY}"
        )
    firstrun.mark(vm_dir, "installing", install_pid=proc.pid)
    return proc
