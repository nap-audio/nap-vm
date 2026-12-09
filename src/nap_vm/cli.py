# SPDX-License-Identifier: MIT
"""The ``nap-vm`` command line.

Main path: ``install --iso`` -> ``setup`` -> use (``open``, ``send --run``,
the Omarchy menu and bar applet) -> ``uninstall``. Every command that changes
something takes ``--dry-run`` (before or after the command name) and then only
prints what it would do.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from nap_vm import __version__, fx

RUN_START_TIMEOUT_S = 90  # cold boot to agent link
OFF_REFUSED = 3  # `off` found windows that stayed open: the VM keeps running
READ_ONLY = ("doctor", "state")


def _dry(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("--dry-run", action="store_true", help="print what would change, change nothing")
    return p


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nap-vm",
        description="A Windows VM for audio plugins that looks and feels like Omarchy.",
    )
    parser.add_argument("--version", action="version", version=f"nap-vm {__version__}")
    parser.add_argument("--dry-run", dest="dry_run_top", action="store_true",
                        help="print what would change, change nothing")  # fmt: skip
    sub = parser.add_subparsers(dest="command")

    inst = _dry(sub.add_parser("install", help="install Windows from your ISO into a new VM"))
    inst.add_argument("--iso", required=True, metavar="PATH", help="your Windows installation ISO")
    inst.add_argument("--dir", default=None, metavar="DIR", help="VM directory (default: [vm] dir)")
    inst.add_argument("--yes", action="store_true", help="take the defaults, ask nothing")
    inst.add_argument("--wait", action="store_true", help="block until the installer VM exits")
    inst.add_argument(
        "--retry",
        action="store_true",
        help="redo an install that was interrupted (deletes only the files it had recorded)",
    )

    setup = _dry(sub.add_parser("setup", help="after install: integrate Windows into Omarchy"))
    setup.add_argument(
        "--timeout", type=int, default=300, help="seconds to wait for the guest agent"
    )
    setup.add_argument("--no-applet", action="store_true", help="skip the bar applet")

    menu = sub.add_parser("menu", help="Windows apps in the Omarchy menu")
    menu_sub = menu.add_subparsers(dest="menu_command")
    _dry(menu_sub.add_parser("sync", help="write the launcher entries and the menu block"))
    placement = menu_sub.add_parser("placement", help="where Windows apps appear in the menu")
    placement_sub = placement.add_subparsers(dest="placement_command")
    placement_sub.add_parser("get", help="print the menu placement")
    placement_set = placement_sub.add_parser("set", help="set the menu placement")
    placement_set.add_argument("placement", choices=["apps", "windows-apps", "both", "none"])

    applet = sub.add_parser("applet", help="the Windows applet in the Omarchy bar")
    applet_sub = applet.add_subparsers(dest="applet_command")
    _dry(applet_sub.add_parser("install", help="link the applet into ~/.config/omarchy/plugins"))
    applet_sub.add_parser("status", help="show whether the applet is linked and listed")

    open_ = _dry(
        sub.add_parser("open", help="open a Windows app as a window, or run a Windows file")
    )
    open_.add_argument("target", nargs="?", help="app name (see `nap-vm apps list`) or a file")
    open_.add_argument(
        "--set-default", action="store_true", help="open .exe/.msi files with nap-vm"
    )

    send = _dry(sub.add_parser("send", help=r"copy files to Windows (L:\nap-vm-inbox)"))
    send.add_argument("paths", nargs="+", type=Path, help="files or folders in the shared folder")
    send.add_argument("--run", action="store_true", help="then run the installer inside the VM")

    apps = sub.add_parser("apps", help="list and manage Windows apps")
    apps_sub = apps.add_subparsers(dest="apps_command")
    apps_sub.add_parser("list", help="list discovered apps")
    apps_sub.add_parser("refresh", help="re-run guest app discovery and sync the menu")
    apps_sub.add_parser("show", help="open the window of a running tray app").add_argument("app")
    apps_set = apps_sub.add_parser("set", help="set an app's profile (ram_gb, keep_awake, cores)")
    apps_set.add_argument("app")
    apps_set.add_argument("values", nargs="+", metavar="KEY=VALUE")
    visibility = apps_sub.add_parser("visibility", help="choose which apps the menu shows")
    visibility.add_argument("--all", action="store_true")
    visibility.add_argument("--none", action="store_true")
    visibility.add_argument("--show", nargs="+", metavar="SLUG")
    visibility.add_argument("--hide", nargs="+", metavar="SLUG")

    vm = sub.add_parser("vm", help="the Windows VM itself")
    vm_sub = vm.add_subparsers(dest="vm_command", required=True)
    vm_sub.add_parser("start", help="start (or resume) the VM").add_argument(
        "--no-wait", action="store_true"
    )
    vm_stop = vm_sub.add_parser("stop", help="shut Windows down (asks open apps first)")
    vm_stop.add_argument("--from-unit", action="store_true", help=argparse.SUPPRESS)
    vm_stop.add_argument("--force", action="store_true")
    vm_restart = vm_sub.add_parser("restart", help="stop and start the VM")
    vm_restart.add_argument("--no-wait", action="store_true")
    vm_restart.add_argument("--force", action="store_true")
    vm_sub.add_parser("status", help="off, running or paused")
    vm_sub.add_parser("pause", help="freeze the guest")
    vm_sub.add_parser("resume", help="unfreeze the guest")
    vm_sub.add_parser("console", help="how to see the VM's screen (VNC), e.g. during install")
    vm_sub.add_parser("exec-qemu", help=argparse.SUPPRESS)

    off = sub.add_parser("off", help="stop Windows; refuses while apps hold unsaved work")
    off.add_argument("--force", action="store_true")

    state = sub.add_parser("state", help="VM, agent, windows and apps (the applet reads this)")
    state.add_argument("--json", action="store_true")
    state.add_argument("--quick", action="store_true", help="skip the guest probe")

    agent = sub.add_parser("agent", help="the guest agent inside Windows")
    agent_sub = agent.add_subparsers(dest="agent_command")
    agent_sub.add_parser("status", help="agent health and version")
    agent_sub.add_parser("deploy", help="rebuild and push the agent into the running guest")
    agent_sub.add_parser("stop", help="stop guest processes by PID").add_argument(
        "pids", type=int, nargs="+"
    )
    agent_sub.add_parser("display", help="apply the [display] settings to the guest")

    watch = _dry(sub.add_parser("watch", help="offer new downloads for install in the VM (opt-in)"))
    watch.add_argument("--once", action="store_true", help="one scan (what the path unit runs)")

    ag = sub.add_parser("audiogridder", help="AudioGridder server in the VM, plugin on Linux")
    _dry(
        ag.add_subparsers(dest="ag_command").add_parser("install", help="download, verify, install")
    )
    rack = sub.add_parser("rack", help="optional CLAP rack for Bitwig")
    _dry(
        rack.add_subparsers(dest="rack_command").add_parser("install", help="fetch, build, install")
    )

    doctor = sub.add_parser("doctor", help="check what nap-vm needs on this computer")
    doctor.add_argument("--install-missing", action="store_true",
                        help="install missing distro packages (sudo, says why first)")  # fmt: skip

    un = _dry(sub.add_parser("uninstall", help="remove nap-vm (keeps the Windows VM)"))
    un.add_argument(
        "--purge", action="store_true", help="also delete the VM (asks you to type a word)"
    )
    un.add_argument(
        "--keep-config", action="store_true", help="keep ~/.config/nap-vm without asking"
    )
    un.add_argument(
        "--remove-config", action="store_true", help="delete ~/.config/nap-vm without asking"
    )
    un.add_argument("--keep-command", action="store_true", help=argparse.SUPPRESS)
    return parser


def _yes_no(question: str, default: bool) -> bool:
    if not sys.stdin.isatty():
        return default
    answer = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not answer else answer in ("y", "yes")


# --- install ------------------------------------------------------------------


def _check_deps(stages: tuple[str, ...]) -> bool:
    from nap_vm import deps

    missing = deps.missing_required(stages)
    if not missing:
        return True
    fam = deps.family()
    print("nap-vm needs these first:", file=sys.stderr)
    for check in missing:
        print(f"  - {check.name}: {check.why} -> {deps.hint(check, fam)}", file=sys.stderr)
    if cmd := deps.install_command(missing, fam):
        print(f"  all packages at once: sudo {fx.quote(cmd)}", file=sys.stderr)
        print("  or: nap-vm doctor --install-missing", file=sys.stderr)
    return False


def _cmd_install(args: argparse.Namespace) -> int:
    from nap_vm.config import Config
    from nap_vm.vm import install as vm_install

    if not _check_deps(("install",)):
        if not fx.DRY_RUN:
            return 1
        fx.say("(dry-run continues to show the plan)")
    cfg = Config.load()
    answers: dict[tuple[str, str], object] = {}
    if not Config.path().exists():
        auto = False if args.yes else _yes_no(
            "Offer to install .exe/.msi files you download, inside the Windows VM "
            "(asks each time, never runs anything on Linux)?", False)  # fmt: skip
        answers[("auto_install", "enabled")] = auto
        from nap_vm import rack

        if rack.available() is None:
            answers[("clap_rack", "enabled")] = False if args.yes else _yes_no(
                "Also install the CLAP rack for Bitwig (talks to the AudioGridder server)?", False)  # fmt: skip
        else:
            print(f"Optional CLAP rack for Bitwig: {rack.available()}.")
    if args.dir:
        answers[("vm", "dir")] = str(Path(args.dir).expanduser().absolute())
    if answers:
        cfg = Config.update(answers)
    ask = input if sys.stdin.isatty() and not args.yes else None
    try:
        proc = vm_install.install(cfg, Path(args.iso), cfg.vm.vm_dir(), ask=ask, retry=args.retry)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"install: {exc}", file=sys.stderr)
        return 1
    if proc is None:
        fx.say("Then, once Windows has finished installing: nap-vm setup")
        return 0
    fx.say("Windows is installing inside the VM (unattended; it restarts a few times).")
    fx.say(
        "Watch it (optional): nap-vm vm console.  When the VM has switched itself off, run: nap-vm setup"
    )
    if args.wait:
        rc = proc.wait()
        fx.say(f"installer VM exited ({rc}); next: nap-vm setup")
        return rc
    return 0


# --- setup --------------------------------------------------------------------


def _cmd_setup(args: argparse.Namespace) -> int:
    from nap_vm import audiogridder, rack, watch
    from nap_vm.config import Config
    from nap_vm.omarchy.setup import install_daemon, run_setup

    if not _check_deps(("setup",)) and not fx.DRY_RUN:
        return 1
    cfg = Config.load()
    fx.say(install_daemon(cfg))
    if fx.DRY_RUN:
        from nap_vm.vm import launcher

        launcher.install_unit(cfg)
        fx.say("would start the VM, wait for the guest agent, discover the Windows apps")
        if cfg.integration.launcher:
            _menu_sync()
        if cfg.integration.applet and not args.no_applet:
            _applet_install()
        if cfg.audiogridder.enabled:
            audiogridder.install(cfg)
        if cfg.auto_install.enabled:
            watch.install_units(cfg)
        rack.install(cfg)
        return 0

    from nap_vm import deps

    launcher_on, applet_on = cfg.integration.launcher, cfg.integration.applet and not args.no_applet
    if missing := deps.presentation_missing():
        fx.say(
            f"{' and '.join(missing)} not found (no Hyprland/Omarchy session): the launcher entries "
            "and the bar applet are skipped. `nap-vm open` and `nap-vm send` work from a terminal."
        )
        launcher_on = applet_on = False
    sync = None if launcher_on else (lambda: 0)
    result = run_setup(cfg=cfg, timeout=args.timeout, install_applet=applet_on, sync=sync)
    steps = result.get("steps", [])
    for index, step in enumerate(steps, 1):
        detail = f" - {step['detail']}" if step.get("detail") else ""
        print(f"[{index}/{len(steps)}] {step['name']}: {step['status']}{detail}")
    for warning in result.get("warnings", []):
        print(f"warning: {warning}", file=sys.stderr)
    if not result.get("ok"):
        print(f"error: {result.get('error')}", file=sys.stderr)
        return 1
    rc = 0
    if cfg.audiogridder.enabled:
        try:
            for line in audiogridder.install(cfg):
                print(line)
        except (RuntimeError, OSError) as exc:
            print(f"AudioGridder: {exc}", file=sys.stderr)
            rc = 1
    if cfg.auto_install.enabled:
        for line in watch.install_units(cfg):
            print(line)
    try:
        for line in rack.install(cfg):
            print(line)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"CLAP rack: {exc}", file=sys.stderr)
        rc = 1
    print("nap-vm setup done. Windows apps are in the Omarchy menu; `nap-vm open <app>` opens one.")
    if cfg.audiogridder.enabled:
        print("When the AudioGridder server install has finished in Windows: nap-vm apps refresh")
    return rc


def _menu_sync() -> int:
    from nap_vm.desktop.icons import install_nap_vm_icon
    from nap_vm.omarchy.menu import sync_menu
    from nap_vm.omarchy.state import get_menu_placement

    install_nap_vm_icon()
    count = sync_menu()
    fx.say(f"{'Would synchronize' if fx.DRY_RUN else 'Synchronized'} {count} Windows app(s) "
           f"with the Omarchy menu (placement: {get_menu_placement()}).")  # fmt: skip
    return 0


def _applet_install() -> int:
    from nap_vm.omarchy.plugin import PluginError, install_plugin

    try:
        result = install_plugin()
    except PluginError as exc:
        print(f"applet: {exc}", file=sys.stderr)
        return 1
    for warning in result["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    if not fx.DRY_RUN:
        state = (
            "enabled"
            if result["enabled"]
            else f"linked; enable it: omarchy-plugin-enable {result['id']}"
        )
        print(f"Applet {result['link']}: {state}")
    return 0


# --- open / send / apps -------------------------------------------------------


def _is_file_target(target: str) -> bool:
    from nap_vm.desktop.open import EXTENSIONS

    return "/" in target or Path(target).suffix.lower() in EXTENSIONS or Path(target).exists()


def _cmd_open(args: argparse.Namespace) -> int:
    from nap_vm.desktop import open as win_open

    if args.set_default:
        win_open.set_default()
    if not args.target:
        if not args.set_default:
            print("usage: nap-vm open APP | FILE | --set-default", file=sys.stderr)
            return 2
        return 0
    if _is_file_target(args.target):
        try:
            print(win_open.open_file(Path(args.target), dry_run=fx.DRY_RUN))
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            print(f"open: {exc}", file=sys.stderr)
            return 1
        return 0
    return _run_app(args.target)


def _run_app(slug: str) -> int:
    from nap_vm import daemon
    from nap_vm.apps import find_app
    from nap_vm.config import Config
    from nap_vm.desktop.notify import notify_error, send_notification
    from nap_vm.vm import launcher, qemu

    app = find_app(slug)
    if not app:
        print(f"Unknown app: {slug}. `nap-vm apps list` shows the names.", file=sys.stderr)
        return 1
    if fx.DRY_RUN:
        fx.say(f"would start the VM if needed and open {app.full_name} as a window")
        return 0
    cfg = Config.load()
    nid = 0
    try:
        if qemu.state() == "off":
            if sys.stdout.isatty():
                print("Starting Windows…")
            else:
                nid = send_notification("Starting Windows…", app.full_name)
        launcher.start(cfg, timeout=RUN_START_TIMEOUT_S)
        if daemon.already_running(app):
            print(f"{app.full_name} is already running.")
            return 0
        daemon.run(app)
        if nid:
            send_notification(f"Opening {app.full_name}", "", replace_id=nid)
        print(f"Opening {app.full_name}…")
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        notify_error(str(exc), replace_id=nid)
        print(f"open failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_send(args: argparse.Namespace) -> int:
    from nap_vm.desktop import send

    try:
        for line in send.send(args.paths, run=args.run, dry_run=fx.DRY_RUN):
            print(line)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"send failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_apps(args: argparse.Namespace) -> int:
    cmd = args.apps_command
    if cmd == "list":
        from nap_vm.apps import list_available_apps

        for app in list_available_apps():
            flag = " (hidden)" if getattr(app, "hidden", False) else ""
            print(f"{app.name:<24} {app.full_name}{flag}")
        return 0
    if cmd == "refresh":
        from nap_vm.config import Config
        from nap_vm.guest.discovery import (
            DiscoveryError,
            discover_apps,
            persist_discovered,
        )

        try:
            apps, _schemes = discover_apps(Config.load())
        except DiscoveryError as exc:
            print(exc, file=sys.stderr)
            return 1
        written = persist_discovered(apps)
        print(f"Discovered {len(apps)} apps; wrote {len(written)} entries.")
        cfg = Config.load()
        if cfg.audiogridder.enabled:
            from nap_vm import audiogridder

            print(audiogridder.keep_awake())
        return _menu_sync() if cfg.integration.launcher else 0
    if cmd == "set":
        from nap_vm.apps import set_app_profile

        try:
            app = set_app_profile(args.app, dict(v.partition("=")[::2] for v in args.values))
        except ValueError as exc:
            print(f"apps set: {exc}", file=sys.stderr)
            return 2
        if app is None:
            print(f"apps set: unknown app {args.app!r}", file=sys.stderr)
            return 1
        print(
            f"{app.name}: ram_gb={app.ram_gb} keep_awake={str(app.keep_awake).lower()} cores={app.cores}"
        )
        return 0
    if cmd == "show":
        from nap_vm import daemon

        try:
            print(daemon.show(args.app))
        except daemon.DaemonError as exc:
            print(f"apps show: {exc}", file=sys.stderr)
            return 1
        return 0
    from nap_vm.cli_omarchy import handle_omarchy

    args.omarchy_command = "apps"
    return handle_omarchy(args)


# --- vm / off / agent ---------------------------------------------------------


def unsaved_message(windows: list[dict]) -> str:
    """What `off` says when windows survive the close request (one name per guest process)."""
    apps = {w["pid"]: w.get("app") or w["title"][:40] or w["class"] for w in windows}
    return f"Windows has unsaved work in {', '.join(dict.fromkeys(apps.values()))}; answer the dialogs or use nap-vm off --force"


def _ask_windows(force: bool) -> int | None:
    """None = go ahead with the shutdown, else the refusal's exit code."""
    from nap_vm import daemon
    from nap_vm.vm import qemu

    if force or qemu.state() != "running":
        return None
    try:
        left = daemon.close_all_windows()
    except daemon.DaemonError as exc:
        message = f"could not ask Windows about unsaved work ({exc}); use nap-vm off --force to shut down anyway"
    else:
        if not left:
            return None
        message = unsaved_message(left)
    print(f"off: {message}", file=sys.stderr)
    if not sys.stderr.isatty():
        from nap_vm.desktop.notify import send_notification

        send_notification("Windows is still open", message)
    return OFF_REFUSED


def _retire_presentation() -> None:
    """Pause nap-vmd (its windows close) before the VM goes away."""
    from nap_vm import daemon

    daemon.pause()


def _resume_daemon() -> None:
    from nap_vm import daemon

    daemon.resume()


def _stop_vm() -> None:
    """Pause nap-vmd, then ACPI powerdown; the daemon is resumed when that fails."""
    from nap_vm.vm import qemu

    _retire_presentation()
    try:
        qemu.stop(wait_unit=True)
    except BaseException:
        _resume_daemon()
        raise


def _cmd_off(force: bool) -> int:
    if (rc := _ask_windows(force)) is not None:
        return rc
    try:
        _stop_vm()
    except Exception as exc:  # noqa: BLE001
        print(f"off: {exc}", file=sys.stderr)
        return 1
    print("Windows is off.")
    return 0


def _cmd_vm(args: argparse.Namespace) -> int:
    from nap_vm.config import Config
    from nap_vm.vm import launcher, qemu

    cfg = Config.load()
    cmd = args.vm_command
    try:
        if cmd == "exec-qemu":
            qemu.exec_qemu(cfg)
        elif cmd in ("start", "restart"):
            if cmd == "restart":
                if (rc := _ask_windows(args.force)) is not None:
                    return rc
                _stop_vm()
            launcher.start(cfg, wait=not args.no_wait)
            _resume_daemon()
            if not args.no_wait:
                for out in (launcher.ensure_library_disk(cfg), launcher.ensure_shares(cfg)):
                    if out:
                        print(out)
        elif cmd == "stop":
            if args.from_unit:
                qemu.stop(wait_unit=False)
            else:
                if (rc := _ask_windows(args.force)) is not None:
                    return rc
                _stop_vm()
        elif cmd == "pause":
            qemu.pause()
        elif cmd == "resume":
            launcher.resume()
        elif cmd == "console":
            print(launcher.console_hint(cfg))
        else:
            print(f"State:    {qemu.state()}")
    except (launcher.VmError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"vm {cmd}: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_agent(args: argparse.Namespace) -> int:
    from nap_vm import daemon
    from nap_vm.config import Config

    if args.agent_command == "deploy":
        from nap_vm.guest.deploy import deploy_agent

        return deploy_agent(Config.load())
    if args.agent_command == "stop":
        ids = ",".join(map(str, args.pids))
        script = (
            f"Stop-Process -Id {ids} -Force -ErrorAction SilentlyContinue\n"
            f"Wait-Process -Id {ids} -Timeout 5 -ErrorAction SilentlyContinue\n"
            f"$left = (Get-Process -Id {ids} -ErrorAction SilentlyContinue).Id\n"
            "if ($left) { throw \"still running: $($left -join ', ')\" }"
        )
        try:
            result = daemon.exec(script, timeout_s=15)
        except daemon.DaemonError as exc:
            print(f"could not stop {ids}: {exc}", file=sys.stderr)
            return 1
        if not result.ok:
            print(
                (
                    result.stderr.strip() or result.stdout.strip() or f"exit {result.rc}"
                ).splitlines()[0],
                file=sys.stderr,
            )
            return 1
        return 0
    if args.agent_command == "display":
        from nap_vm.display import resolve_config, sync_guest_display

        resolved = resolve_config(Config.load())
        try:
            sync_guest_display(resolved)
        except daemon.DaemonError as exc:
            print(f"could not apply display settings: {exc}", file=sys.stderr)
            return 1
        print(
            f"display {resolved.width}x{resolved.height}@{resolved.hz}, scale {resolved.scale}%: applied"
        )
        return 0
    current = daemon.state()
    if current is None:
        print("agent unreachable: nap-vmd is not running", file=sys.stderr)
        return 1
    if current.get("link") != "up":
        why = daemon.link_error(current)
        print(
            f"agent link {current.get('link') or 'down'}" + (f": {why}" if why else ""),
            file=sys.stderr,
        )
        return 1
    print(f"agent {current.get('agent_version') or '?'} healthy")
    return 0


# --- the rest -----------------------------------------------------------------


def _cmd_doctor(args: argparse.Namespace) -> int:
    from nap_vm import deps

    if args.install_missing:
        return deps.install_missing()
    fam = deps.family()
    print(f"nap-vm {__version__} on {fam or 'an unknown distribution'}")
    results = deps.report()
    deps.print_report(results, fam)
    from nap_vm.config import Config

    for note in [deps.LAUNCH_NOTE, *deps.share_notes(Config.load())]:
        print(f"note: {note}")
    missing = [c for c, ok in results if not ok and c.stage in ("install", "setup")]
    if missing:
        if cmd := deps.install_command(missing, fam):
            print(f"\nInstall the missing packages: sudo {fx.quote(cmd)}")
        return 1
    print("\nEverything nap-vm needs is here.")
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    from nap_vm import uninstall
    from nap_vm.config import Config

    remove_config = True if args.remove_config else (False if args.keep_config else None)
    return uninstall.run(
        Config.load(), purge=args.purge, remove_config=remove_config,
        remove_command=not args.keep_command,
    )  # fmt: skip


PLATFORM_REFUSED = 2


def _setup_refusal() -> str | None:
    """``setup`` checks the install state before it changes anything (not even the log):
    no VM, an install still running or interrupted are refusals."""
    from nap_vm import firstrun
    from nap_vm.config import Config

    try:
        firstrun.install_finished(Config.load().vm.vm_dir())
    except firstrun.FirstRunError as exc:
        return str(exc)
    return None


def _platform_refusal(args: argparse.Namespace) -> str | None:
    """Commands that run or talk to the VM stop on a non-x86_64 host before they change
    anything; ``--dry-run``, ``doctor``, ``state``, ``vm status`` and ``uninstall`` still work."""
    from nap_vm import deps

    if fx.DRY_RUN or args.command not in deps.LIVE_COMMANDS:
        return None
    if args.command == "vm" and getattr(args, "vm_command", None) == "status":
        return None
    return deps.platform_problem()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    fx.set_dry_run(bool(getattr(args, "dry_run", False) or args.dry_run_top))
    if args.command is None:
        parser.print_help()
        return 0
    cmd = args.command
    if refused := _platform_refusal(args):
        print(f"nap-vm {cmd}: {refused}", file=sys.stderr)
        return PLATFORM_REFUSED
    if cmd == "setup" and not fx.DRY_RUN and (refused := _setup_refusal()):
        print(f"nap-vm setup: {refused}", file=sys.stderr)
        return 1
    if cmd not in READ_ONLY:  # reading commands leave no trace, not even the log
        fx.log(f"nap-vm {' '.join(sys.argv[1:] if argv is None else argv)}")
    try:
        if cmd == "install":
            return _cmd_install(args)
        if cmd == "setup":
            return _cmd_setup(args)
        if cmd == "menu" and args.menu_command == "sync":
            return _menu_sync()
        if cmd == "applet" and args.applet_command == "install":
            return _applet_install()
        if cmd == "open":
            return _cmd_open(args)
        if cmd == "send":
            return _cmd_send(args)
        if cmd == "apps":
            return _cmd_apps(args)
        if cmd == "vm":
            return _cmd_vm(args)
        if cmd == "off":
            return _cmd_off(args.force)
        if cmd == "agent":
            return _cmd_agent(args)
        if cmd == "watch":
            from nap_vm import watch
            from nap_vm.config import Config

            for line in watch.once(Config.load()):
                print(line)
            return 0
        if cmd == "audiogridder" and args.ag_command == "install":
            from nap_vm import audiogridder
            from nap_vm.config import Config

            for line in audiogridder.install(Config.load()):
                print(line)
            return 0
        if cmd == "rack" and args.rack_command == "install":
            from nap_vm import rack
            from nap_vm.config import Config

            for line in rack.install(Config.load()):
                print(line)
            return 0
        if cmd == "doctor":
            return _cmd_doctor(args)
        if cmd == "uninstall":
            return _cmd_uninstall(args)
    except RuntimeError as exc:
        print(f"nap-vm {cmd}: {exc}", file=sys.stderr)
        return 1
    from nap_vm.cli_omarchy import handle_omarchy

    if cmd == "applet":
        args.plugin_command = args.applet_command
        args.omarchy_command = "plugin"
    else:
        args.omarchy_command = cmd
    return handle_omarchy(args)


if __name__ == "__main__":
    raise SystemExit(main())
