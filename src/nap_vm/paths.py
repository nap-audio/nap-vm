# SPDX-License-Identifier: MIT
"""XDG path management for nap-vm.

Ported from WinPodX ``utils/paths.py`` (see upstream/PROVENANCE.toml). Every
path is absolute: an XDG variable that is unset, empty or relative is ignored
(the XDG Base Directory spec says so), so nothing ever resolves against the
current directory.
"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "nap-vm"

# Files/directories at the bundle root (next to ``src/``) the runtime needs.
_BUNDLE_MARKERS = ("guest", "data")


def home() -> Path:
    """``$HOME`` as an absolute path (refuses to work without one)."""
    value = os.environ.get("HOME", "")
    if not value or not os.path.isabs(value):
        raise RuntimeError("HOME is not set to an absolute path")
    return Path(value)


def _xdg(var: str, *default: str) -> Path:
    value = os.environ.get(var, "")
    if value and os.path.isabs(value):
        return Path(value)
    return home().joinpath(*default)


def bundle_dir() -> Path:
    """The bundle root holding ``guest/`` and ``data/`` (and the Rust sources).

    ``$NAP_VM_BUNDLE_DIR`` (absolute) wins; else the tree this file lives in.
    """
    env = os.environ.get("NAP_VM_BUNDLE_DIR", "")
    src_guess = Path(__file__).resolve().parents[2]
    for candidate in (Path(env) if env and os.path.isabs(env) else None, src_guess):
        if candidate is not None and all((candidate / m).exists() for m in _BUNDLE_MARKERS):
            return candidate
    return src_guess


def guest_scripts_dir() -> Path:
    """PowerShell scripts executed in the guest through the agent."""
    return bundle_dir() / "guest" / "scripts"


def config_dir() -> Path:
    """~/.config/nap-vm/"""
    return _xdg("XDG_CONFIG_HOME", ".config") / APP_NAME


def data_dir() -> Path:
    """~/.local/share/nap-vm/"""
    return _xdg("XDG_DATA_HOME", ".local", "share") / APP_NAME


def state_dir() -> Path:
    """~/.local/state/nap-vm/: the log, the ownership manifest, the watcher's memory."""
    return _xdg("XDG_STATE_HOME", ".local", "state") / APP_NAME


def cache_dir() -> Path:
    """~/.cache/nap-vm/: pinned downloads (virtio drivers, AudioGridder)."""
    return _xdg("XDG_CACHE_HOME", ".cache") / APP_NAME


def cargo_target_dir() -> Path:
    """Build output of the Rust parts (agent, window daemon): kept out of the sources."""
    return cache_dir() / "cargo-target"


def cargo_env() -> dict[str, str]:
    return {**os.environ, "CARGO_TARGET_DIR": str(cargo_target_dir())}


def runtime_dir() -> Path:
    """Runtime dir for sockets (QMP, nap-vmd control, virtiofsd)."""
    value = os.environ.get("XDG_RUNTIME_DIR", "")
    base = Path(value) if value and os.path.isabs(value) else Path(f"/run/user/{os.getuid()}")
    return base / APP_NAME


def systemd_user_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "systemd" / "user"


def bin_dir() -> Path:
    """Where install.sh puts the ``nap-vm`` command and ``setup`` puts ``nap-vmd``."""
    return home() / ".local" / "bin"


def applications_dir() -> Path:
    return _xdg("XDG_DATA_HOME", ".local", "share") / "applications"


def icons_dir() -> Path:
    return _xdg("XDG_DATA_HOME", ".local", "share") / "icons" / "hicolor"
