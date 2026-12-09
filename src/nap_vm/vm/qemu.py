# SPDX-License-Identifier: MIT
"""The Windows VM: a user-level QEMU process run by the user unit ``nap-vm.service``.

Device models and slots follow the layout of the Dockur Windows project
(virtio-scsi + scsi-hd on slot 0xa with an iothread, OVMF firmware, virtio-net).
Nothing here is tied to one machine: firmware and virtiofsd are looked up in
the usual distro locations, the MAC is derived from the VM directory, and no
CPU pinning or host device is configured.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Literal, NamedTuple, NoReturn

from nap_vm import safedelete
from nap_vm.config import Config, VMConfig
from nap_vm.paths import home, runtime_dir
from nap_vm.vm.qmp import QMP

QEMU = "qemu-system-x86_64"
UNIT = "nap-vm.service"
# virtiofsd lives outside PATH on most distros.
VIRTIOFSD_CANDIDATES = ("/usr/lib/virtiofsd", "/usr/libexec/virtiofsd", "/usr/bin/virtiofsd")

SHM_DIR = Path("/dev/shm/nap-vm")
HEAP_PATH = SHM_DIR / "ivshmem"
HEAP_SIZE = 512 * 2**20

# (code, vars) pairs of the OVMF (UEFI) firmware, per distro package layout.
OVMF_CANDIDATES = (
    ("/usr/share/edk2/x64/OVMF_CODE.4m.fd", "/usr/share/edk2/x64/OVMF_VARS.4m.fd"),  # Arch
    ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_VARS_4M.fd"),  # Debian/Ubuntu
    ("/usr/share/edk2/ovmf/OVMF_CODE.fd", "/usr/share/edk2/ovmf/OVMF_VARS.fd"),  # Fedora
    ("/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/OVMF/OVMF_VARS.fd"),  # older Debian
)


def find_ovmf() -> tuple[Path, Path]:
    """The first installed OVMF (code, vars) pair; RuntimeError naming the package when none."""
    for code, vars_ in OVMF_CANDIDATES:
        if Path(code).is_file() and Path(vars_).is_file():
            return Path(code), Path(vars_)
    raise RuntimeError(
        "no OVMF (UEFI firmware) found; install edk2-ovmf (Arch, Fedora) or ovmf (Debian/Ubuntu)"
    )


def find_virtiofsd() -> str | None:
    for cand in VIRTIOFSD_CANDIDATES:
        if os.access(cand, os.X_OK):
            return cand
    return shutil.which("virtiofsd")


HV_FLAGS = (
    "hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_vpindex,hv_runtime,hv_synic,"
    "hv_stimer,hv_time,hv_frequencies,hv_reset,hv_ipi,hv_tlbflush,"
    "hv-avic,hv-stimer-direct,hv-xmm-input,hv-tlbflush-ext,hv-no-nonarch-coresharing=on"
)

# Host loopback -> guest ports.
HOSTFWDS = (
    ("127.0.0.1", 8768, 8766),  # guest agent
    ("127.0.0.1", 55056, 55056),  # AudioGridder server id 0 (handshake)
    # AudioGridder workers: one port per plugin instance/chain, from 55088 up
    *(("127.0.0.1", p, p) for p in range(55088, 55104)),
)
# 16 AudioGridder instances at once; more via [vm] extra_hostfwd.


def qmp_socket() -> Path:
    return runtime_dir() / "qmp.sock"


def _tpm_socket() -> Path:
    return runtime_dir() / "swtpm.sock"


def _vm_dir(cfg: Config) -> Path:
    return cfg.vm.vm_dir()


def _mac(vm_dir: Path) -> str:
    """The guest MAC (QEMU's locally administered prefix), stable per VM directory:
    Windows ties its network identity to it."""
    digest = hashlib.sha1(str(vm_dir).encode()).digest()
    return "52:54:00:" + ":".join(f"{b:02X}" for b in digest[:3])


def _firmware(vm_dir: Path) -> tuple[Path, Path]:
    return find_ovmf()[0], vm_dir / "windows.vars"


def tpm_dir(cfg: Config) -> Path:
    """swtpm's state folder: created (and recorded) by ``nap-vm install``. Inside it only
    swtpm's own state and lock files, by exact name (``firstrun.SWTPM_FILES``), count as
    nap-vm's; any other entry, and the folder while it holds one, is never deleted."""
    return _vm_dir(cfg) / "tpm"


def swtpm_argv(cfg: Config) -> list[str]:
    return [
        "swtpm", "socket", "-t", "-d", "--tpm2",
        "--tpmstate", f"dir={tpm_dir(cfg)}",
        "--ctrl", f"type=unixio,path={_tpm_socket()}",
        "--pid", f"file={runtime_dir() / 'swtpm.pid'}",
    ]  # fmt: skip


class Share(NamedTuple):
    tag: str  # virtiofs mount tag; also names the virtiofsd socket
    dir: Path
    letter: str  # guest drive letter (guest/oem/virtiofs-setup.ps1)
    readonly: bool


def shares(cfg: Config) -> list[Share]:
    """The virtiofs share ``downloads`` (``nap-vm open``/``send`` run files from it)."""
    return [
        Share("downloads", downloads_share(cfg), cfg.vm.downloads_letter, cfg.vm.downloads_readonly)
    ]


def default_share() -> Path:
    """The folder nap-vm creates for Windows to read: ``~/nap-vm/share``."""
    return home() / "nap-vm" / "share"


def downloads_share(cfg: Config) -> Path:
    """The shared folder: ``[vm] downloads_share`` (absolute, your choice, e.g. ~/Downloads)
    or nap-vm's own dedicated folder (``default_share``)."""
    if not cfg.vm.downloads_share:
        return default_share()
    path = Path(cfg.vm.downloads_share).expanduser()
    if not path.is_absolute():
        raise RuntimeError(f"[vm] downloads_share must be absolute, not {cfg.vm.downloads_share!r}")
    return path


def _fs_socket(tag: str) -> Path:
    return runtime_dir() / f"virtiofs-{tag}.sock"


def virtiofsd_argv(share: Share) -> list[str]:
    """Unprivileged virtiofsd: no namespace sandbox (needs root or subuid maps), no file
    handles (open_by_handle_at needs CAP_DAC_READ_SEARCH). Exits when QEMU disconnects."""
    return [
        find_virtiofsd() or "virtiofsd", f"--socket-path={_fs_socket(share.tag)}", f"--shared-dir={share.dir}",
        "--sandbox=none", "--cache=auto", "--inode-file-handles=never",
        *(["--readonly"] if share.readonly else []),
    ]  # fmt: skip


def fs_args(cfg: Config) -> list[str]:
    """One vhost-user-fs device per share, pinned from slot 0xb on."""
    out = []
    for n, share in enumerate(shares(cfg)):
        out += [
            "-chardev", f"socket,id=fs-{share.tag},path={_fs_socket(share.tag)}",
            "-device", f"vhost-user-fs-pci,chardev=fs-{share.tag},tag={share.tag},queue-size=1024,bus=pcie.0,addr={0xB + n:#x}",
        ]  # fmt: skip
    return out


def _q(value: object) -> str:
    """A value inside a QEMU ``key=value,…`` option: a comma is written twice."""
    return str(value).replace(",", ",,")


# Host-side options both disks share: no host page cache, io_uring, TRIM passes through.
DISK_OPTS = "cache=none,aio=io_uring,discard=unmap,detect-zeroes=on,if=none"
LIBRARY_SERIAL = "nap-vm-library"  # the guest finds the disk by this (launcher.LIBRARY_INIT_PS)


def library_disk_path(cfg: Config) -> Path | None:
    """``[vm] library_disk`` (relative to ``[vm] dir``); None when disabled."""
    if not cfg.vm.library_disk:
        return None
    return _vm_dir(cfg) / Path(cfg.vm.library_disk).expanduser()


def qemu_img_create_argv(path: Path, size_gb: int) -> list[str]:
    """Sparse qcow2: grows on use; lazy refcounts trade a check-on-crash for fewer metadata writes."""
    return [
        "qemu-img", "create", "-q", "-f", "qcow2",
        "-o", "preallocation=off,lazy_refcounts=on", str(path), f"{size_gb}G",
    ]  # fmt: skip


def ensure_library_image(cfg: Config) -> safedelete.Ident | None:
    """Create the library disk image when missing and return the identity of the file nap-vm
    created (from its own descriptor); None when nothing was created. ``qemu-img`` writes
    into a private temporary folder; the image is copied into a file created exclusively at
    the final path, so an existing file there is never replaced or taken over."""
    path = library_disk_path(cfg)
    if path is None or os.path.lexists(path):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".nap-vm-make-", dir=path.parent))
    try:
        subprocess.run(qemu_img_create_argv(work / path.name, cfg.vm.library_disk_gb), check=True)
        return safedelete.create_copy(path, work / path.name)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def library_disk_args(cfg: Config) -> list[str]:
    """The library disk as a second LUN on the system disk's virtio-scsi controller (same driver, iothread)."""
    path = library_disk_path(cfg)
    if path is None or not path.is_file():
        return []
    return [
        "-drive", f"file={_q(path)},id=library,format=qcow2,{DISK_OPTS}",
        "-device", f"scsi-hd,drive=library,bus=data3.0,channel=0,scsi-id=1,lun=0,rotation_rate=1,serial={LIBRARY_SERIAL}",
    ]  # fmt: skip


# [vm] audio = "hda": an Intel HDA device played through PipeWire.
AUDIO_ARGS = {
    "hda": (
        "-audiodev", "pipewire,id=snd,out.stream-name=nap-vm-windows,out.frequency=48000",
        "-device", "ich9-intel-hda", "-device", "hda-output,audiodev=snd",
    ),
    "none": (),
}  # fmt: skip


def max_ram_gb(vm: VMConfig) -> int:
    """QEMU ``-m``: ``[vm] ram_max_gb``, else min(32, half the host); never below ``ram_gb``."""
    host_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    return max(vm.ram_gb, vm.ram_max_gb or min(32, host_gb // 2))


def _smp(n: int) -> str:
    """One socket; threads=1 (host has none); cores = vCPU count so Windows sees real topology."""
    return f"{n},sockets=1,cores={n},threads=1"


def _hostfwd(rule: str) -> str:
    """``[vm] extra_hostfwd`` item ``tcp:HOSTPORT:GUESTPORT`` (or udp) -> QEMU's form, loopback only."""
    proto, _, ports = rule.partition(":")
    hport, _, gport = ports.partition(":")
    if proto not in ("tcp", "udp") or not (hport.isdigit() and gport.isdigit()):
        raise RuntimeError(f"[vm] extra_hostfwd: bad rule {rule!r}, want e.g. 'tcp:55061:55061'")
    return f"{proto}:127.0.0.1:{hport}-:{gport}"


def argv(cfg: Config, *, install: bool = False) -> list[str]:
    """The complete QEMU command line (pure). ``install``: only what the unattended install can
    use, with no virtiofs (nobody runs virtiofsd then) and no library disk."""
    vm = cfg.vm
    vm_dir = _vm_dir(cfg)
    code, vars_ = _firmware(vm_dir)
    ram = f"{max_ram_gb(vm)}G"
    netdev = "user,id=hostnet0," + ",".join(
        [f"hostfwd=tcp:{host}:{hport}-:{gport}" for host, hport, gport in HOSTFWDS]
        + [f"hostfwd={_hostfwd(rule)}" for rule in vm.extra_hostfwd]
    )
    out = [
        QEMU, "-nodefaults", "-name", "nap-vm-windows,process=nap-vm-windows",
        "-machine", "q35,smm=off,usb=off,hpet=off,vmport=off,dump-guest-core=off",
        "-accel", "kvm",
        "-machine", "memory-backend=ram",
        "-cpu", f"host,migratable=on,{HV_FLAGS},+kvm_pv_unhalt,+kvm_pv_eoi",
        "-rtc", "base=localtime,clock=host,driftfix=slew",
        "-global", "kvm-pit.lost_tick_policy=discard",
        "-global", "ICH9-LPC.disable_s3=1",
        "-global", "ICH9-LPC.disable_s4=1",
        "-smp", _smp(vm.cores),
        "-m", ram,
        "-object", f"memory-backend-memfd,id=ram,size={ram},share=on",
        "-drive", f"file={_q(code)},if=pflash,unit=0,format=raw,readonly=on",
        "-drive", f"file={_q(vars_)},if=pflash,unit=1,format=raw",
        "-display", "none",
        "-device", "virtio-vga,bus=pcie.0,addr=0x1",
        "-vnc", f"unix:{_q(vm_dir / 'vnc.sock')}",
        "-device", "qemu-xhci,id=xhci,p2=7,p3=7,bus=pcie.0,addr=0x2",
        "-device", "usb-tablet",
        "-netdev", netdev,
        "-device", f"virtio-net-pci,id=net0,netdev=hostnet0,romfile=,mac={_mac(vm_dir)},bus=pcie.0,addr=0x3",
        "-object", "iothread,id=io2",
        "-drive", f"file={_q(vm_dir / 'data.img')},id=data3,format=raw,{DISK_OPTS}",
        "-device", "virtio-scsi-pci,id=data3,bus=pcie.0,addr=0xa,iothread=io2,hotplug=off",
        "-device", "scsi-hd,drive=data3,bus=data3.0,channel=0,scsi-id=0,lun=0,rotation_rate=1,bootindex=3",
        *([] if install else library_disk_args(cfg)),
        *([] if install else fs_args(cfg)),
        "-object", f"memory-backend-file,id=nap-vm-heap-mem,size={HEAP_SIZE // 2**20}M,mem-path={HEAP_PATH},share=on",
        "-device", "ivshmem-plain,id=nap-vm-heap,memdev=nap-vm-heap-mem,master=on,bus=pcie.0,addr=0x7",
        *AUDIO_ARGS[vm.audio],
        # nap-vmd sets the target: [vm] ram_gb, or an open app's profile ram_gb (up to -m).
        "-device", "virtio-balloon-pci,id=balloon0,free-page-reporting=on,deflate-on-oom=on",
        "-qmp", f"unix:{qmp_socket()},server=on,wait=off",
    ]  # fmt: skip
    if vm.tpm:
        out += [
            "-chardev", f"socket,id=chrtpm,path={_tpm_socket()}",
            "-tpmdev", "emulator,id=tpm0,chardev=chrtpm",
            "-device", "tpm-tis,tpmdev=tpm0",
        ]  # fmt: skip
    return out


def _prepare_files(cfg: Config) -> None:
    SHM_DIR.mkdir(parents=True, exist_ok=True)
    if not HEAP_PATH.exists() or HEAP_PATH.stat().st_size != HEAP_SIZE:
        with HEAP_PATH.open("a+b") as handle:
            handle.truncate(HEAP_SIZE)
    HEAP_PATH.chmod(0o600)
    shares(cfg)[0].dir.mkdir(parents=True, exist_ok=True)  # the Downloads dir
    runtime_dir().mkdir(parents=True, exist_ok=True)
    qmp_socket().unlink(missing_ok=True)
    if cfg.vm.tpm:  # normally made by install; never adopted when made here
        tpm_dir(cfg).mkdir(mode=0o700, exist_ok=True)
    _, vars_ = _firmware(_vm_dir(cfg))
    if not vars_.exists():
        shutil.copyfile(find_ovmf()[1], vars_)


def _wait_socket(sock: Path, what: str, proc: subprocess.Popen[bytes] | None = None) -> None:
    for _ in range(40):
        if sock.exists():
            return
        if proc is not None and proc.poll() is not None:
            break
        time.sleep(0.25)
    raise RuntimeError(f"{what} socket {sock} did not appear")


def _start_swtpm(cfg: Config) -> None:
    sock = _tpm_socket()
    sock.unlink(missing_ok=True)
    subprocess.run(swtpm_argv(cfg), check=True)  # -d: returns once daemonized
    _wait_socket(sock, "swtpm")


def _start_virtiofsd(cfg: Config) -> None:
    """One virtiofsd per share, left running as QEMU's children in the unit's cgroup:
    each exits when QEMU disconnects, KillMode=mixed reaps the rest. A failed start kills
    the ones already spawned (nothing would ever connect to them)."""
    procs: list[subprocess.Popen[bytes]] = []
    try:
        for share in shares(cfg):
            sock = _fs_socket(share.tag)
            sock.unlink(missing_ok=True)
            procs.append(subprocess.Popen(virtiofsd_argv(share)))
            _wait_socket(sock, f"virtiofsd {share.tag}", procs[-1])
    except BaseException:
        for proc in procs:
            proc.kill()
            proc.wait()
        raise


def exec_qemu(cfg: Config) -> NoReturn:
    """Unit entry point: prepare tmpfs files, swtpm and virtiofsd, then replace this process with QEMU."""
    cmd = argv(cfg)  # pure: a config error must not leave daemons behind
    _prepare_files(cfg)
    if cfg.vm.tpm:
        _start_swtpm(cfg)
    _start_virtiofsd(cfg)
    os.execvp(cmd[0], cmd)


def start() -> None:
    subprocess.run(["systemctl", "--user", "start", UNIT], check=True)


def share_in_argv(args: list[str]) -> tuple[str, Path] | None:
    """(tag, host dir) of a virtiofsd command line from ``virtiofsd_argv``; None for other processes."""
    opts = dict(a.split("=", 1) for a in args if a.startswith("--") and "=" in a)
    sock, shared = opts.get("--socket-path"), opts.get("--shared-dir")
    name = Path(sock or "").name
    if not (shared and name.startswith("virtiofs-") and name.endswith(".sock")):
        return None
    return name.removeprefix("virtiofs-").removesuffix(".sock"), Path(shared)


def running_shares() -> dict[str, Path]:
    """tag -> host dir the running VM really shares, read from its virtiofsd processes; {} when off."""
    cgroup = subprocess.run(
        ["systemctl", "--user", "show", "-p", "ControlGroup", "--value", UNIT],
        capture_output=True, text=True, check=False,
    ).stdout.strip()  # fmt: skip
    if not cgroup:  # "" would read the root cgroup
        return {}
    try:
        pids = Path(f"/sys/fs/cgroup{cgroup}/cgroup.procs").read_text().split()
    except OSError:
        return {}
    out = {}
    for pid in pids:
        try:
            args = Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")
        except OSError:
            continue
        if found := share_in_argv(args):
            out[found[0]] = found[1]
    return out


def state() -> Literal["off", "running", "paused"]:
    try:
        with QMP(qmp_socket()) as qmp:
            return "running" if qmp.command("query-status")["running"] else "paused"
    except (OSError, ConnectionError):
        return "off"


def memory_mb() -> tuple[int, int]:
    """(``-m`` size, balloon ``actual``) in MiB: the guest gets ``actual``, the balloon holds the rest."""
    with QMP(qmp_socket()) as qmp:
        base = qmp.command("query-memory-size-summary")["base-memory"]
        actual = qmp.command("query-balloon")["actual"]
    return base // 2**20, actual // 2**20


def pause() -> None:
    with QMP(qmp_socket()) as qmp:
        qmp.command("stop")


def resume() -> None:
    with QMP(qmp_socket()) as qmp:
        qmp.command("cont")


def stop(timeout: float = 120.0, *, wait_unit: bool = False) -> None:
    """ACPI powerdown, wait for QEMU to exit, `quit` after ``timeout``.

    ``wait_unit``: return only once the unit is inactive. QEMU closes QMP before it exits, and a
    ``start`` while the unit is still active is a no-op (``off`` + an app launch left Windows off).
    Never from the unit's own ExecStop: it would wait for itself."""
    try:
        qmp = QMP(qmp_socket())
    except OSError:
        qmp = None  # not running
    if qmp:
        with qmp:
            qmp.command("cont")  # a paused guest cannot handle the powerdown
            qmp.command("system_powerdown")
            if not qmp.wait_closed(timeout):
                qmp.command("quit")
    if wait_unit:
        subprocess.run(["systemctl", "--user", "stop", UNIT], check=False)


def unit_active() -> bool:
    """The unit is active or starting (activating while ExecStartPost runs)."""
    out = subprocess.run(
        ["systemctl", "--user", "is-active", UNIT], capture_output=True, text=True, check=False, timeout=10
    ).stdout.strip()  # fmt: skip
    return out in ("active", "activating")


def main_pid() -> int | None:
    """The unit's QEMU (``exec-qemu`` replaces itself with it): systemd's MainPID, None when inactive."""
    out = subprocess.run(
        ["systemctl", "--user", "show", "-p", "MainPID", "--value", UNIT],
        capture_output=True, text=True, check=False, timeout=10,
    ).stdout.strip()  # fmt: skip
    return int(out) if out.isdigit() and int(out) > 0 else None
