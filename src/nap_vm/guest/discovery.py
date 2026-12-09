# SPDX-License-Identifier: MIT
"""Dynamic discovery of installed Windows apps on the guest.

Runs ``guest/scripts/discover_apps.ps1`` in the guest through nap-vmd's
``exec`` verb; the script prints a JSON array of apps. ``discover_apps`` parses
it into ``DiscoveredApp`` records and ``persist_discovered`` writes them under
the discovered-apps dir that ``nap_vm.apps`` loads.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import shutil
import struct
import tomllib
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nap_vm.apps import discovered_apps_dir as _app_discovered_apps_dir
from nap_vm.config import Config
from nap_vm.paths import guest_scripts_dir
from nap_vm.tomlio import dumps as toml_dumps

log = logging.getLogger(__name__)


# Default discovery /exec budget. Guest-side Start-Menu + AppX enumeration on
# a cold or low-spec guest (e.g. 2-core tiny10) legitimately runs over a
# minute, so the timeout exists only to bound a genuinely wedged guest, not to
# cap normal completion. Generous (5 min) + the single source of truth for
# every caller (provision, `nap-vm app refresh`, GUI Refresh) — a tighter
# per-caller override (the CLI used 30 s) is what made `app refresh` time out
# with "/exec timed out after 29.0s" while a fresh install discovered fine
# (#619). Users on a pathologically slow guest can still raise it with
# `nap-vm app refresh --timeout`.
DEFAULT_DISCOVERY_TIMEOUT = 300

# Upper bound so a runaway guest enumerator can't fill the user's disk.
_MAX_APPS = 500
_MAX_ICON_BYTES = 1_048_576  # 1 MiB per icon
_MAX_NAME_LEN = 255
_MAX_PATH_LEN = 1024

# Bounds for PNG sanity validation (M1). Icons above these dimensions are
# refused even when the bytestream parses cleanly — a 10000x10000 icon is
# either a DoS vector or a mis-export from the guest.
_MAX_PNG_WIDTH = 1024
_MAX_PNG_HEIGHT = 1024

_VALID_SOURCES = frozenset({"uwp", "win32", "steam"})

# Matches AppInfo's _SAFE_NAME_RE contract so a discovered app loads cleanly.
_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_NAME_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]+")

# v0.2.0: junk filter. Discovery scans Registry App Paths, Start Menu
# shortcuts, UWP packages, and shim dirs — that union surfaces a lot of
# non-apps: uninstallers, helpers, redistributables, inbox UWP plumbing
# whose display name failed to resolve. Drop these before they ever
# reach the host's persisted layout / GUI. Set
# ``NAP_VM_DISCOVERY_INCLUDE_ALL=1`` in the environment to disable
# filtering for debugging. Uninstallers are recognised by their target, never
# by name: "iLok License Manager" is a product. Readme / license / EULA
# shortcuts never get here (the guest only emits .exe targets).
_JUNK_NAME_PATTERNS = (
    re.compile(r"(?i)\b(setup|installer|install)\b"),
    re.compile(r"(?i)\bupdater?\b"),
    re.compile(r"(?i)\bupgrade\b"),
    re.compile(r"(?i)\brepair\b"),
    re.compile(r"(?i)\bcrash"),
    re.compile(r"(?i)\bhelper\b"),
    re.compile(r"(?i)redist(ributable)?"),
    re.compile(r"(?i)bug ?report"),
    re.compile(r"(?i)report a (bug|problem)"),
    re.compile(r"(?i)send.+feedback"),
    re.compile(r"(?i)visual c\+\+"),
    re.compile(r"(?i)\bdotnet\b"),
    re.compile(r"(?i)\.net (framework|runtime|core)"),
)

# Uninstaller targets: Inno Setup's unins000.exe, uninstall*.exe, and
# `msiexec /x {GUID}` (or /uninstall).
_UNINSTALLER_EXE_RE = re.compile(r"(?i)^(unins\d*|uninstall\w*)\.exe$")
_MSIEXEC_REMOVE_RE = re.compile(r"(?i)(^|\s)/(x|uninstall)\b")

# Specific Windows binaries that are dependencies / runtimes / inbox
# accessibility tools — never useful as integrated Linux apps.
_JUNK_EXE_BASENAMES = frozenset(
    {
        "uninst.exe",
        "uninst000.exe",
        "setup.exe",
        "install.exe",
        "installer.exe",
        "vc_redist.x64.exe",
        "vc_redist.x86.exe",
        "vcredist_x64.exe",
        "vcredist_x86.exe",
        "dotnetfx.exe",
        "ndp48-x86-x64-allos-enu.exe",
        "crashpad_handler.exe",
        "crashreporter.exe",
        "msedge_proxy.exe",
        "msedgewebview2.exe",
        "applicationframehost.exe",
        "runtimebroker.exe",
        "narrator.exe",
        "magnify.exe",
        "osk.exe",
        "regedit.exe",
        "powershell_ise.exe",
    }
)


def _is_junk_entry(name: str, executable: str, source: str, args: str = "") -> bool:
    """Return True when a discovered entry should be hidden as junk.

    Filters by display-name patterns (setup / redist / …), by executable
    (uninstallers, vcredist, crashpad_handler, …), and — for UWP
    — by detection of unresolved PackageFamilyName fallbacks where
    the display name still looks like a dotted identifier
    (``Microsoft.AAD.BrokerPlugin``) rather than a real human label.
    """
    name_stripped = name.strip()
    if not name_stripped:
        return True

    for pattern in _JUNK_NAME_PATTERNS:
        if pattern.search(name_stripped):
            return True

    # Windows paths use backslash separators, but discovery runs on Linux
    # so os.path.basename treats the whole string as one component. Split
    # on either separator manually.
    base = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base in _JUNK_EXE_BASENAMES or _UNINSTALLER_EXE_RE.match(base):
        return True
    if base == "msiexec.exe" and _MSIEXEC_REMOVE_RE.search(args):
        return True

    # UWP entries whose DisplayName failed to resolve fall back to
    # PackageFamilyName (e.g. "Microsoft.AAD.BrokerPlugin"). Real
    # user-facing UWP apps almost always have spaces or non-dotted
    # names ("Calculator", "Microsoft To Do"). Allowlist the dotted
    # names we know are real apps so legitimate Microsoft.* packages
    # aren't dropped along with the junk plumbing.
    if source == "uwp" and "." in name_stripped and " " not in name_stripped:
        if name_stripped.lower() not in _UWP_DOTTED_ALLOWLIST:
            return True

    return False


# Known-good UWP package names whose DisplayName resolves to a dotted
# identifier rather than a human label (because the manifest's display
# name uses an ms-resource: indirection that PowerShell can't resolve in
# a non-interactive session). Comparison is lowercase.
_UWP_DOTTED_ALLOWLIST = frozenset(
    n.lower()
    for n in (
        "Microsoft.WindowsCalculator",
        "Microsoft.WindowsTerminal",
        "Microsoft.Paint",
        "Microsoft.ScreenSketch",
        "Microsoft.WindowsCamera",
        "Microsoft.WindowsAlarms",
        "Microsoft.WindowsMaps",
        "Microsoft.WindowsSoundRecorder",
        "Microsoft.WindowsNotepad",
        "Microsoft.MicrosoftStickyNotes",
        "Microsoft.MSPaint",
        "Microsoft.GetHelp",
        "Microsoft.YourPhone",
        "Microsoft.Todos",
        "windows.immersivecontrolpanel",
    )
)


class DiscoveryError(RuntimeError):
    """Guest-side discovery could not complete (link down, script failure, bad JSON)."""


@dataclass
class DiscoveredApp:
    name: str
    full_name: str
    executable: str
    description: str = ""  # one-line tooltip / .desktop Comment field
    args: str = ""
    source: str = "win32"  # uwp | win32 | steam
    wm_class_hint: str = ""
    launch_uri: str = ""  # UWP AUMID (shell:AppsFolder\<AUMID>) when source == "uwp"
    # SHA256 of the guest executable (from discover_apps.ps1's Get-FileHash).
    # Lets persist_discovered() skip re-extracting an app whose exe is unchanged,
    # and the periodic icon-refresh re-extract only apps whose exe changed (an
    # app update). Empty for UWP entries / when the guest couldn't hash it.
    exe_hash: str = ""
    icon_bytes: bytes = field(default=b"", repr=False)
    # Filled by persist_discovered() after the on-disk layout is
    # materialised. Empty on freshly-parsed instances.
    slug: str = ""  # sanitized app name slug (same as `name` after persist)
    icon_path: str = ""  # absolute path to persisted PNG/SVG, or ""
    # Hybrid filter classification — set by persist_discovered() based on
    # the curated allowlist / noise denylist + any prior user override.
    hidden: bool = False
    hidden_pinned: bool = False  # the user's explicit choice: written even when False
    essential: bool = False
    # The app's Start Menu subfolder, relative + sanitized ("/"-joined); "" = top-level.
    start_menu_folder: str = ""
    # True when the guest entry was a Start-menu AppID that resolves to a plain
    # executable (see resolve_start_menu_appid): it was rewritten into a win32
    # entry. Dedupe prefers this entry's name over a duplicate found through a
    # Start-menu .lnk, because it is the name Windows itself shows. Never
    # persisted to app.toml.
    from_start_appid: bool = False


# --- Hybrid filter: essentials allowlist + noise denylist -----------------
#
# Auto-discovery surfaces 40-50 entries on a stock Windows 11 install — many
# are system shims (LicenseManagerShellExt, WindowsPackageManagerServer,
# DesktopPackageMetadata, …) that no user wants in their app menu, and a few
# OS staples (File Explorer, Settings) don't appear at all because they
# aren't enumerated as Start Menu .lnk files. The hybrid filter:
#
#   1. ESSENTIAL_APPS — guarantees the staples are present (synthesizes a
#      stub when the scan missed them).
#   2. NOISE_PATTERNS — auto-flags known system shims as ``hidden=True`` so
#      the GUI grid filters them by default. Users can unhide via the GUI.
#   3. User overrides win — if a prior app.toml has explicit ``hidden=true``
#      / ``hidden=false``, that decision persists across the next scan.

# Curated essentials. Each entry's `name` becomes the slug and must satisfy
# _SAFE_NAME_RE (lowercase, hyphens). `launch_uri` for UWP triggers the
# shell:AppsFolder\<AUMID> launcher path; `executable` is what the agent launches
# otherwise.
ESSENTIAL_APPS: tuple[dict[str, str], ...] = (
    {
        "name": "file-explorer",
        "full_name": "File Explorer",
        "executable": "C:\\Windows\\explorer.exe",
        # explorer.exe launched without arguments tries to take over as
        # the user shell and shows no window. shell:MyComputerFolder
        # opens the "This PC" view as a normal explorer window instead.
        "args": "shell:MyComputerFolder",
        "description": "Browse files and folders on the Windows guest",
        "wm_class_hint": "explorer",
        "source": "win32",
    },
    {
        "name": "calculator",
        "full_name": "Calculator",
        "executable": "explorer.exe",
        "launch_uri": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
        "description": "Calculator app from the Windows guest",
        "wm_class_hint": "calculator",
        "source": "uwp",
    },
    {
        "name": "settings",
        "full_name": "Settings",
        "executable": "explorer.exe",
        "launch_uri": (
            "windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel"
        ),
        "description": "Open the Windows guest's Settings panel",
        "wm_class_hint": "settings",
        "source": "uwp",
    },
)

# Slugs in this set never get auto-hidden, even if a NOISE_PATTERN matches.
# (No essentials should match a NOISE_PATTERN today, but keep the rule
# explicit so future denylist edits can't accidentally hide a staple.)
_ESSENTIAL_SLUGS = frozenset(e["name"] for e in ESSENTIAL_APPS)

# Slug regexes that get auto-hidden. Lowercase + hyphens because that's the
# slug shape (sanitized name). Patterns are intentionally narrow to avoid
# catching legitimate apps; a false positive can be reverted with the GUI's
# Show toggle, but a false negative (visible noise) is what users complain
# about, so we err toward narrow patterns and let users hide more if they
# want. Add new entries here when a noisy app surfaces in the wild.
import re as _re  # noqa: E402 — local alias keeps the patterns readable inline

NOISE_PATTERNS: tuple[_re.Pattern[str], ...] = tuple(
    _re.compile(p, _re.IGNORECASE)
    for p in (
        # System shims and COM/IPC servers — never user-facing.
        r"^license-?manager-?shell-?ext$",
        r".*shell-?ext$",
        r".*-com-server$",
        r".*-package-manager-server.*",
        r"^widgets-?platform-?runtime$",
        r"^desktop-?package-?metadata$",
        r"^microsoft-?store-?server$",
        r"^microsoft-?r-?contacts-?import-?tool$",
        # Internet Explorer is end-of-life and shouldn't be promoted.
        r"^internet-explorer$",
        r"^diagnostics-utility-for-internet-explorer$",
    )
)


def _matches_noise(slug: str) -> bool:
    """True when `slug` matches any NOISE_PATTERN. Whitelist always wins."""
    if slug in _ESSENTIAL_SLUGS:
        return False
    return any(p.match(slug) for p in NOISE_PATTERNS)


def _existing_hidden_override(app_dir: Path) -> bool | None:
    """Return the user's prior `hidden` override if app.toml exists.

    None means "no prior decision" — let the auto-classifier decide. True
    or False means the user explicitly set it via the GUI Hide/Show
    action and we must preserve their choice across rediscovery.
    """
    toml_path = app_dir / "app.toml"
    if not toml_path.exists():
        return None
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError):
        return None
    if "hidden" not in data:
        return None
    val = data.get("hidden")
    return bool(val) if isinstance(val, bool) else None


def _unchanged_on_disk(app_dir: Path, exe_hash: str) -> bool:
    """True if ``app_dir`` already holds this exe hash AND still has an icon.

    The checksum gate for persist_discovered: an unchanged exe + a present icon
    means there is nothing to re-extract, so the entry can be left as-is. A
    missing icon forces a rewrite even on an unchanged hash so a previously
    icon-less entry can pick one up.
    """
    toml_path = app_dir / "app.toml"
    if not toml_path.exists():
        return False
    if not any((app_dir / f"icon.{ext}").exists() for ext in ("png", "svg")):
        return False
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError):
        return False
    prior = data.get("exe_hash", "")
    return isinstance(prior, str) and prior.lower() == exe_hash.lower()


def _merge_essentials(scanned: list[DiscoveredApp]) -> list[DiscoveredApp]:
    """Add ESSENTIAL_APPS stubs for any essential not already in `scanned`.

    Match is by slug — if discovery already produced (e.g.) `file-explorer`,
    the existing entry wins (it has the real icon bytes). Synthesized stubs
    have no icon; the GUI falls back to a default icon glyph for them.
    """
    seen_slugs = {a.name for a in scanned}
    out = list(scanned)
    for spec in ESSENTIAL_APPS:
        slug = spec["name"]
        if slug in seen_slugs:
            # Mark the existing entry as essential so it's flagged in
            # the GUI / can never be hidden by the noise denylist.
            for app in out:
                if app.name == slug:
                    app.essential = True
                    break
            continue
        out.append(
            DiscoveredApp(
                name=slug,
                full_name=spec.get("full_name", slug),
                executable=spec.get("executable", ""),
                description=spec.get("description", ""),
                args=spec.get("args", ""),
                source=spec.get("source", "win32"),
                wm_class_hint=spec.get("wm_class_hint", ""),
                launch_uri=spec.get("launch_uri", ""),
                essential=True,
            )
        )
    return out


def discovered_apps_dir() -> Path:
    """Path under which persisted discovered apps are stored.

    Thin alias over ``nap_vm.apps.discovered_apps_dir`` so callers
    of ``core.discovery`` don't need a second import. Kept separate
    from bundled and user-authored entries so a rediscovery run can
    safely clear/replace only discovered entries.
    """
    return _app_discovered_apps_dir()


def _ps_script_path() -> Path:
    """Locate ``guest/scripts/discover_apps.ps1`` via :func:`bundle_dir`."""
    return guest_scripts_dir() / "discover_apps.ps1"


def discover_apps(
    cfg: Config, timeout: int = DEFAULT_DISCOVERY_TIMEOUT
) -> tuple[list[DiscoveredApp], list[str]]:
    """Run guest-side discovery and return the parsed apps and app URL schemes.

    The script waits in the guest for AppXSvc and the Start Menu to settle
    before enumerating, so one run is enough.

    Raises:
        DiscoveryError: link down, script failure, timeout, or malformed output.
    """
    from nap_vm import daemon

    script = _ps_script_path()
    try:
        script_body = script.read_text(encoding="utf-8")
    except OSError as e:
        raise DiscoveryError(f"Cannot read discovery script {script}: {e}") from e
    try:
        daemon.ensure_running()  # also waits for the agent link
        result = daemon.exec(script_body, timeout)
    except daemon.DaemonError as e:
        raise DiscoveryError(f"Discovery channel failure: {e}") from e
    if result.rc != 0:
        raise DiscoveryError(f"Discovery script failed (rc={result.rc}): {result.stderr.strip()}")
    return _parse_discovery_output(result.stdout)


# URL schemes Windows or a browser owns; the rest are apps' own (sign-in redirects).
_SYSTEM_SCHEMES = frozenset(
    {
        "http",
        "https",
        "ftp",
        "mailto",
        "file",
        "bingmaps",
        "tel",
        "callto",
        "search",
        "search-ms",
        "shell",
        "res",
        "about",
        "javascript",
        "vbscript",
        "napvmurl",
    }
)
_SYSTEM_SCHEME_PREFIXES = ("ms-", "microsoft-edge", "windows", "xbox")
# Inbox handlers (explorer, rundll32 shell dlls, WMP, IE, Edge) and our own agent in C:\OEM.
_SYSTEM_EXE_RE = re.compile(
    r"(?i)^[a-z]:\\(windows|oem)\\"
    r"|\\(microsoft\\edge|internet explorer|windows media player|windows mail|windows nt)\\"
)
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")


def app_url_schemes(raw: object) -> list[str]:
    """Lowercase app URL schemes from the guest's ``_schemes`` list, system ones dropped."""
    out: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        scheme, exe = str(item.get("scheme", "")).lower(), str(item.get("exe", ""))
        if (
            _SCHEME_RE.match(scheme)
            and scheme not in _SYSTEM_SCHEMES
            and not scheme.startswith(_SYSTEM_SCHEME_PREFIXES)
            and not _SYSTEM_EXE_RE.search(exe)
        ):
            out.add(scheme)
    return sorted(out)


def _parse_discovery_output(stdout: str) -> tuple[list[DiscoveredApp], list[str]]:
    """Parse the JSON array emitted by ``discover_apps.ps1``: apps and app URL schemes."""
    text = stdout.strip()
    if not text:
        return [], []

    # PowerShell may prepend a UTF-8 BOM to Out-String/ConvertTo-Json output.
    if text.startswith("﻿"):
        text = text[1:]

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as e:
        snippet = text[:200].replace("\n", " ")
        raise DiscoveryError(f"Malformed discovery JSON: {e}; head={snippet!r}") from e

    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise DiscoveryError(f"Discovery JSON must be an array, got {type(raw).__name__}.")

    apps: list[DiscoveredApp] = []
    schemes: list[str] = []
    truncated = False
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        if "_schemes" in entry:
            schemes = app_url_schemes(entry["_schemes"])
            continue
        if entry.get("_truncated") is True:
            truncated = True
            continue
        if len(apps) >= _MAX_APPS:  # keep scanning: `_schemes` comes last
            truncated = True
            continue
        parsed = _entry_to_discovered(entry)
        if parsed is not None:
            apps.append(parsed)

    if truncated:
        log.warning(
            "Discovery output was truncated (>%d apps or guest-side clip); showing the first %d.",
            _MAX_APPS,
            len(apps),
        )
    return _dedupe_by_executable(apps), schemes


# --- Start-menu AppIDs / executable identity -------------------------------

# Known-folder GUIDs Windows uses as the first component of a Start Menu AppID
# that points straight at a Win32 executable. Some editions' Calculator is the
# canonical case: its Start-menu AppID is
# ``{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\win32calc.exe`` (= System32). Such an
# AppID is NOT a UWP AUMID: handing it to ``explorer.exe shell:AppsFolder\<…>``
# opens no window, while the .lnk-derived entry for the very same exe shows up
# under a second name. Expanding the GUID to ``C:\Windows\…`` makes the two
# entries comparable (see :func:`_normalize_exe_path`).
_KNOWN_FOLDER_GUIDS: dict[str, str] = {
    "{1ac14e77-02e7-4e5d-b744-2eb1ae5198b7}": r"c:\windows\system32",
    "{6d809377-6af0-444b-8957-a3773f02200e}": r"c:\program files",
    "{7c5a40ef-a0fb-4bfc-874a-c0f2e0b9fa8e}": r"c:\program files (x86)",
    "{f38bf404-1d43-42f2-9305-67de0b28fc23}": r"c:\windows",
}

# Environment prefixes a guest may use instead of a drive path. The guest only
# ever runs on Windows, whose defaults are the ones below; an unknown variable
# is left alone and simply fails the absolute-path test below.
_ENV_PATH_PREFIXES: dict[str, str] = {
    "%windir%": r"c:\windows",
    "%systemroot%": r"c:\windows",
    "%programfiles%": r"c:\program files",
    "%programfiles(x86)%": r"c:\program files (x86)",
}


def _expand_known_folder(path: str) -> str:
    """Expand one leading known-folder GUID or %ENV% prefix to a real path."""
    value = path.strip().strip('"').replace("/", "\\")
    match = re.match(r"^(\{[0-9a-fA-F-]{36}\})\\(.*)$", value)
    if match:
        root = _KNOWN_FOLDER_GUIDS.get(match.group(1).lower())
        return f"{root}\\{match.group(2)}" if root else value
    head, sep, tail = value.partition("\\")
    root = _ENV_PATH_PREFIXES.get(head.lower())
    return f"{root}\\{tail}" if root and sep else value


def resolve_start_menu_appid(appid: str) -> str:
    """Return the executable a Start-menu AppID runs, or ``""``.

    A real UWP AUMID carries a package family (``Pkg!App``) and keeps the
    ``shell:AppsFolder`` launcher; a plain Win32 Start-menu entry instead uses
    ``{KnownFolderGUID}\\file.exe`` or an absolute path. Those must launch the
    executable itself -- ``explorer.exe shell:AppsFolder\\<that AppID>`` opens
    no window at all.
    """
    value = appid.strip()
    if not value or "!" in value or not value.lower().endswith(".exe"):
        return ""
    expanded = _expand_known_folder(value)
    if not re.match(r"^[a-z]:\\", expanded.lower()):
        return ""
    return expanded


def _normalize_exe_path(path: str) -> str:
    """Case/format-insensitive identity for a Windows executable path.

    The guest and the Start Menu disagree about case (``C:\\WINDOWS\\system32``
    vs ``C:\\Windows\\System32``) and a Start-menu AppID may still carry a
    KnownFolder GUID prefix, so expand those, unify the separators and
    lowercase before comparing two entries for the same program.
    """
    value = _expand_known_folder(path).replace("/", "\\").strip().strip('"')
    return re.sub(r"\\+", "\\\\", value).lower()


def _merge_duplicate(a: DiscoveredApp, b: DiscoveredApp) -> DiscoveredApp:
    """Merge two entries that point at the same executable into one.

    The Start-menu AppID entry keeps its name (and therefore its slug) -- that
    is the label Windows itself shows for the program. The icon comes from
    whichever entry has one.
    """
    if b.from_start_appid and not a.from_start_appid:
        a, b = b, a
    if not a.icon_bytes and b.icon_bytes:
        a.icon_bytes = b.icon_bytes
    if not a.exe_hash and b.exe_hash:
        a.exe_hash = b.exe_hash
    if not a.description:
        a.description = b.description
    if not a.args:
        a.args = b.args
    if not a.wm_class_hint:
        a.wm_class_hint = b.wm_class_hint
    log.info("Deduped %r into %r (same executable %s)", b.name, a.name, a.executable)
    return a


def _dedupe_by_executable(apps: list[DiscoveredApp]) -> list[DiscoveredApp]:
    """Collapse discovered entries that name the same Windows executable.

    One program reaches us twice whenever the Start Menu exposes it both as an
    AppID pointing at the exe and as a .lnk shortcut (Calculator: AppID name
    "Calculator", .lnk name "Windows Calculator"). Keyed by the normalized exe
    path, so the user gets one row -- the Start-menu one, which is also the one
    that actually launches. Entries without a path (UWP install locations) are
    never merged.
    """
    out: list[DiscoveredApp] = []
    index: dict[str, int] = {}
    for app in apps:
        key = _normalize_exe_path(app.executable)
        if "\\" not in key:
            out.append(app)
            continue
        pos = index.get(key)
        if pos is None:
            index[key] = len(out)
            out.append(app)
        else:
            out[pos] = _merge_duplicate(out[pos], app)
    return out


# #581 Goal 2: bounds for the Start Menu folder path mirrored into the menu.
_MAX_FOLDER_DEPTH = 4
_MAX_FOLDER_COMPONENT_LEN = 48


def _sanitize_start_menu_folder(raw: object) -> str:
    """Normalise a guest-reported Start Menu subfolder into a safe relative path.

    The value becomes both an XDG menu node and a ``.directory`` filename slug,
    so a hostile/odd guest must not be able to smuggle path traversal, absolute
    paths, control characters, or unbounded depth. Returns a ``/``-joined path
    of cleaned components (display text preserved — spaces/case kept), or ``""``
    for top-level / unusable input.
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    components: list[str] = []
    for part in raw.replace("\\", "/").split("/"):
        # Strip control chars (incl. newlines — .directory is line-terminated)
        # and surrounding whitespace/dots.
        cleaned = "".join(ch for ch in part if ch.isprintable()).strip().strip(".")
        if not cleaned or cleaned in (".", ".."):
            continue
        if ":" in cleaned:  # drive letters / NTFS ADS — never a real subfolder
            continue
        components.append(cleaned[:_MAX_FOLDER_COMPONENT_LEN])
        if len(components) >= _MAX_FOLDER_DEPTH:
            break
    return "/".join(components)


def _entry_to_discovered(entry: dict[str, Any]) -> DiscoveredApp | None:
    """Validate and convert one JSON entry into a ``DiscoveredApp``."""
    raw_name = entry.get("name")
    path = entry.get("path")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    if not isinstance(path, str) or not path.strip():
        return None
    if len(raw_name) > _MAX_NAME_LEN or len(path) > _MAX_PATH_LEN:
        return None

    source = entry.get("source", "win32")
    if source not in _VALID_SOURCES:
        source = "win32"

    args = entry.get("args", "")
    if not isinstance(args, str) or len(args) > _MAX_PATH_LEN:
        args = ""

    description = entry.get("description", "")
    if not isinstance(description, str):
        description = ""
    # Bound the description so a hostile guest can't fill the .desktop
    # Comment field with megabytes of garbage.
    description = description.strip()[:512]

    wm_class_hint = entry.get("wm_class_hint", "")
    if not isinstance(wm_class_hint, str) or len(wm_class_hint) > _MAX_NAME_LEN:
        wm_class_hint = ""

    launch_uri = entry.get("launch_uri", "")
    if not isinstance(launch_uri, str) or len(launch_uri) > _MAX_PATH_LEN:
        launch_uri = ""

    # A Start-menu AppID that is really a plain executable path is not a UWP
    # app: launching it through explorer.exe shell:AppsFolder opens no window.
    # Rewrite it into a win32 entry that runs the exe, and remember that it
    # carried the Start-menu name so dedupe can prefer it.
    resolved_exe = resolve_start_menu_appid(launch_uri) if launch_uri else ""
    if resolved_exe:
        source = "win32"
        launch_uri = ""

    # SHA256 hex (64 chars) of the guest exe; reject anything else so a hostile
    # guest can't stuff junk into the persisted profile / change-detection key.
    exe_hash = entry.get("exe_hash", "")
    if not isinstance(exe_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", exe_hash):
        exe_hash = ""
    else:
        exe_hash = exe_hash.lower()

    # UWP entries must have a launch_uri (AUMID); otherwise they are unlaunchable.
    if source == "uwp" and not launch_uri:
        return None

    # v0.2.0: drop common Windows junk (uninstallers, helpers, redistributables,
    # unresolved UWP package fallbacks). Bypass with NAP_VM_DISCOVERY_INCLUDE_ALL=1.
    if not os.environ.get("NAP_VM_DISCOVERY_INCLUDE_ALL") and _is_junk_entry(
        raw_name, path, source, args
    ):
        return None

    icon_b64 = entry.get("icon_b64", "")
    icon_bytes = b""
    if isinstance(icon_b64, str) and icon_b64:
        try:
            icon_bytes = base64.b64decode(icon_b64, validate=True)
        except (binascii.Error, ValueError):
            icon_bytes = b""
        if len(icon_bytes) > _MAX_ICON_BYTES:
            icon_bytes = b""

    slug = _slugify_name(raw_name)
    if not slug:
        return None

    start_menu_folder = _sanitize_start_menu_folder(entry.get("start_menu_folder", ""))
    return DiscoveredApp(
        name=slug,
        full_name=raw_name.strip(),
        executable=resolved_exe or path.strip(),
        description=description,
        args=args,
        source=source,
        wm_class_hint=wm_class_hint,
        launch_uri=launch_uri,
        exe_hash=exe_hash,
        icon_bytes=icon_bytes,
        start_menu_folder=start_menu_folder,
        from_start_appid=bool(resolved_exe),
    )


def _slugify_name(raw: str) -> str:
    """Convert a display name into a safe AppInfo ``name`` slug.

    Lowercases, replaces runs of unsafe chars with ``-``, trims leading
    and trailing dashes and underscores, and bounds the length.

    A name with NO ASCII-safe characters at all (e.g. a purely Chinese /
    Japanese / Korean app name) would otherwise sanitize to an empty slug and
    the app would be silently dropped from discovery (#553). The slug is only
    an internal key (the ``.desktop`` filename, ``/wm-class``, and
    ``nap-vm app run <slug>``); the human-visible name is ``full_name``, which
    keeps the original characters. So when sanitization is empty we fall back to
    a STABLE ASCII slug derived from the raw name (same name -> same slug, so a
    re-scan doesn't duplicate it) instead of discarding the app.
    """
    raw = raw.strip()
    slug = _NAME_SANITIZE_RE.sub("-", raw.lower()).strip("-_")
    if not slug:
        if not raw:
            return ""
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
        return f"app-{digest}"
    if len(slug) > 64:
        slug = slug[:64].rstrip("-_")
    if not _SAFE_NAME_RE.match(slug):
        return ""
    return slug


def persist_discovered(
    apps: list[DiscoveredApp],
    target_dir: Path | None = None,
    replace: bool = True,
    *,
    add_essentials: bool = True,
) -> list[Path]:
    """Write discovered apps as ``<dir>/<name>/{app.toml, icon.*}`` entries.

    Args:
        apps: Output of ``discover_apps``.
        target_dir: Destination root. Defaults to ``discovered_apps_dir()``.
        replace: If True, removes any existing per-app subdir before
            writing. Bundled / user-authored entries are untouched —
            only the discovered tree is affected.

    Returns:
        List of ``app.toml`` paths written (skipped entries are
        omitted).
    """
    root = target_dir if target_dir is not None else discovered_apps_dir()
    if target_dir is None:
        from nap_vm import owned

        # nap-vm's own tree: `uninstall` removes it whole. A folder there that nap-vm did not
        # create is not written into.
        if owned.own_tree(root) == owned.SKIP_FOREIGN:
            raise DiscoveryError(f"{root} exists but nap-vm did not create it; not writing there")
    root.mkdir(parents=True, exist_ok=True)

    # #581: whether the SCAN itself returned anything (captured before
    # essentials are merged in). Gates the orphan-prune below so a failed /
    # empty discovery — which would otherwise leave only synthesized essentials
    # — can never wipe the existing menu.
    had_real_apps = bool(apps)

    # Hybrid filter step — guarantee essentials are present (synthesizing
    # stubs when the scan missed them) before we touch disk. Tests can
    # opt out via ``add_essentials=False`` to keep their fixtures
    # isolated from the curated list.
    if add_essentials:
        apps = _merge_essentials(apps)

    written: list[Path] = []
    seen: set[str] = set()
    for app in apps:
        if app.name in seen:
            continue
        if not _SAFE_NAME_RE.match(app.name):
            continue
        seen.add(app.name)

        app_dir = root / app.name

        # Checksum gate: if the guest reported an exe hash and it matches the
        # one already on disk, AND that entry still has its icon, the app is
        # unchanged -- leave it untouched. This is what makes a periodic refresh
        # cheap (re-extract only apps whose exe changed = an app update) and
        # keeps an unchanged app's icon stable. Skipped for UWP / hashless
        # entries (exe_hash ""), which always re-write as before.
        if replace and app.exe_hash and _unchanged_on_disk(app_dir, app.exe_hash):
            written.append(app_dir / "app.toml")
            continue

        # Read the user's prior hidden override BEFORE the rmtree below
        # nukes it; the override (None / True / False) decides what gets
        # stamped into the new app.toml so the user's choice is sticky
        # across rediscovery sweeps.
        prior_override = _existing_hidden_override(app_dir)

        if replace and app_dir.exists():
            _safe_rmtree(app_dir, root)
        app_dir.mkdir(parents=True, exist_ok=True)

        # Stamp the contract fields cli/gui callers rely on (I2). slug
        # mirrors `name` post-sanitisation; icon_path is filled below
        # only when a valid image is written.
        app.slug = app.name
        app.icon_path = ""

        # Resolve hidden state in priority order: explicit user override
        # (None means no override) > essentials (never auto-hidden) >
        # noise denylist (auto-hide). Result lands in app.toml so
        # AppInfo.hidden reflects it on next load.
        if prior_override is not None:
            app.hidden = prior_override
            app.hidden_pinned = True
        elif app.essential:
            app.hidden = False
        else:
            app.hidden = _matches_noise(app.name)

        toml_path = app_dir / "app.toml"
        try:
            toml_path.write_text(_render_app_toml(app), encoding="utf-8")
        except OSError as e:
            log.warning("Could not write %s: %s", toml_path, e)
            continue

        if app.icon_bytes:
            icon_ext = _sniff_icon_ext(app.icon_bytes)
            icon_ok = True
            if icon_ext == "png" and not _validate_png_bytes(app.icon_bytes):
                # M1: malformed / oversized / CRC-broken PNG from a
                # compromised guest must not abort the run. Skip this
                # app's icon but keep the entry.
                log.warning(
                    "Rejecting malformed PNG icon for %s; writing entry without icon.", app.name
                )
                icon_ok = False
            if icon_ext and icon_ok:
                icon_target = app_dir / f"icon.{icon_ext}"
                try:
                    icon_target.write_bytes(app.icon_bytes)
                    app.icon_path = str(icon_target.resolve())
                except OSError as e:
                    log.warning("Could not write icon for %s: %s", app.name, e)

        written.append(toml_path)

    # #581: prune ORPHANED discovered entries — per-app dirs from a previous
    # (larger) scan that this scan no longer produced. This is what makes a
    # refresh MIGRATE the menu: when the Start-Menu-only default shrinks the set
    # (or an app is uninstalled in the guest), the stale ``discovered/<slug>``
    # dir is removed here, so list_available_apps() drops it and the downstream
    # ``app refresh`` .desktop cleanup removes its launcher. Guards:
    #   * only on ``replace`` (the full-replacement contract), and only when the
    #     scan returned real apps (``had_real_apps``) — a failed/empty discovery
    #     must never wipe the menu down to essentials.
    #   * scoped to ``root`` (the discovered tree); user_apps_dir() is a separate
    #     directory and is never enumerated here, so manually-added apps are
    #     untouched.
    if replace and had_real_apps:
        try:
            children = list(root.iterdir())
        except OSError:
            children = []
        for child in children:
            if child.name in seen or not child.is_dir():
                continue
            if not _SAFE_NAME_RE.match(child.name):
                continue
            _safe_rmtree(child, root)
        # The tree's mtime is the time of the last real scan: nap-vmd refreshes on link up
        # once it is a day old.
        os.utime(root)

    return written


def _render_app_toml(app: DiscoveredApp) -> str:
    """Render a ``DiscoveredApp`` into the AppInfo-loadable TOML shape."""
    data: dict[str, Any] = {
        "name": app.name,
        "full_name": app.full_name,
        "executable": app.executable,
    }
    if app.args:
        data["args"] = app.args
    if app.description:
        data["description"] = app.description
    if app.source:
        data["source"] = app.source
    if app.wm_class_hint:
        data["wm_class_hint"] = app.wm_class_hint
    if app.launch_uri:
        data["launch_uri"] = app.launch_uri
    if app.exe_hash:
        data["exe_hash"] = app.exe_hash
    if app.start_menu_folder:
        data["start_menu_folder"] = app.start_menu_folder
    # Emit hidden / essential when set so AppInfo.load_app picks them up. The default-False
    # side stays absent to keep toml diffs minimal, except an explicit user "show", which
    # must survive the next sweep (else the denylist hides the app again).
    if app.hidden or app.hidden_pinned:
        data["hidden"] = app.hidden
    if app.essential:
        data["essential"] = True
    return toml_dumps(data)


def _sniff_icon_ext(data: bytes) -> str:
    """Return ``'png'``, ``'svg'``, or ``''`` based on the icon header."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    head = data[:256].lstrip().lower()
    if head.startswith(b"<?xml") or head.startswith(b"<svg"):
        return "svg"
    return ""


def _validate_png_bytes(data: bytes) -> bool:
    """True only for a structurally valid PNG: IHDR first with sane dimensions,
    every chunk CRC valid, terminated by IEND. Never raises."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    try:
        if len(data) < 8 + 12:  # magic + at least one chunk header+CRC
            return False
        pos = 8  # past the magic
        saw_ihdr = False
        saw_iend = False
        width = 0
        height = 0

        while pos < len(data):
            if pos + 8 > len(data):
                return False
            length = struct.unpack(">I", data[pos : pos + 4])[0]
            chunk_type = data[pos + 4 : pos + 8]
            if length > len(data):  # obviously bogus length prefix
                return False
            data_start = pos + 8
            data_end = data_start + length
            crc_end = data_end + 4
            if crc_end > len(data):
                return False

            declared_crc = struct.unpack(">I", data[data_end:crc_end])[0]
            actual_crc = zlib.crc32(data[pos + 4 : data_end]) & 0xFFFFFFFF
            if declared_crc != actual_crc:
                return False

            if not saw_ihdr:
                if chunk_type != b"IHDR" or length != 13:
                    return False
                width = struct.unpack(">I", data[data_start : data_start + 4])[0]
                height = struct.unpack(">I", data[data_start + 4 : data_start + 8])[0]
                if width == 0 or height == 0:
                    return False
                if width > _MAX_PNG_WIDTH or height > _MAX_PNG_HEIGHT:
                    return False
                saw_ihdr = True
            elif chunk_type == b"IEND":
                if length != 0:
                    return False
                saw_iend = True
                pos = crc_end
                break

            pos = crc_end

        return saw_ihdr and saw_iend
    except (struct.error, ValueError, IndexError):
        return False


def _safe_rmtree(path: Path, root: Path) -> None:
    """Remove ``path`` if and only if it sits inside ``root``.

    Guards against a crafted ``name`` resolving outside the discovered
    tree (e.g. via a pre-existing symlink at the target location).
    """
    try:
        resolved = path.resolve(strict=False)
        root_resolved = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return
    if not resolved.is_relative_to(root_resolved):
        log.warning("Refusing to remove %s: escapes discovered root %s", resolved, root_resolved)
        return
    if path.is_symlink():
        path.unlink(missing_ok=True)
        return
    shutil.rmtree(path, ignore_errors=True)
