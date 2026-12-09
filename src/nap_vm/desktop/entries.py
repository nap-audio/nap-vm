# SPDX-License-Identifier: MIT
"""Freedesktop .desktop entry file generation and management."""

from __future__ import annotations

import logging
import shutil
import struct
from pathlib import Path

from nap_vm import owned
from nap_vm.apps import AppInfo
from nap_vm.desktop.menu import (
    FOLDER_KEY,
    category_for_folder,
    install_menu_folder,
    remove_menu_folder,
)
from nap_vm.paths import applications_dir, icons_dir
from nap_vm.units import desktop_exec

log = logging.getLogger(__name__)

DESKTOP_TEMPLATE = """\
[Desktop Entry]
Version=1.0
Type=Application
Name={full_name}
Comment={comment}
Exec={exec_line}
Icon={icon_name}
Categories={categories}
Keywords=windows;{name};
Terminal=false
StartupNotify=true
StartupWMClass={wm_class}
{folder_line}"""

# Default Comment when discovery couldn't pull a real description from
# the app's metadata. Better than nothing — keeps the .desktop spec's
# Comment field non-empty for menu tooltips and file managers.
_DEFAULT_COMMENT = "Windows application (nap-vm)"


def update_desktop_database() -> None:
    """Rebuild the applications ``mimeinfo.cache`` so ``MimeType=`` lines take
    effect — without it, an app's declared file associations never surface in
    the file manager's "Open with" menu (#545). Best-effort: no-op when
    ``update-desktop-database`` isn't installed; never raises.
    """
    import subprocess

    from nap_vm import fx

    tool = shutil.which("update-desktop-database")
    if not tool:
        return
    if fx.DRY_RUN:
        fx.say(f"would run: {tool} {applications_dir()}")
        return
    try:
        subprocess.run(
            [tool, str(applications_dir())],
            check=False,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        log.debug("update-desktop-database failed", exc_info=True)


def install_desktop_entry(app: AppInfo, *, no_display: bool = False) -> Path:
    """Create and install a .desktop file for a Windows app.

    ``no_display=True`` writes ``NoDisplay=true`` so launchers hide the entry
    while file/URL associations and ``gtk-launch`` keep working (the Omarchy
    "Windows Apps" submenu placement relies on this).
    """
    dest_dir = applications_dir()
    icon_name = _install_icon(app)

    from nap_vm.apps import application_id

    # Must match the app_id nap-vmd gives this app's windows.
    wm_class = application_id(app.name)

    # Prefer the app's real description (from exe metadata / .lnk Comment /
    # UWP <Description>); fall back to the generic stamp when blank. Strip
    # newlines and tabs because the .desktop spec keys are line-terminated
    # and a newline mid-Comment would corrupt later keys.
    comment = (app.description or "").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    comment = comment.strip() or _DEFAULT_COMMENT

    # Same line-termination hazard for the Name= key: full_name comes from guest
    # discovery JSON (a compromised/hostile guest could embed a newline to inject
    # arbitrary .desktop keys like Exec= into the launcher spec). Strip control
    # whitespace exactly as Comment= does, and fall back to the slug if blank.
    full_name = (app.full_name or app.name).replace("\n", " ").replace("\r", " ").replace("\t", " ")
    full_name = full_name.strip() or app.name

    # Consolidate every Windows app under the "nap-vm" menu folder (Wine-style)
    # instead of scattering them across native categories. #581 Goal 2: the entry
    # carries the LEAF category for its Start Menu subfolder (just X-nap-vm for a
    # top-level app, or X-nap-vm-<slug-chain> for a foldered one), so it lands in
    # exactly one nested sub-group that the nap-vm .menu fragment defines.
    # App-type discoverability stays via Keywords for menu search.
    folder = (getattr(app, "start_menu_folder", "") or "").strip()
    categories = f"{category_for_folder(folder)};"
    # Record the display folder path so menu.py can rebuild the nested tree +
    # name each .directory. Sanitised upstream; strip stray newlines defensively.
    folder_line = ""
    if folder:
        safe_folder = folder.replace("\n", " ").replace("\r", " ").strip()
        folder_line = f"{FOLDER_KEY}={safe_folder}\n"

    # No MimeType=: a Windows app must never become the implicit handler of a
    # host file type or URL scheme (a zip from the browser would boot the VM).
    content = DESKTOP_TEMPLATE.format(
        exec_line=desktop_exec("open", app.name),
        full_name=full_name,
        name=app.name,
        comment=comment,
        icon_name=icon_name,
        categories=categories,
        wm_class=wm_class,
        folder_line=folder_line,
    )
    if no_display:
        if not content.endswith("\n"):
            content += "\n"
        content += "NoDisplay=true\n"

    desktop_path = dest_dir / f"nap-vm-{app.name}.desktop"
    owned.write_text(desktop_path, content)

    # Ensure the folder definition exists so the category resolves to a named
    # submenu rather than "Lost & Found". Idempotent + best-effort: a failure
    # here must not block the (already written) entry.
    try:
        install_menu_folder()
    except OSError as e:
        log.warning("Could not write nap-vm menu folder definition: %s", e)

    return desktop_path


def remove_desktop_entry(app_name: str) -> None:
    """Remove the .desktop file and icons for a Windows app."""
    apps_dir = applications_dir()
    owned.remove(apps_dir / f"nap-vm-{app_name}.desktop")

    # Icons in scalable/apps (SVG) and the sized dirs (PNG); only nap-vm's own copies.
    hicolor = icons_dir()
    for ext in (".svg", ".png"):
        candidate = hicolor / "scalable" / "apps" / f"nap-vm-{app_name}{ext}"
        if candidate.exists() or candidate.is_symlink():
            owned.remove(candidate)
    for size_dir in hicolor.glob("*x*/apps"):
        for ext in (".svg", ".png"):
            candidate = size_dir / f"nap-vm-{app_name}{ext}"
            if candidate.exists() or candidate.is_symlink():
                owned.remove(candidate)

    # Keep the nested menu tree consistent. The GUI launcher's entry is
    # nap_vm.desktop (no "nap-vm-" prefix), so it never counts here.
    #   - last app gone -> tear the whole folder down (no empty "nap-vm").
    #   - apps remain   -> rebuild so an emptied subfolder's .directory is
    #     pruned and the .menu fragment drops the now-unused node (#581 Goal 2).
    try:
        if apps_dir.exists() and any(apps_dir.glob("nap-vm-*.desktop")):
            install_menu_folder()
        else:
            remove_menu_folder()
    except OSError as e:  # pragma: no cover - defensive, never blocks removal
        log.warning("Could not update nap-vm menu folder definition: %s", e)


_DEFAULT_PNG_SIZE = 32


def _png_dimensions(path: Path) -> tuple[int, int] | None:
    """Read a PNG's pixel dimensions from its IHDR, or None if unreadable.

    Parsed by hand rather than through an image library: nap-vm is stdlib-only
    on 3.11+, and the first 24 bytes are all this needs.
    """
    try:
        with path.open("rb") as fh:
            header = fh.read(24)
    except OSError:
        return None
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    try:
        width, height = struct.unpack(">II", header[16:24])
    except struct.error:
        return None
    if not (0 < width <= 1 << 16) or not (0 < height <= 1 << 16):
        return None
    return width, height


_HICOLOR_SIZES = (16, 22, 24, 32, 48, 64, 96, 128, 256, 512)


def _hicolor_buckets(path: Path) -> list[int]:
    """Standard hicolor size directories a PNG should be installed into.

    Launchers only look in the standard sizes (the Omarchy menu asks for
    48px-ish icons); a PNG filed under its literal size — UWP logos come as
    44x44 or 88x88 — is invisible to them. Install the file into every
    standard directory it can serve without upscaling, plus the next larger
    one so small sources still resolve at the size launchers request.
    """
    dims = _png_dimensions(path)
    size = max(dims) if dims else _DEFAULT_PNG_SIZE
    fits = [s for s in _HICOLOR_SIZES if s <= size]
    larger = [s for s in _HICOLOR_SIZES if s > size]
    buckets = fits + larger[:1]
    return buckets or [_DEFAULT_PNG_SIZE]


def _remove_stale_icon_copies(icon_name: str, *, keep: Path | set[Path]) -> None:
    """Delete this icon from every sized hicolor directory except ``keep``."""
    keep_set = {keep} if isinstance(keep, Path) else set(keep)
    for size_dir in icons_dir().glob("*x*/apps"):
        stale = size_dir / f"{icon_name}.png"
        if stale in keep_set or not (stale.exists() or stale.is_symlink()):
            continue
        owned.remove(stale)


def _install_icon(app: AppInfo) -> str:
    """Install app icon into the hicolor icon theme. Returns the icon name.

    SVG icons go to scalable/apps/; a PNG goes to the sized directory matching
    its real dimensions. Other formats fall back to the default nap-vm icon.
    """
    icon_name = f"nap-vm-{app.name}"

    if not app.icon_path:
        return "nap-vm"

    src = Path(app.icon_path)
    # Refuse symlinks: prevents a stray/malicious link from leaking targets via copy.
    if src.is_symlink() or not src.exists():
        return "nap-vm"

    suffix = src.suffix.lower()
    if suffix == ".svg":
        dest_dir = icons_dir() / "scalable" / "apps"
        dest = dest_dir / f"{icon_name}.svg"
    elif suffix == ".png":
        # Discovered apps only have PNGs extracted from Windows resources at
        # whatever size the resource was (UWP logos: 44x44, 88x88). Install
        # into the standard hicolor sizes so launchers actually find them.
        dests = [
            icons_dir() / f"{bucket}x{bucket}" / "apps" / f"{icon_name}.png"
            for bucket in _hicolor_buckets(src)
        ]
        _remove_stale_icon_copies(icon_name, keep=set(dests))
        for dest in dests:
            owned.copy_file(src, dest)
        return icon_name
    else:
        log.warning(
            "Icon %s for app %s is not SVG or PNG (%s); "
            "hicolor accepts only those. Falling back to default nap-vm icon.",
            src,
            app.name,
            src.suffix,
        )
        return "nap-vm"

    owned.copy_file(src, dest)
    return icon_name
