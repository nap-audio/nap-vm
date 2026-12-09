# SPDX-License-Identifier: MIT
"""Icon installation and cache management."""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from nap_vm import owned
from nap_vm.paths import bundle_dir, icons_dir

log = logging.getLogger(__name__)


def bundled_data_path(*parts: str) -> Path | None:
    """Resolve a file under the bundled ``data/`` tree."""
    for base in (bundle_dir() / "data",):
        candidate = base.joinpath(*parts)
        if not candidate.exists():
            continue
        # Symlink escape guard: prevent leaking files outside the data dir via copy.
        try:
            resolved = candidate.resolve(strict=True)
            base_resolved = base.resolve(strict=True)
        except (OSError, RuntimeError):
            log.warning("Rejecting unresolvable data candidate: %s", candidate)
            continue
        if not resolved.is_relative_to(base_resolved):
            log.warning(
                "Rejecting symlink escape in data candidate: %s -> %s",
                candidate,
                resolved,
            )
            continue
        return candidate
    return None


def install_nap_vm_icon() -> bool:
    """Install the nap-vm icon (scalable SVG) for the user."""
    src = bundled_data_path("icons", "hicolor", "scalable", "apps", "nap-vm.svg")
    if src is None or src.is_symlink():
        log.warning("Bundled nap-vm icon not found")
        return False
    outcome = owned.copy_file(src, icons_dir() / "scalable" / "apps" / "nap-vm.svg")
    if outcome in (owned.CREATED, owned.UPDATED):
        refresh_icon_cache()
    return True


def _ensure_index_theme(icon_dir: Path) -> None:
    """A user hicolor dir needs an index.theme for GTK's cache; create one only when missing
    (nap-vm never edits an existing one)."""
    index = icon_dir / "index.theme"
    if index.exists() or index.is_symlink():
        return
    system_index = Path("/usr/share/icons/hicolor/index.theme")
    if system_index.is_file():
        owned.copy_file(system_index, index)


def refresh_icon_cache() -> None:
    """Refresh the system icon cache after installing one or more icons.

    Safe to call once after a batch of icon installs (e.g. after
    ``persist_discovered`` has written N app icons). Runs the gtk-update-icon-cache,
    xdg-icon-resource, and Plasma sycoca rebuild steps in sequence; each is
    bounded by a 30s timeout. Missing tools are skipped.

    For single-icon workflows, this is also safe to call per icon, but callers
    installing many icons at once should invoke this exactly once at the end
    of the batch to avoid redundant cache rebuilds.
    """
    from nap_vm import fx

    if fx.DRY_RUN:
        fx.say("would refresh the icon cache (gtk-update-icon-cache)")
        return
    icon_dir = icons_dir()
    _ensure_index_theme(icon_dir)
    try:
        result = subprocess.run(
            ["gtk-update-icon-cache", "-f", "-t", str(icon_dir)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            log.debug("gtk-update-icon-cache: %s", result.stderr.strip())
    except FileNotFoundError:
        log.debug("gtk-update-icon-cache not found, skipping")
    except subprocess.TimeoutExpired:
        log.warning("gtk-update-icon-cache timed out after 30s (corrupt cache?)")

    try:
        result = subprocess.run(
            ["xdg-icon-resource", "forceupdate"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            log.warning("xdg-icon-resource failed: %s", result.stderr.strip())
    except FileNotFoundError:
        log.debug("xdg-icon-resource not found, skipping")
    except subprocess.TimeoutExpired:
        log.warning("xdg-icon-resource forceupdate timed out after 30s")

    # KDE Plasma sycoca rebuild; surface failures at debug/warning for diagnosis.
    for cmd in ("kbuildsycoca6", "kbuildsycoca5"):
        if shutil.which(cmd):
            try:
                result = subprocess.run(
                    [cmd, "--noincremental"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if result.returncode != 0:
                    log.warning(
                        "%s exited %d: %s",
                        cmd,
                        result.returncode,
                        result.stderr.strip(),
                    )
            except FileNotFoundError:
                log.debug("%s not found after shutil.which - race or PATH change", cmd)
            except subprocess.TimeoutExpired:
                log.warning("%s timed out after 30s (sycoca rebuild stuck?)", cmd)
            break
