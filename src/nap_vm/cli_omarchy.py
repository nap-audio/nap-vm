# SPDX-License-Identifier: MIT
"""CLI handlers for Omarchy desktop integration.

Every handler returns a process exit code (0 on success) and reports failures
on stderr so shell callers (the Omarchy menu, the applet) can react.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

_USAGE = (
    "Usage: nap-vm {state|menu|apps|applet} ...\n"
    "  state [--json]\n"
    "  menu sync | menu placement get | menu placement set <apps|windows-apps|both|none>\n"
    "  apps visibility --all | --none | --show SLUG... | --hide SLUG...\n"
    "  applet install | applet status"
)


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _print_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        _err(f"warning: {warning}")


def handle_omarchy(args: argparse.Namespace) -> int:
    """Route Omarchy integration subcommands and return an exit code."""
    command = getattr(args, "omarchy_command", None)
    try:
        if command == "setup":
            return _cmd_setup(args)
        if command == "state":
            return _cmd_state(
                bool(getattr(args, "json", False)), quick=bool(getattr(args, "quick", False))
            )
        if command == "menu":
            return _cmd_menu(args)
        if command == "apps":
            return _cmd_apps(args)
        if command == "plugin":
            return _cmd_plugin(args)
    except ValueError as exc:
        _err(f"error: {exc}")
        return 2
    print(_USAGE)
    return 0 if command is None else 2


def _cmd_setup(args: argparse.Namespace) -> int:
    from nap_vm.config import Config
    from nap_vm.omarchy.setup import install_daemon, run_setup

    cfg = Config.load()
    print(install_daemon(cfg))
    result = run_setup(
        cfg=cfg,
        timeout=getattr(args, "timeout", 300),
        install_applet=not getattr(args, "no_applet", False),
    )
    steps = result.get("steps", [])
    total = len(steps)
    for index, step in enumerate(steps, 1):
        detail = step.get("detail", "")
        suffix = f" — {detail}" if detail else ""
        print(f"[{index}/{total}] {step['name']}: {step['status']}{suffix}")
    _print_warnings(result.get("warnings", []))

    if result.get("ok"):
        print(f"nap-vm setup complete ({result.get('apps', 0)} app(s) discovered).")
        print(
            "Windows programs (.exe, .msi) open via Open With > "
            "'Open with Windows (nap-vm)'; make it the default: nap-vm open --set-default"
        )
        return 0
    error = result.get("error")
    if error:
        _err(f"error: {error}")
    return 1


def _cmd_state(as_json: bool, *, quick: bool = False) -> int:
    from nap_vm.omarchy.status import collect_state

    state = collect_state(live=not quick)
    if as_json:
        print(json.dumps(state, ensure_ascii=False))
        return 0
    print(f"Menu placement:  {state['menu_placement']}")
    vm = state["vm"]
    print(f"VM:              {'running' if vm['running'] else 'stopped'}")
    agent = state["agent"]
    version = f" v{agent['version']}" if agent["version"] else ""
    print(f"Guest agent:     {'ok' if agent['ok'] else 'unavailable'}{version}")
    print(f"Windows:         {state['session']['presenters']} window(s)")
    daemon = state.get("daemon")
    print(f"Daemon:          {'running, link ' + str(daemon.get('link')) if daemon else 'stopped'}")
    apps = state["apps"]
    presented = sum(1 for app in apps if app["presented"])
    hidden = sum(1 for app in apps if app["hidden"])
    print(f"Apps:            {len(apps)} known, {hidden} hidden, {presented} presented")
    res = state["resources"]

    def gb(mb: int) -> str:
        return f"{mb / 1024:.1f} GB"

    if res["ram_gets_mb"] is not None:
        uses = f", uses {gb(res['ram_uses_mb'])}" if res["ram_uses_mb"] is not None else ""
        print(
            f"Windows RAM:     gets {gb(res['ram_gets_mb'])} of {gb(res['ram_max_mb'])} "
            f"(balloon holds {gb(res['balloon_mb'])}){uses}"
        )
    if res["cpu_pct"] is not None:
        print(f"Windows CPU:     {res['cpu_pct']}% of {res['vcpus']} vCPUs")
    if res["qemu_rss_mb"] is not None:
        print(
            f"QEMU (host):     {res['qemu_cpu_pct']}% of {res['host_cores']} cores, "
            f"RSS {gb(res['qemu_rss_mb'])}"
        )
    for group in state["procs"]:
        wins = f"{group['windows']} window(s)" if group["windows"] else "no window"
        pids = ", ".join(str(p["pid"]) for p in group["processes"])
        print(
            f"  {group['name']}: {group['cpu_pct']}% of VM CPU, {group['ram_mb']} MB, "
            f"{len(group['processes'])} process(es) [{pids}], {wins}"
        )
    for error in state["errors"]:
        print(f"  ! {error}")
    return 0


def _run_sync() -> int:
    from nap_vm.desktop.icons import install_nap_vm_icon

    install_nap_vm_icon()
    from nap_vm.omarchy.menu import sync_menu
    from nap_vm.omarchy.state import get_menu_placement

    count = sync_menu()
    noun = "application" if count == 1 else "applications"
    print(
        f"Synchronized {count} Windows {noun} with the Omarchy menu "
        f"(placement: {get_menu_placement()})."
    )
    return 0


def _cmd_menu(args: argparse.Namespace) -> int:
    sub = getattr(args, "menu_command", None)
    if sub == "sync":
        return _run_sync()
    if sub == "placement":
        from nap_vm.omarchy.state import (
            PLACEMENTS,
            get_menu_placement,
            set_menu_placement,
        )

        action = getattr(args, "placement_command", None)
        if action == "get":
            print(get_menu_placement())
            return 0
        if action == "set":
            placement = args.placement
            if placement not in PLACEMENTS:
                _err(
                    f"error: unknown placement {placement!r}; "
                    f"expected one of {', '.join(PLACEMENTS)}"
                )
                return 2
            set_menu_placement(placement)
            return _run_sync()
        _err(
            "Usage: nap-vm menu sync | menu placement get | "
            "menu placement set <apps|windows-apps|both|none>"
        )
    return 2


def _cmd_apps(args: argparse.Namespace) -> int:
    sub = getattr(args, "apps_command", None)
    if sub != "visibility":
        _err("Usage: nap-vm apps visibility --all | --none | --show SLUG... | --hide SLUG...")
        return 2
    from nap_vm.apps import _SAFE_NAME_RE, list_available_apps, set_app_hidden

    show_all = bool(getattr(args, "all", False))
    hide_all = bool(getattr(args, "none", False))
    show: list[str] = list(getattr(args, "show", None) or [])
    hide: list[str] = list(getattr(args, "hide", None) or [])
    if (show_all or hide_all) and (show or hide):
        _err("error: --all/--none cannot be combined with --show/--hide")
        return 2
    if not (show_all or hide_all or show or hide):
        _err("error: choose --all, --none, --show SLUG... or --hide SLUG...")
        return 2
    overlap = sorted(set(show) & set(hide))
    if overlap:
        _err(f"error: cannot both show and hide: {', '.join(overlap)}")
        return 2

    changes: list[tuple[str, bool]] = []
    if show_all or hide_all:
        changes = [(app.name, hide_all) for app in list_available_apps()]
    else:
        changes = [(slug, False) for slug in show] + [(slug, True) for slug in hide]

    failed = 0
    for slug, hidden in changes:
        if not _SAFE_NAME_RE.match(slug or ""):
            _err(f"error: invalid app name {slug!r}")
            failed += 1
            continue
        if set_app_hidden(slug, hidden, refresh_cache=False) is None:
            _err(f"error: app '{slug}' not found")
            failed += 1
    if len(changes) > failed:
        from nap_vm.desktop.icons import refresh_icon_cache

        refresh_icon_cache()  # once for the batch, not per app
    code = _run_sync()
    return 1 if failed else code


def _cmd_plugin(args: argparse.Namespace) -> int:
    from nap_vm.omarchy.plugin import PluginError, install_plugin, plugin_status

    sub = getattr(args, "plugin_command", None)
    if sub == "install":
        try:
            result: dict[str, Any] = install_plugin()
        except PluginError as exc:
            _err(f"error: {exc}")
            return 1
        _print_warnings(result["warnings"])
        verb = "Linked" if result["link_changed"] else "Already linked"
        print(f"{verb} {result['link']} -> {result['source']}")
        if result.get("shell_restarted"):
            print("Restarted the Omarchy shell.")
        if result["enabled"]:
            print(f"Enabled {result['id']} in the Omarchy shell.")
        else:
            print(f"Plugin linked; enable it with: omarchy-plugin-enable {result['id']}")
        return 0
    if sub == "status":
        status = plugin_status()
        _print_warnings(status["warnings"])
        print(f"Plugin:   {status['id']}")
        source_state = "present" if status["source_exists"] else "missing"
        print(f"Source:   {status['source']} ({source_state})")
        target = f" -> {status['target']}" if status["target"] else ""
        print(f"Symlink:  {status['link']}{target} ({'ok' if status['linked'] else 'missing'})")
        if status["listed"] is None:
            print("Shell:    unknown (omarchy-shell unavailable)")
        elif status["listed"]:
            print(f"Shell:    listed, {'enabled' if status['enabled'] else 'disabled'}")
        else:
            print("Shell:    not listed (run: nap-vm applet install)")
        return 0
    _err("Usage: nap-vm applet install | applet status")
    return 2
