# SPDX-License-Identifier: MIT
"""Windows application discovery, registration, and launching."""

from __future__ import annotations

import json
import logging
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from nap_vm.paths import data_dir

log = logging.getLogger(__name__)

# Only allow safe characters in app names (alphanumeric, dash, underscore)
_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


@dataclass
class AppInfo:
    name: str
    full_name: str
    executable: str
    icon_path: str = ""
    # Provenance: "discovered" (auto from guest enumerator) or "user"
    # (manually placed in ~/.local/share/nap-vm/apps).
    source: str = "user"
    # Optional extras populated by discovery; blank for user entries.
    args: str = ""
    wm_class_hint: str = ""
    launch_uri: str = ""  # UWP AUMID (shell:AppsFolder\<AUMID>)
    # One-line description from the guest's app metadata (Win32 exe
    # ProductName / .lnk Comment / UWP AppxManifest <Description>).
    # Lands in the .desktop Comment= field so the user's app menu shows
    # the actual app description instead of the generic "Windows
    # application via nap-vm" stamp.
    description: str = ""
    # Hide override; survives the next discovery sweep.
    hidden: bool = False
    # Curated essential (File Explorer, Settings); synthesized when the scan misses it.
    essential: bool = False
    # SHA256 of the guest exe; the icon refresh re-extracts only changed apps.
    exe_hash: str = ""
    # The app's Windows Start Menu subfolder ("/"-joined); "" = top-level.
    start_menu_folder: str = ""
    # Resources (see README "Resources per app"): guest RAM while a window is open (0 = [vm]
    # ram_gb), no idle pause while the process runs, vCPUs it wants (a hint; needs a VM restart).
    ram_gb: int = 0
    keep_awake: bool = False
    cores: int = 0
    # On-demand server: stop the process once no host TCP connection to 127.0.0.1:idle_port
    # has existed for idle_stop_minutes (0 = never; see `nap-vm idle-check`).
    idle_stop_minutes: int = 0
    idle_port: int = 0
    # Per-app env vars passed to launch (e.g. for QT_OPENGL=software). Supports table or json-str in toml.
    env: dict = field(default_factory=dict)


def application_id(slug: str) -> str:
    """The Wayland app id nap-vmd gives this app's windows: ``nap-vm.<slug>``.

    nap-vmd maps a window's executable/AUMID to the discovered app's slug,
    so a ``.desktop`` entry's ``StartupWMClass`` must carry the slug as is.
    """
    return f"nap-vm.{slug}"


def user_apps_dir() -> Path:
    """Path to user-installed app definitions."""
    return data_dir() / "apps"


def discovered_apps_dir() -> Path:
    """Path to auto-discovered app definitions (written by discovery)."""
    return data_dir() / "discovered"


_VALID_APP_SOURCES = frozenset({"discovered", "user"})


def _count(value: object) -> int:
    """A non-negative int from a hand-edited app.toml; anything else is 0."""
    try:
        return max(0, int(value or 0))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def load_app(app_dir: Path, default_source: str = "user") -> AppInfo | None:
    """Load an app definition from a directory containing app.toml.

    ``default_source`` is used when the TOML does not declare a
    ``source`` field; ``list_available_apps`` passes the provenance of
    the containing directory so discovered entries are flagged even if
    the author of the TOML forgot to set the field.
    """
    toml_path = app_dir / "app.toml"
    if not toml_path.exists():
        return None

    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None

    # Validate app name to prevent path traversal and command injection
    name = data.get("name", "")
    if not isinstance(name, str) or not name or len(name) > 255 or not _SAFE_NAME_RE.match(name):
        return None

    executable = data.get("executable", "")
    if not isinstance(executable, str) or not executable:
        return None

    icon = ""
    for ext in ("svg", "png"):
        candidate = app_dir / f"icon.{ext}"
        if candidate.exists():
            icon = str(candidate)
            break

    source = data.get("source", default_source)
    if source not in _VALID_APP_SOURCES:
        source = default_source

    try:
        return AppInfo(
            name=name,
            full_name=str(data.get("full_name", name)),
            executable=executable,
            icon_path=icon,
            source=source,
            args=str(data.get("args", "") or ""),
            wm_class_hint=str(data.get("wm_class_hint", "") or ""),
            launch_uri=str(data.get("launch_uri", "") or ""),
            description=str(data.get("description", "") or ""),
            hidden=bool(data.get("hidden", False)),
            essential=bool(data.get("essential", False)),
            exe_hash=str(data.get("exe_hash", "") or ""),
            start_menu_folder=str(data.get("start_menu_folder", "") or ""),
            ram_gb=_count(data.get("ram_gb")),
            keep_awake=data.get("keep_awake") is True,
            cores=_count(data.get("cores")),
            idle_stop_minutes=_count(data.get("idle_stop_minutes")),
            idle_port=_count(data.get("idle_port")),
            env=_env(data.get("env")),
        )
    except (TypeError, ValueError):
        return None


def _env(v: object) -> dict[str, str]:
    """Env vars from a TOML table or a JSON object string; anything else is no env."""
    try:
        return _env_strict(v)
    except ValueError:
        return {}


def _env_strict(v: object) -> dict[str, str]:
    """Like ``_env`` but ValueError for text that is not a flat JSON object."""
    if not v:
        return {}
    if isinstance(v, str):
        v = json.loads(v)  # JSONDecodeError is a ValueError
    if not isinstance(v, dict) or any(isinstance(x, dict | list) for x in v.values()):
        raise ValueError("env must be a flat table of strings")
    return {str(k): str(val) for k, val in v.items()}


def _overlay(base: AppInfo, app_dir: Path) -> AppInfo | None:
    try:
        data = tomllib.loads((app_dir / "app.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    if data.get("name") != base.name or "executable" in data:
        return None
    changes: dict[str, object] = {}
    if "ram_gb" in data:
        changes["ram_gb"] = _count(data["ram_gb"])
    if "cores" in data:
        changes["cores"] = _count(data["cores"])
    for key in ("idle_stop_minutes", "idle_port"):
        if key in data:
            changes[key] = _count(data[key])
    if "keep_awake" in data:
        changes["keep_awake"] = data["keep_awake"] is True
    if "env" in data:
        changes["env"] = _env(data["env"])
    if "hidden" in data:
        changes["hidden"] = bool(data["hidden"])
    return replace(base, **changes)


def _is_within(candidate: Path, root: Path) -> bool:
    """Return True if ``candidate`` resolves inside ``root`` (symlink-safe).

    Mirrors the guard in ``desktop/icons.bundled_data_path`` so that a
    user-writable apps directory (``~/.local/share/nap-vm/apps``)
    cannot smuggle a symlink like ``apps/evil -> /etc`` into our loader
    and cause ``load_app`` to read ``/etc/app.toml``.
    """
    try:
        candidate_resolved = candidate.resolve(strict=True)
        root_resolved = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return candidate_resolved.is_relative_to(root_resolved)


def list_available_apps() -> list[AppInfo]:
    """List all available app definitions (discovered + user).

    The menu is populated by `nap-vm apps refresh` and any manually-authored
    entries in ``~/.local/share/nap-vm/apps``. Entries found under the discovered
    dir are loaded with ``source="discovered"``; the user dir defaults
    to ``"user"``. If two dirs define the same ``name`` the user dir
    wins. Skips any entry that resolves outside its containing dir so a
    malicious symlink cannot cause us to load attacker-controlled TOML.
    """
    sources: list[tuple[Path, str]] = [
        (discovered_apps_dir(), "discovered"),
        (user_apps_dir(), "user"),
    ]
    by_name: dict[str, AppInfo] = {}
    order: list[str] = []
    for source_dir, provenance in sources:
        if not source_dir.exists():
            continue
        for app_dir in sorted(source_dir.iterdir()):
            if not app_dir.is_dir():
                continue
            if not _is_within(app_dir, source_dir):
                log.warning(
                    "Rejecting app entry that escapes its source dir: %s",
                    app_dir,
                )
                continue
            app = load_app(app_dir, default_source=provenance)
            prev = by_name.get(app_dir.name)
            if app is None and provenance == "user" and prev is not None:
                app = _overlay(prev, app_dir)
            if app is None:
                continue
            if provenance == "user" and not app.icon_path and prev is not None and prev.icon_path:
                # A user override only carries metadata -- the GUI editor can't
                # set an icon -- so an override created by editing name/MIME has
                # no icon file and would otherwise fall back to the generic
                # letter glyph (#530). Inherit the discovered profile's icon.
                # This also keeps it FRESH: a later discovery re-extract updates
                # discovered/<name>/icon.*, which flows through here (vs freezing
                # a copy in the override that a guest-side app update can't
                # refresh).
                app = replace(app, icon_path=prev.icon_path)
            if app.name not in by_name:
                order.append(app.name)
            by_name[app.name] = app
    return [by_name[n] for n in order]


def find_app(name: str) -> AppInfo | None:
    """Find an app by short name."""
    for app in list_available_apps():
        if app.name == name:
            return app
    return None


def _find_app_dir(name: str) -> Path | None:
    """Return the directory holding ``<name>/app.toml`` (user dir wins over
    discovered), or None. Name is validated to block path traversal."""
    if not name or len(name) > 255 or not _SAFE_NAME_RE.match(name):
        return None
    for base in (user_apps_dir(), discovered_apps_dir()):
        cand = base / name
        if _is_within(cand, base) and (cand / "app.toml").is_file():
            return cand
    return None


def set_app_hidden(name: str, hidden: bool, *, refresh_cache: bool = True) -> AppInfo | None:
    """Set an app's ``hidden`` flag in its app.toml and sync its Linux menu entry.

    Hidden apps are dropped from the app menu (``.desktop`` removed); shown apps
    get it (re)installed. The flag is persisted to app.toml so the choice
    survives the next discovery sweep (discovery honours an explicit override).
    ``refresh_cache=False``: the caller refreshes the icon cache once after a batch.
    Returns the updated :class:`AppInfo`, or ``None`` if the app isn't found.
    """
    from nap_vm.tomlio import write_atomic

    app_dir = _find_app_dir(name)
    if app_dir is None:
        return None
    toml_path = app_dir / "app.toml"
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError):
        return None
    data["hidden"] = bool(hidden)
    write_atomic(toml_path, data)

    app = find_app(name)
    if app is None:
        return None

    # Sync the Linux app-menu entry: drop it when hidden, (re)install when shown.
    try:
        from nap_vm.desktop.entries import install_desktop_entry, remove_desktop_entry
        from nap_vm.desktop.icons import refresh_icon_cache

        if hidden:
            remove_desktop_entry(name)
        else:
            install_desktop_entry(app)
        if refresh_cache:
            refresh_icon_cache()
    except Exception as e:  # noqa: BLE001 — menu sync is best-effort
        log.warning("desktop entry sync for %s failed: %s", name, e)
    return app


# `nap-vm apps set` keys and their parsers.
PROFILE_KEYS = {
    "ram_gb": lambda v: max(0, int(v)),
    "cores": lambda v: max(0, int(v)),
    "idle_stop_minutes": lambda v: max(0, int(v)),
    "idle_port": lambda v: max(0, int(v)),
    "keep_awake": lambda v: {"true": True, "false": False}[v.lower()],
    "env": _env_strict,
}


def set_app_profile(name: str, values: dict[str, str]) -> AppInfo | None:
    """Write resource keys into the app's user override (``apps/<name>/app.toml``).

    Discovery rewrites ``discovered/``, so a discovered app gets an *overlay* in the user dir:
    only the profile keys, laid over the discovered entry by ``list_available_apps`` (so later
    discovery changes still reach it, and it vanishes with the app). Raises ``ValueError`` on
    an unknown key or a bad value; returns ``None`` when the app does not exist.
    """
    from nap_vm.tomlio import write_atomic

    parsed = {}
    for key, raw in values.items():
        if key not in PROFILE_KEYS:
            raise ValueError(f"unknown key {key!r} (use {', '.join(PROFILE_KEYS)})")
        try:
            parsed[key] = PROFILE_KEYS[key](raw)
        except (KeyError, ValueError):
            raise ValueError(f"bad value for {key}: {raw!r}") from None
    app_dir = _find_app_dir(name)
    if app_dir is None:
        return None
    target = user_apps_dir() / name
    data = (
        {"name": name}
        if app_dir != target
        else tomllib.loads((app_dir / "app.toml").read_text(encoding="utf-8"))
    )
    data.update(parsed)
    target.mkdir(parents=True, exist_ok=True)
    write_atomic(target / "app.toml", data)
    return find_app(name)
