# SPDX-License-Identifier: MIT
"""What nap-vm needs on the host, checked early and explained in plain words.

``nap-vm doctor`` prints every check; ``nap-vm install`` stops before it
changes anything when a required piece is missing. Package names are given for
Arch (Omarchy), Fedora and Debian/Ubuntu; ``doctor --install-missing`` installs
the missing distro packages with sudo after saying why. nap-vm never changes
groups or system services itself.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from nap_vm import fx

FAMILIES = ("arch", "fedora", "debian")
INSTALL_CMD = {
    "arch": ["pacman", "-S", "--needed"],
    "fedora": ["dnf", "install", "-y"],
    "debian": ["apt-get", "install", "-y"],
}


@dataclass(frozen=True)
class Check:
    name: str  # what the user reads
    why: str  # what it is for
    test: str  # "cmd:<name>", "ovmf", "virtiofsd", "kvm", "rust-windows", "systemd-user", "python"
    packages: dict[str, str]  # family -> space-separated packages ("" = not a package)
    stage: (
        str  # "install" (VM install), "setup" (integration), "omarchy" (look and feel), "optional"
    )


CHECKS: tuple[Check, ...] = (
    Check("python 3.11+", "runs nap-vm", "python", {}, "install"),
    Check(
        "x86_64 CPU",
        "Windows for x86_64 runs with KVM only on an x86_64 host",
        "arch",
        {},
        "install",
    ),
    Check("/dev/kvm", "hardware virtualization (KVM) for the VM", "kvm", {}, "install"),
    Check(
        "qemu-system-x86_64",
        "runs the Windows VM",
        "cmd:qemu-system-x86_64",
        {"arch": "qemu-base", "fedora": "qemu-system-x86", "debian": "qemu-system-x86"},
        "install",
    ),
    Check(
        "qemu-img",
        "creates the library disk",
        "cmd:qemu-img",
        {"arch": "qemu-img", "fedora": "qemu-img", "debian": "qemu-utils"},
        "install",
    ),
    Check(
        "OVMF firmware",
        "UEFI firmware Windows 11 boots with",
        "ovmf",
        {"arch": "edk2-ovmf", "fedora": "edk2-ovmf", "debian": "ovmf"},
        "install",
    ),
    Check(
        "virtiofsd",
        "shares one folder with Windows (read-only)",
        "virtiofsd",
        {"arch": "virtiofsd", "fedora": "virtiofsd", "debian": "virtiofsd"},
        "install",
    ),
    Check(
        "xorriso",
        "builds the unattended-install media",
        "cmd:xorriso",
        {"arch": "libisoburn", "fedora": "xorriso", "debian": "xorriso"},
        "install",
    ),
    Check(
        "7z",
        "reads the Windows ISO and the driver archives",
        "cmd:7z",
        {"arch": "7zip", "fedora": "p7zip p7zip-plugins", "debian": "7zip"},
        "install",
    ),
    Check(
        "wiminfo",
        "lists the Windows editions in your ISO",
        "cmd:wiminfo",
        {"arch": "wimlib", "fedora": "wimlib-utils", "debian": "wimtools"},
        "install",
    ),
    Check(
        "cargo",
        "builds the guest agent and the window daemon",
        "cmd:cargo",
        {"arch": "rustup", "fedora": "cargo", "debian": "cargo"},
        "install",
    ),
    Check(
        "Rust target x86_64-pc-windows-gnu",
        "builds the agent that runs inside Windows",
        "rust-windows",
        {},
        "install",
    ),
    Check(
        "MinGW-w64 linker",
        "links the Windows agent",
        "cmd:x86_64-w64-mingw32-gcc",
        {"arch": "mingw-w64-gcc", "fedora": "mingw64-gcc", "debian": "gcc-mingw-w64-x86-64"},
        "install",
    ),
    Check(
        "systemd user session",
        "runs the VM and the window daemon as your user",
        "systemd-user",
        {},
        "setup",
    ),
    Check(
        "notify-send",
        "notifications (and the install prompt for downloads)",
        "cmd:notify-send",
        {"arch": "libnotify", "fedora": "libnotify", "debian": "libnotify-bin"},
        "setup",
    ),
    Check(
        "gtk-launch",
        "starts Windows apps from the Omarchy menu",
        "cmd:gtk-launch",
        {"arch": "gtk3", "fedora": "gtk3", "debian": "libgtk-3-bin"},
        "setup",
    ),
    Check(
        "hyprctl", "Hyprland: Windows apps become Hyprland windows", "cmd:hyprctl", {}, "omarchy"
    ),
    Check(
        "omarchy-shell", "Omarchy: the bar applet and the menu", "cmd:omarchy-shell", {}, "omarchy"
    ),
    Check(
        "swtpm",
        "emulated TPM, only with [vm] tpm = true",
        "cmd:swtpm",
        {"arch": "swtpm", "fedora": "swtpm", "debian": "swtpm"},
        "optional",
    ),
)


# Commands that start, stop or talk to the VM; refused on other CPUs before they change anything.
LIVE_COMMANDS = ("install", "setup", "open", "send", "vm", "off", "agent", "audiogridder", "watch")
PRESENTATION = ("hyprctl", "omarchy-shell")


def platform_problem() -> str | None:
    """Why the VM cannot run on this machine; None on x86_64."""
    return machine_problem(platform.machine())


def machine_problem(machine: str) -> str | None:
    machine = machine.lower()
    if machine in ("x86_64", "amd64"):
        return None
    return (
        f"this is a {machine} machine: nap-vm runs an x86_64 Windows VM with KVM, which needs an "
        "x86_64 host. Only `doctor`, `--dry-run` and `uninstall` work here."
    )


LAUNCH_NOTE = (
    "nap-vm starts only .exe and .msi files in Windows; batch files, scripts (.bat, .cmd, "
    ".ps1, .vbs, .js) and app packages are refused (`nap-vm send` without --run copies them)"
)


def share_notes(cfg) -> list[str]:  # noqa: ANN001 - Config
    """What ``doctor`` says about folders you chose to expose (none by default)."""
    from nap_vm.vm import qemu

    notes = []
    if cfg.vm.downloads_share:
        where = qemu.downloads_share(cfg)
        notes.append(
            f"Windows can read everything in {where} ([vm] downloads_share); "
            f"the default is {qemu.default_share()}"
        )
    if cfg.auto_install.enabled or cfg.auto_install.watch_dir:
        if cfg.auto_install.watch_dir:
            from nap_vm import watch

            notes.append(
                f"the download watcher watches {watch.watch_dir(cfg)} ([auto_install] watch_dir)"
            )
    return notes


def presentation_missing() -> list[str]:
    """The Hyprland/Omarchy tools that are not here (the look-and-feel parts need them)."""
    return [name for name in PRESENTATION if shutil.which(name) is None]


def family(os_release: Path = Path("/etc/os-release")) -> str | None:
    """``arch`` | ``fedora`` | ``debian`` from ID/ID_LIKE; None when unknown."""
    try:
        text = os_release.read_text(encoding="utf-8")
    except OSError:
        return None
    ids: list[str] = []
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key in ("ID", "ID_LIKE"):
            ids += value.strip().strip('"').lower().split()
    for fam, names in (
        ("arch", {"arch", "archlinux", "omarchy", "manjaro", "endeavouros"}),
        ("fedora", {"fedora", "rhel", "centos"}),
        ("debian", {"debian", "ubuntu"}),
    ):
        if names & set(ids):
            return fam
    return None


def _rust_windows_target() -> bool:
    try:
        sysroot = subprocess.run(
            ["rustc", "--print", "sysroot"], capture_output=True, text=True, timeout=20
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(sysroot) and (Path(sysroot) / "lib" / "rustlib" / "x86_64-pc-windows-gnu").is_dir()


def _systemd_user() -> bool:
    try:
        out = subprocess.run(
            ["systemctl", "--user", "is-system-running"], capture_output=True, text=True, timeout=10
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out in ("running", "degraded", "starting")


def passes(check: Check) -> bool:
    from nap_vm.vm import qemu

    kind, _, arg = check.test.partition(":")
    if kind == "cmd":
        return shutil.which(arg) is not None
    if kind == "python":
        return sys.version_info >= (3, 11)
    if kind == "arch":
        return platform_problem() is None
    if kind == "kvm":
        return os.access("/dev/kvm", os.R_OK | os.W_OK)
    if kind == "ovmf":
        try:
            qemu.find_ovmf()
        except RuntimeError:
            return False
        return True
    if kind == "virtiofsd":
        return qemu.find_virtiofsd() is not None
    if kind == "rust-windows":
        return _rust_windows_target()
    if kind == "systemd-user":
        return _systemd_user()
    raise ValueError(check.test)


def hint(check: Check, fam: str | None) -> str:
    """How to fix a failed check, in one line."""
    if check.test == "kvm":
        if not Path("/dev/kvm").exists():
            return "enable virtualization (VT-x/AMD-V) in the firmware settings; is this an x86_64 machine?"
        return "add yourself to the kvm group: sudo usermod -aG kvm $USER, then log out and in"
    if check.test == "arch":
        return "nap-vm cannot run its VM here; doctor, --dry-run and uninstall still work"
    if check.test == "rust-windows":
        return "rustup target add x86_64-pc-windows-gnu"
    if check.test == "python":
        return "install Python 3.11 or newer"
    if check.test == "systemd-user":
        return "nap-vm needs a systemd user session (log in graphically)"
    if check.stage == "omarchy":
        return "part of Omarchy/Hyprland; without it the look-and-feel parts are skipped"
    if fam and check.packages.get(fam):
        return "install package: " + check.packages[fam]
    if check.packages:
        return "install packages: " + "; ".join(f"{f}: {p}" for f, p in check.packages.items())
    return ""


def report(
    stages: tuple[str, ...] = ("install", "setup", "omarchy", "optional"),
) -> list[tuple[Check, bool]]:
    return [(c, passes(c)) for c in CHECKS if c.stage in stages]


def missing_required(stages: tuple[str, ...]) -> list[Check]:
    return [c for c, ok in report(stages) if not ok and c.stage in ("install", "setup")]


def print_report(results: list[tuple[Check, bool]], fam: str | None) -> None:
    for check, ok in results:
        mark = (
            "ok     " if ok else ("missing" if check.stage in ("install", "setup") else "absent ")
        )
        line = f"  {mark} {check.name}: {check.why}"
        if not ok and (fix := hint(check, fam)):
            line += f"\n          -> {fix}"
        print(line)


def install_command(checks: list[Check], fam: str | None) -> list[str] | None:
    """The package-manager argv for the missing packages (without sudo); None when none apply."""
    if fam is None:
        return None
    pkgs: list[str] = []
    for check in checks:
        for pkg in check.packages.get(fam, "").split():
            if pkg not in pkgs:
                pkgs.append(pkg)
    return [*INSTALL_CMD[fam], *pkgs] if pkgs else None


def install_missing(stages: tuple[str, ...] = ("install", "setup", "optional")) -> int:
    """Install the missing distro packages (sudo, after saying why). Returns an exit code."""
    fam = family()
    if fam is None:
        print("Unknown distribution: install the missing pieces by hand (see nap-vm doctor).")
        return 1
    missing = [c for c, ok in report(stages) if not ok]
    cmd = install_command(missing, fam)
    if cmd is None:
        fx.say("Nothing to install from the distribution's packages.")
        return 0
    fx.sudo(
        cmd, why=f"install the packages nap-vm needs ({' '.join(cmd[len(INSTALL_CMD[fam]) :])})"
    )
    return 0
