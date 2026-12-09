# SPDX-License-Identifier: MIT
"""Collect a compact, secret-free status snapshot for the Omarchy applet.

Every probe is bounded by a timeout and failure-isolated: a stopped VM, a
daemon without an agent link, or a broken app profile turns into an entry in
``errors`` rather than an exception, so the applet always gets a well-formed
document quickly.

``procs`` (guest processes of known apps, one group per app, by RAM) and ``resources`` come from one guest
``exec`` (~3 s: PowerShell's start plus the 1 s CPU sample), plus QMP and /proc;
``live=False`` skips both (the panel's fast poll). Memory, in MiB: ``ram_max_mb`` is QEMU's
``-m``, ``ram_gets_mb`` the balloon target the guest may use, ``balloon_mb`` what the
balloon holds (max - gets), ``ram_uses_mb`` the guest's in-use RAM without the balloon's
pages, ``qemu_rss_mb`` QEMU's RssAnon + RssShmem on the host. CPU: ``cpu_pct`` is the
guest's share of its ``vcpus``, ``qemu_cpu_pct`` QEMU's share of the ``host_cores``.
Each ``procs`` group carries its app's profile (``ram_gb``, 0 = base; ``keep_awake``);
``apps_known`` lists every app with a profile, so the panel can edit the ones not running.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path, PureWindowsPath
from typing import Any

from nap_vm.daemon import ps_literal
from nap_vm.omarchy.state import SCHEMA, get_menu_placement

# One sample of every process's CPU (Get-Counter waits 1 s), the guest's RAM and the
# processes named @NAMES@. The exec's own PowerShell is left out.
_PROBE_PS = r"""$ErrorActionPreference = 'SilentlyContinue'
$names = @(@NAMES@)
$n = [Environment]::ProcessorCount
$cpu = @{}; $inst = @{}
$total = 0.0
foreach ($s in (Get-Counter '\Processor(_Total)\% Processor Time', '\Process(*)\% Processor Time', '\Process(*)\ID Process' -SampleInterval 1 -MaxSamples 1).CounterSamples) {
    if ($s.Path -like '*\processor(_total)\*') { $total = $s.CookedValue }
    elseif ($s.Path -like '*\id process') { $inst[[int]$s.CookedValue] = $s.InstanceName } else { $cpu[$s.InstanceName] = $s.CookedValue }
}
$os = Get-CimInstance Win32_OperatingSystem
$procs = if ($names) { Get-Process -Name $names | Where-Object Id -ne $PID }
[ordered]@{
    vcpus = $n
    cpu_pct = [math]::Round([math]::Max(0.0, $total), 1)
    ram_used_mb = [math]::Round(($os.TotalVisibleMemorySize - $os.FreePhysicalMemory) / 1KB)
    procs = @($procs | ForEach-Object { [ordered]@{
        name = $_.ProcessName; pid = $_.Id
        cpu_pct = [math]::Round([math]::Max(0.0, $cpu["$($inst[$_.Id])"]) / $n, 1)
        ram_mb = [math]::Round($_.WorkingSet64 / 1MB) } })
} | ConvertTo-Json -Compress -Depth 3
"""


def _default_qemu_state() -> str:
    from nap_vm.vm import qemu

    return qemu.state()


def _default_vm_memory() -> tuple[int, int]:
    from nap_vm.vm import qemu

    return qemu.memory_mb()


def _default_apps() -> list[Any]:
    from nap_vm.apps import list_available_apps

    return list_available_apps()


def _default_daemon_state() -> dict[str, Any] | None:
    from nap_vm.daemon import state as daemon_state

    try:
        return daemon_state()
    except Exception:  # noqa: BLE001 - status must never raise
        return None


def _default_guest_probe(names: list[str]) -> dict[str, Any]:
    """Run :data:`_PROBE_PS` for ``names`` in the guest."""
    from nap_vm import daemon

    quoted = ", ".join(ps_literal(n) for n in names)
    result = daemon.exec(_PROBE_PS.replace("@NAMES@", quoted), timeout_s=20)
    if not result.ok:
        raise RuntimeError(result.stderr.strip() or f"exit {result.rc}")
    return json.loads(result.stdout)


def _default_qemu_pid() -> int | None:
    from nap_vm.vm import qemu

    return qemu.main_pid()


def _proc_ticks(pid: int) -> int:
    """utime + stime of a host process, in clock ticks."""
    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    return int(fields[11]) + int(fields[12])


def _rss_mb(pid: int) -> int:
    """Anonymous + shared-memory RSS (the guest RAM is a memfd), without mapped files."""
    kb = 0
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("RssAnon", "RssShmem"):
            kb += int(value.split()[0])
    return kb // 1024


def proc_names(apps: Iterable[Any]) -> dict[str, Any]:
    """Guest process name (exe stem, casefolded) -> app. Packaged apps have no exe name to
    match; explorer is the Windows shell (always running, never to be stopped)."""
    names: dict[str, Any] = {}
    for app in apps:
        stem = "" if app.launch_uri else PureWindowsPath(app.executable).stem.casefold()
        if stem and stem != "explorer":
            names.setdefault(stem, app)
    return names


# ponytail: a profile name longer than this is the exe's FileDescription (discovery's fallback,
# "Example Vendor Hardware and Application Manager"); the process name reads better ("Vendor Connect").
_LABEL_MAX = 28


def _label(app: Any, fallback: str) -> str:
    full = app.full_name if app else ""
    return full if full and len(full) <= _LABEL_MAX else fallback


def _profile(app: Any) -> dict[str, Any]:
    """An app's resources as the panel edits them (``nap-vm apps set``); 0 = the VM's base RAM."""
    return {"ram_gb": app.ram_gb if app else 0, "keep_awake": bool(app and app.keep_awake)}


def match_procs(
    guest: Iterable[dict[str, Any]], names: dict[str, Any], windows: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Guest processes grouped per app (slug, else process name), largest working set first:
    summed CPU, RAM and nap-vm windows (0 = windowless), the per-pid entries in ``processes``."""
    per_pid = Counter(w.get("pid") for w in windows)
    groups: dict[str, dict[str, Any]] = {}
    for proc in guest:
        name = str(proc.get("name", ""))
        app = names.get(name.casefold())
        group = groups.setdefault(app.name if app else name.casefold(), {
            "slug": app.name if app else "",
            "name": _label(app, name),
            **_profile(app),
            "processes": [],
        })  # fmt: skip
        pid = int(proc["pid"])
        group["processes"].append({
            "name": name,
            "pid": pid,
            "cpu_pct": float(proc.get("cpu_pct") or 0),
            "ram_mb": int(proc.get("ram_mb") or 0),
            "windows": per_pid[pid],
        })  # fmt: skip
    for group in groups.values():
        procs = sorted(group["processes"], key=lambda p: (-p["ram_mb"], p["pid"]))
        group["processes"] = procs
        group["cpu_pct"] = round(sum(p["cpu_pct"] for p in procs), 1)
        group["ram_mb"] = sum(p["ram_mb"] for p in procs)
        group["windows"] = sum(p["windows"] for p in procs)
    return sorted(groups.values(), key=lambda g: (-g["ram_mb"], g["name"].casefold()))


def _daemon_toplevels(daemon: dict[str, Any] | None) -> list[dict[str, Any]]:
    windows = (daemon or {}).get("windows", [])
    return [
        w
        for w in windows
        if isinstance(w, dict) and str(w.get("kind", "")).casefold() == "toplevel"
    ]


def _daemon_slugs(windows: Iterable[dict[str, Any]], apps: list[Any]) -> set[str]:
    """Apps with a window in nap-vmd: match the launch target it reports, else the title."""
    from nap_vm.daemon import run_target

    slugs: set[str] = set()
    for window in windows:
        launched = str(window.get("app") or "").casefold()
        title = str(window.get("title") or "").casefold()
        for app in apps:
            if launched:
                hit = launched == run_target(app).casefold()
            else:
                hit = bool(title) and (app.full_name or app.name).casefold() in title
            if hit:
                slugs.add(app.name)
    return slugs


def collect_state(
    *,
    apps: list[Any] | None = None,
    daemon_state: Callable[[], dict[str, Any] | None] = _default_daemon_state,
    vm_state: Callable[[], str] = _default_qemu_state,
    vm_memory: Callable[[], tuple[int, int]] = _default_vm_memory,
    live: bool = True,
    guest_probe: Callable[[list[str]], dict[str, Any]] = _default_guest_probe,
    qemu_pid: Callable[[], int | None] = _default_qemu_pid,
) -> dict[str, Any]:
    """Return the applet status document (see module docstring)."""
    errors: list[str] = []
    resources: dict[str, Any] = dict.fromkeys((
        "cpu_pct", "vcpus", "ram_max_mb", "ram_gets_mb", "ram_uses_mb", "balloon_mb",
        "qemu_cpu_pct", "qemu_rss_mb",
    ))  # fmt: skip
    resources["host_cores"] = os.cpu_count() or 1
    state: dict[str, Any] = {
        "schema": SCHEMA,
        "menu_placement": get_menu_placement(),
        "vm": {"running": False},
        "agent": {"ok": False, "version": None},
        "session": {"presenters": 0},
        "apps": [],
        "procs": [],
        "apps_known": [],  # apps with a profile (ram_gb or keep_awake), running or not
        "resources": resources,
        "errors": errors,
    }

    vm_status = "off"
    try:
        vm_status = vm_state()
        state["vm"]["running"] = vm_status != "off"
        state["vm"]["paused"] = vm_status == "paused"
    except Exception as exc:  # noqa: BLE001
        errors.append(f"VM state probe failed: {exc}")

    if apps is None:
        try:
            apps = _default_apps()
        except Exception as exc:  # noqa: BLE001
            apps = []
            errors.append(f"app catalog unavailable: {exc}")

    try:
        daemon = daemon_state()
    except Exception as exc:  # noqa: BLE001
        daemon = None
        errors.append(f"daemon state unavailable: {exc}")
    state["daemon"] = daemon
    if daemon is None:
        errors.append("nap-vmd is not running")
    else:
        state["agent"]["ok"] = daemon.get("link") == "up"
        version = daemon.get("agent_version") if state["agent"]["ok"] else None
        state["agent"]["version"] = str(version) if version else None
        if link_error := daemon.get("link_error"):
            state["agent"]["link_error"] = str(link_error)
            errors.append(f"agent link refused: {link_error}")
    windows = _daemon_toplevels(daemon)
    state["session"]["presenters"] = len(windows)

    presented_slugs = _daemon_slugs(windows, apps)
    apps = sorted(apps, key=lambda a: ((a.full_name or a.name).casefold(), a.name))
    state["apps"] = [
        {
            "slug": app.name,
            "name": app.full_name or app.name,
            "hidden": bool(getattr(app, "hidden", False)),
            "icon": str(getattr(app, "icon_path", "") or ""),
            "presented": app.name in presented_slugs,
        }
        for app in apps
    ]
    state["apps_known"] = [
        {"slug": app.name, "name": _label(app, PureWindowsPath(app.executable).stem or app.name),
         **_profile(app)}
        for app in apps if app.ram_gb or app.keep_awake
    ]  # fmt: skip

    if not live or vm_status == "off":
        return state
    try:
        resources["ram_max_mb"], resources["ram_gets_mb"] = vm_memory()
        resources["balloon_mb"] = resources["ram_max_mb"] - resources["ram_gets_mb"]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"VM memory probe failed: {exc}")
    # QEMU's CPU is sampled across the guest probe (at least 0.25 s).
    before = None
    try:
        pid = qemu_pid()
        before = (time.monotonic(), _proc_ticks(pid)) if pid else None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        errors.append(f"QEMU process probe failed: {exc}")
    # An idle-paused VM stays paused: an exec would resume it.
    if state["agent"]["ok"] and vm_status == "running":
        names = proc_names(apps)
        try:
            guest = guest_probe(sorted(names))
            resources["cpu_pct"], resources["vcpus"] = guest.get("cpu_pct"), guest.get("vcpus")
            # Windows counts the balloon's pages as in use.
            used, held = guest.get("ram_used_mb"), resources["balloon_mb"]
            if used is not None and held is not None:
                resources["ram_uses_mb"] = max(0, int(used) - held)
            found = guest.get("procs") or []
            state["procs"] = match_procs(
                found if isinstance(found, list) else [found], names, windows
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"guest process probe failed: {exc}")
    if before is not None:
        try:
            time.sleep(max(0.0, before[0] + 0.25 - time.monotonic()))
            busy_s = (_proc_ticks(pid) - before[1]) / os.sysconf("SC_CLK_TCK")
            share = busy_s / (time.monotonic() - before[0]) / resources["host_cores"]
            resources["qemu_cpu_pct"] = round(100 * share, 1)
            resources["qemu_rss_mb"] = _rss_mb(pid)
        except (OSError, ValueError) as exc:
            errors.append(f"QEMU process probe failed: {exc}")
    return state
