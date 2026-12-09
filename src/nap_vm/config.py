# SPDX-License-Identifier: MIT
"""nap-vm configuration: ``~/.config/nap-vm/config`` (TOML).

Ported from WinPodX's ``core.config`` (see upstream/PROVENANCE.toml) and cut
down to what nap-vm uses. Every key has a default (``DEFAULTS_TOML`` is the
documented list; ``data/config.example`` is generated from it and a test keeps
them equal). A bad value warns and keeps the default; unknown keys are ignored.
"""

from __future__ import annotations

import logging
import os
import tempfile
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from nap_vm.paths import config_dir, data_dir
from nap_vm.tomlio import dumps as toml_dumps

SCHEMA_VERSION = 1
log = logging.getLogger(__name__)

# The documented defaults. Keep in sync with the dataclasses below
# (tests/test_config.py checks that this text parses to exactly the defaults).
DEFAULTS_TOML = """\
# nap-vm configuration (~/.config/nap-vm/config). Every key is optional;
# the value shown is the default. Changes to [vm] need `nap-vm vm restart`.
schema_version = 1

[vm]
# Directory holding the VM disk (data.img), firmware vars and the library disk.
# Empty = ~/.local/share/nap-vm/vm. The disk holds your Windows install and
# plugin licences: `nap-vm uninstall` keeps it unless you pass --purge.
dir = ""
# vCPUs and RAM (GB) Windows gets. ram_max_gb is QEMU's -m (0 = min(32, half the host)).
cores = 4
ram_gb = 8
ram_max_gb = 0
# Size of the Windows system disk at install time (GB, sparse file).
disk_gb = 128
# Windows edition inside the ISO, as `wiminfo` names it (e.g. "Windows 11 Pro").
# Empty = `nap-vm install` lists the editions and asks.
image = ""
# File holding a product key for the unattended install. Empty = no key in the
# answer file (Windows Setup may then ask for one in the VM console).
product_key_file = ""
# Skip Windows 11's TPM/Secure Boot/RAM checks during setup (LabConfig keys).
bypass_checks = false
# Emulated TPM 2.0 through swtpm.
tpm = false
# Pause the VM after this many seconds without a Windows window (0 = never).
idle_pause_s = 30
# Host folder Windows sees as a drive (virtiofs). Empty = ~/nap-vm/share, a folder
# nap-vm creates for this. Windows can read everything in it, so "~/Downloads"
# (or any other folder) here is your explicit choice; `nap-vm doctor` mentions it.
downloads_share = ""
downloads_letter = "N"
# Windows may only read this folder (true), so programs in the VM cannot change
# or delete your files there. nap-vm copies what you send or open into Windows.
downloads_readonly = true
# Second disk for sample libraries and plugin data (L:), sparse qcow2, created on
# first start; relative = inside [vm] dir; empty = none.
library_disk = "library.qcow2"
library_disk_gb = 256
# "hda": the VM's sound goes to PipeWire; "none": no sound device
# (AudioGridder sends audio over the network either way).
audio = "hda"
# Extra host-loopback port forwards, e.g. ["tcp:55104:55104"].
extra_hostfwd = []

[display]
# The Windows virtual display. 0 = take it from the host monitor.
width = 0
height = 0
hz = 0
scale = 0
max_fps = 60

[integration]
# Windows apps as entries in the Omarchy launcher (.desktop files).
launcher = true
# The Windows applet in the Omarchy bar.
applet = true

[audiogridder]
# Install the AudioGridder server in the VM and the plugin for your Linux DAW.
enabled = true

[auto_install]
# Offer to install .exe/.msi files that land in watch_dir, inside the VM.
# Off unless you turn it on (nap-vm install asks). Each file needs your click
# on a notification; nothing ever runs on the Linux host.
enabled = false
# Empty = the shared folder ([vm] downloads_share). Set it, e.g. to "~/Downloads",
# to be offered the installers you download there (your explicit choice).
watch_dir = ""

[transfer]
# Limits for one `nap-vm send`/`open` (a file or a folder): total size in MB and
# number of files (at most 20000). Everything is copied to a new folder and
# SHA-256-checked in Windows before it runs.
max_mb = 16384
max_files = 20000

[guest]
# Windows security settings stay at their defaults. These two are concessions you
# can choose before `nap-vm install` (they are applied at the first logon):
# turn off virtualization-based security (VBS/HVCI) for performance,
disable_vbs = false
# exclude C:\\OEM and the nap-vm agent from Microsoft Defender scans (only if
# Defender quarantines the agent).
defender_agent_exclusion = false

[clap_rack]
# Optional CLAP rack for Bitwig that talks to the AudioGridder server, a
# prebuilt file from nap-vm's releases (sha256-checked). Off by default.
enabled = false
"""


def _drive_letter(value: object, default: str) -> str:
    letter = str(value).rstrip(":").upper()
    return letter if len(letter) == 1 and "D" <= letter <= "Z" else default


@dataclass
class VMConfig:
    """The QEMU VM (see ``nap_vm.vm.qemu``)."""

    dir: str = ""
    cores: int = 4
    ram_gb: int = 8
    ram_max_gb: int = 0
    disk_gb: int = 128
    image: str = ""
    product_key_file: str = ""
    bypass_checks: bool = False
    tpm: bool = False
    idle_pause_s: int = 30
    downloads_share: str = ""
    downloads_letter: str = "N"
    downloads_readonly: bool = True
    library_disk: str = "library.qcow2"
    library_disk_gb: int = 256
    audio: str = "hda"
    extra_hostfwd: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.cores = max(1, int(self.cores))
        self.ram_gb = max(1, int(self.ram_gb))
        self.ram_max_gb = max(0, int(self.ram_max_gb))
        self.disk_gb = max(64, int(self.disk_gb))
        self.idle_pause_s = max(0, int(self.idle_pause_s))
        self.tpm = self.tpm is True
        self.bypass_checks = self.bypass_checks is True
        self.library_disk_gb = max(1, int(self.library_disk_gb))
        self.downloads_readonly = self.downloads_readonly is not False
        self.downloads_letter = _drive_letter(self.downloads_letter, "N")
        if self.audio not in ("hda", "none"):
            self.audio = "hda"

    def vm_dir(self) -> Path:
        """``dir`` or the default, always absolute (a relative value is refused)."""
        if not self.dir:
            return data_dir() / "vm"
        path = Path(self.dir).expanduser()
        if not path.is_absolute():
            raise RuntimeError(f"[vm] dir must be an absolute path, not {self.dir!r}")
        return path


# Windows' display-scaling steps, in percent.
DPI_STEPS = (100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500)


@dataclass
class DisplayConfig:
    """The guest's virtual (MttVDD) display; 0 = derived from the host monitor."""

    width: int = 0
    height: int = 0
    hz: int = 0
    scale: int = 0
    max_fps: int = 60

    def __post_init__(self) -> None:
        self.width = max(0, int(self.width))
        self.height = max(0, int(self.height))
        self.hz = max(0, int(self.hz))
        self.max_fps = max(0, int(self.max_fps))
        scale = int(self.scale)
        self.scale = 0 if scale == 0 else min(DPI_STEPS, key=lambda step: abs(step - scale))


@dataclass
class IntegrationConfig:
    launcher: bool = True
    applet: bool = True


@dataclass
class AudioGridderConfig:
    enabled: bool = True


@dataclass
class AutoInstallConfig:
    enabled: bool = False
    watch_dir: str = ""


@dataclass
class TransferConfig:
    max_mb: int = 16384
    max_files: int = 20000

    def __post_init__(self) -> None:
        self.max_mb = max(1, int(self.max_mb))
        # at most transfer.MAX_FILES: the guest's file walk and manifest are sized for it
        self.max_files = min(20000, max(1, int(self.max_files)))

    def max_bytes(self) -> int:
        return self.max_mb << 20


@dataclass
class GuestConfig:
    disable_vbs: bool = False
    defender_agent_exclusion: bool = False


@dataclass
class ClapRackConfig:
    enabled: bool = False


def _coerce(value: Any, default: Any) -> Any:
    """``value`` as the type of ``default``; TypeError/ValueError when it does not fit."""
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise TypeError("expected true/false")
        return value
    if isinstance(default, int):
        if isinstance(value, bool):
            raise TypeError("expected a number")
        return int(value)
    if isinstance(default, str):
        if not isinstance(value, str):
            raise TypeError("expected a string")
        return value
    if isinstance(default, list):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise TypeError("expected a list of strings")
        return value
    return value


def _apply(target: Any, data: Any) -> None:
    if not isinstance(data, dict):
        return
    names = {f.name for f in fields(target)}
    for key, value in data.items():
        if key not in names:
            continue
        try:
            setattr(target, key, _coerce(value, getattr(target, key)))
        except (TypeError, ValueError) as exc:
            log.warning(
                "config %s.%s: %s; keeping %r",
                type(target).__name__,
                key,
                exc,
                getattr(target, key),
            )


SECTIONS = (
    "vm", "display", "integration", "audiogridder", "auto_install", "transfer", "guest", "clap_rack",
)  # fmt: skip


@dataclass
class Config:
    schema_version: int = SCHEMA_VERSION
    vm: VMConfig = field(default_factory=VMConfig)
    display: DisplayConfig = field(default_factory=DisplayConfig)
    integration: IntegrationConfig = field(default_factory=IntegrationConfig)
    audiogridder: AudioGridderConfig = field(default_factory=AudioGridderConfig)
    auto_install: AutoInstallConfig = field(default_factory=AutoInstallConfig)
    transfer: TransferConfig = field(default_factory=TransferConfig)
    guest: GuestConfig = field(default_factory=GuestConfig)
    clap_rack: ClapRackConfig = field(default_factory=ClapRackConfig)

    @classmethod
    def path(cls) -> Path:
        return config_dir() / "config"

    @classmethod
    def parse(cls, text: str) -> Config:
        cfg = cls()
        data = tomllib.loads(text)
        for name in SECTIONS:
            section = getattr(cfg, name)
            _apply(section, data.get(name, {}))
            post = getattr(section, "__post_init__", None)
            if post:
                post()
        return cfg

    @classmethod
    def load(cls) -> Config:
        """Load the config; defaults when it is missing (a corrupt file warns and uses defaults)."""
        path = cls.path()
        try:
            return cls.parse(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, PermissionError) as exc:
            log.warning("Corrupted config %s, using defaults: %s", path, exc)
            return cls()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"schema_version": int(self.schema_version)}
        for name in SECTIONS:
            section = getattr(self, name)
            out[name] = {f.name: getattr(section, f.name) for f in fields(section)}
        return out

    def dumps(self) -> str:
        return toml_dumps(self.to_dict())

    @classmethod
    def text_or_defaults(cls) -> str:
        try:
            return cls.path().read_text(encoding="utf-8")
        except FileNotFoundError:
            return DEFAULTS_TOML

    @classmethod
    def update(cls, values: dict[tuple[str, str], Any]) -> Config:
        """Set keys in the config file (created from the documented defaults when
        missing), keeping the user's comments; returns the reloaded config.
        Dry-run: prints the change and writes nothing."""
        from nap_vm import fx

        text = set_values(cls.text_or_defaults(), values)
        changes = ", ".join(f"[{s}] {k} = {v!r}" for (s, k), v in values.items())
        if fx.DRY_RUN:
            fx.say(f"would set in {cls.path()}: {changes}")
            return cls.parse(text)
        path = cls.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        fx.log(f"config: {changes}")
        return cls.parse(text)


def set_values(text: str, values: dict[tuple[str, str], Any]) -> str:
    """``text`` (TOML) with ``(section, key) -> value`` set, comments and order kept.

    An existing ``key = ...`` line in the section is replaced; a missing key is
    added at the end of its section; a missing section is appended."""
    from nap_vm.tomlio import _format_value

    lines = text.splitlines()
    pending = dict(values)
    section = ""
    out: list[str] = []
    ends: dict[str, int] = {}
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            ends[section] = len(out)
            section = stripped[1:-1].strip()
        else:
            key = (
                stripped.split("=", 1)[0].strip()
                if "=" in stripped and not stripped.startswith("#")
                else ""
            )
            if key and (section, key) in pending:
                line = f"{key} = {_format_value(pending.pop((section, key)))}"
        out.append(line)
    ends[section] = len(out)
    for (sec, key), value in sorted(pending.items(), key=lambda kv: -ends.get(kv[0][0], len(out))):
        entry = f"{key} = {_format_value(value)}"
        if sec in ends:
            at = ends[sec]
            while at > 0 and out[at - 1].strip() == "":
                at -= 1
            out.insert(at, entry)
        else:
            out += ["", f"[{sec}]", entry]
            ends[sec] = len(out)
    return "\n".join(out) + "\n"
