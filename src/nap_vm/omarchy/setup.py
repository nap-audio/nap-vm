# SPDX-License-Identifier: MIT
"""One-command orchestrator for a working nap-vm install.

``run_setup`` wraps the host-side steps (install finished? → start the VM →
wait for the agent link → first logon verified → library disk and shares
ready → discover apps → sync the menu → install the applet) into a single
idempotent, resumable flow; the phases are recorded by ``nap_vm.firstrun``. Every external side-effect is injected as a
keyword-defaulted callable so the whole thing can be unit-tested without
touching QEMU, the daemon, or the filesystem.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _default_link_ready(cfg: Any) -> bool:
    """True once nap-vmd reports its agent link up (or is paused)."""
    from nap_vm import daemon

    try:
        daemon.ensure_running(link=False)
    except daemon.DaemonError:
        return False
    current = daemon.state()
    return current is not None and (current.get("link") == "up" or current.get("paused"))


def _default_vm_configured() -> bool:
    from nap_vm.config import Config

    return (Config.load().vm.vm_dir() / "data.img").is_file()


def _step(name: str, status: str, detail: str = "") -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def run_setup(
    *,
    cfg: Any = None,
    timeout: int = 300,
    install_applet: bool = True,
    refresh_timeout: int = 180,
    poll_interval: float = 3.0,
    load_config: Callable[[], Any] | None = None,
    vm_configured: Callable[[], bool] = _default_vm_configured,
    start: Callable[..., Any] | None = None,
    link_ready: Callable[[Any], bool] = _default_link_ready,
    sleep: Callable[[float], Any] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    discover: Callable[..., Any] | None = None,
    persist: Callable[..., Any] | None = None,
    sync: Callable[..., int] | None = None,
    applet: Callable[..., dict[str, Any]] | None = None,
    install_gate: Callable[[Any], str] | None = None,
    first_boot: Callable[[Any], None] | None = None,
    prepare_guest: Callable[[Any], list[str]] | None = None,
    record: Callable[[Any, str], None] | None = None,
) -> dict[str, Any]:
    """Take a user from an installed VM directory to a populated Omarchy menu.

    Returns a result dict. ``ok`` is True only on full success.
    """
    steps: list[dict[str, str]] = []
    warnings: list[str] = []

    def fail(stage: str, error: str, **extra: Any) -> dict[str, Any]:
        return {"ok": False, "stage": stage, "error": error, "steps": steps, **extra}

    if load_config is None:
        from nap_vm.config import Config

        load_config = Config.load
    if cfg is None:
        cfg = load_config()

    from nap_vm import firstrun

    if record is None:

        def record(cfg: Any, phase: str) -> None:
            firstrun.mark(cfg.vm.vm_dir(), phase)

    # --- 1. Preflight: a VM nap-vm installed, its install finished ----------
    if not vm_configured():
        steps.append(_step("preflight", "failed", f"no VM disk in {cfg.vm.vm_dir()}"))
        return fail("preflight", "No Windows VM yet: run `nap-vm install --iso PATH` first")
    if install_gate is None:

        def install_gate(cfg: Any) -> str:
            return firstrun.install_finished(cfg.vm.vm_dir())

    try:
        phase = install_gate(cfg)
    except firstrun.FirstRunError as exc:
        steps.append(_step("preflight", "failed", str(exc)))
        return fail("preflight", str(exc))
    steps.append(_step("preflight", "ok", f"VM directory {cfg.vm.vm_dir()} (phase {phase})"))

    # --- 2. Start + wait for the agent link --------------------------------
    if start is None:
        from nap_vm.vm import launcher

        def start(cfg: Any) -> None:  # noqa: ARG001 - injected default
            launcher.start(cfg, wait=False)

    try:
        start(cfg)
    except Exception as exc:  # noqa: BLE001
        steps.append(_step("start", "failed", str(exc)))
        return fail("start", f"Failed to start the VM: {exc}")
    steps.append(_step("start", "ok", "VM start requested"))

    deadline = clock() + max(0, timeout)
    agent_ok = False
    while True:
        if link_ready(cfg):
            agent_ok = True
            break
        if clock() >= deadline:
            break
        sleep(poll_interval)
    if not agent_ok:
        steps.append(_step("wait-agent", "failed", f"no agent link within {timeout} s"))
        error = f"the guest agent did not come up within {timeout} s"
        if phase in ("installing", "installed"):  # first boot: the first logon may have failed
            error += (
                ". On the first boot this usually means the Windows first logon failed: look at "
                "`nap-vm vm console` (C:\\OEM\\firstlogon.failed, C:\\nap-vm-firstlogon.log); "
                f"then start over with {firstrun.RETRY}"
            )
        return fail("wait-agent", error)
    steps.append(_step("wait-agent", "ok", "guest agent link is up"))

    # --- 2b. First logon finished, library disk and shares ready -------------
    if first_boot is None:

        def first_boot(cfg: Any) -> None:
            from nap_vm.desktop.open import _exec

            if not firstrun.reached(cfg.vm.vm_dir(), "first-boot-verified"):
                firstrun.check_first_logon(_exec)

    if prepare_guest is None:
        prepare_guest = firstrun.prepare_guest
    try:
        first_boot(cfg)
        record(cfg, "first-boot-verified")
        steps.append(_step("first-logon", "ok", "Windows first logon finished"))
        detail = "; ".join(prepare_guest(cfg))
        record(cfg, "guest-ready")
        steps.append(_step("guest", "ok", detail or "library disk and shares ready"))
    except (firstrun.FirstRunError, RuntimeError) as exc:
        stage = "guest" if any(s["name"] == "first-logon" for s in steps) else "first-logon"
        steps.append(_step(stage, "failed", str(exc)))
        return fail(stage, str(exc))

    # --- 3. Discover + menu + applet ----------------------------------------
    if discover is None or persist is None:
        from nap_vm.guest.discovery import discover_apps as _discover_apps
        from nap_vm.guest.discovery import persist_discovered as _persist_discovered

        discover = discover or _discover_apps
        persist = persist or _persist_discovered
    from nap_vm.guest.discovery import DiscoveryError

    try:
        apps, schemes = discover(cfg, timeout=refresh_timeout)
    except DiscoveryError as exc:
        steps.append(_step("discover", "failed", str(exc)))
        return fail("discover", f"App discovery failed: {exc}")
    persist(apps)
    app_count = len(apps)
    steps.append(_step("discover", "ok", f"discovered {app_count} app(s)"))

    if sync is None:
        from nap_vm.omarchy.menu import sync_menu

        sync = sync_menu
    visible = sync()
    from nap_vm.desktop.icons import install_nap_vm_icon

    install_nap_vm_icon()
    steps.append(_step("menu", "ok", f"synced {visible} app(s) to the Omarchy menu"))

    if install_applet:
        if applet is None:
            from nap_vm.omarchy.plugin import install_plugin

            applet = install_plugin
        from nap_vm.omarchy.plugin import PluginError

        try:
            plugin_result = applet()
        except PluginError as exc:
            warnings.append(f"applet install skipped: {exc}")
            steps.append(_step("applet", "warning", str(exc)))
        else:
            for warning in plugin_result.get("warnings", []):
                warnings.append(warning)
            enabled = plugin_result.get("enabled")
            steps.append(
                _step("applet", "ok", "enabled" if enabled else "linked (enable manually)")
            )
    else:
        steps.append(_step("applet", "skipped", "--no-applet"))

    record(cfg, "ready")
    return {
        "ok": True,
        "stage": "done",
        "steps": steps,
        "apps": app_count,
        "warnings": warnings,
    }


def install_daemon(
    cfg: Any = None,
    *,
    repo: Path | None = None,
    which: Callable[[str], Any] = shutil.which,
) -> str:
    """Build nap-vmd, install it to ~/.local/bin and install/enable its user unit.

    Returns a one-line status; a missing cargo or a failed build leaves a
    previously installed daemon alone. Dry-run: prints the steps."""
    from nap_vm import fx, owned
    from nap_vm.paths import bundle_dir, cargo_target_dir, systemd_user_dir
    from nap_vm.units import nap_vmd_exe, render_unit

    repo = repo or bundle_dir()
    unit = repo / "data" / "systemd" / "nap-vmd.service"
    if not which("cargo") and not fx.DRY_RUN:
        return "nap-vmd skipped: cargo not found (install Rust, then run `nap-vm setup` again)"
    if not unit.is_file() or not (repo / "Cargo.toml").is_file():
        return "nap-vmd skipped: the nap-vm sources were not found"
    try:
        fx.run(
            ["cargo", "build", "--release", "-p", "nap-vmd"],
            why="build the window daemon",
            cwd=repo,
            env=owned.build_env(),
        )
        binary = nap_vmd_exe()
        built = cargo_target_dir() / "release" / "nap-vmd"
        if fx.DRY_RUN:
            fx.say(f"would copy {built} to {binary}")
        else:
            owned.copy_file(built, binary, 0o755)
        owned.write_text(systemd_user_dir() / "nap-vmd.service", render_unit(unit.read_text()))
        if cfg is not None:
            from nap_vm.vm.launcher import write_daemon_dropin

            write_daemon_dropin(cfg)
        fx.run(["systemctl", "--user", "daemon-reload"], check=False)
        fx.run(
            ["systemctl", "--user", "enable", "nap-vmd.service"], why="start it with the session"
        )
        # enable keeps a running old binary; restart swaps it in
        fx.run(["systemctl", "--user", "restart", "nap-vmd.service"])
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return f"nap-vmd skipped: {exc}"
    if fx.DRY_RUN:
        return f"(dry-run: nap-vmd would be installed to {nap_vmd_exe()})"
    return f"nap-vmd installed to {nap_vmd_exe()}"
