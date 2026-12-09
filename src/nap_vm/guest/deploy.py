# SPDX-License-Identifier: MIT
"""Deliver the bundled guest agent into a running guest and restart it.

The agent serves the very ``exec`` used to replace it, so the swap is handed to
the one-shot helper the first-logon payload installed (``agent-restart.ps1``,
which stops the agent, copies the staged exe and re-registers the scheduled
task) instead of overwriting a running binary.
"""

from __future__ import annotations

import base64
import hashlib
import subprocess
import time
from datetime import datetime
from pathlib import Path

from nap_vm.config import Config
from nap_vm.paths import bundle_dir, cargo_target_dir
from nap_vm.vm.install import AGENT_EXE

_STAGE = r"C:\OEM\nap-vm-agent.exe.new"
_RESTART_HELPER = r"C:\OEM\agent-restart.ps1"


def agent_exe() -> Path:
    """Where the agent build lands (outside the sources)."""
    return cargo_target_dir() / AGENT_EXE


def build_agent(repo: Path) -> Path:
    """Cross-compile the Rust guest agent and return the exe path."""
    from nap_vm.vm.install import build_agent as _build

    return _build(repo)


def stale(exe: Path, repo: Path) -> bool:
    """The exe is older than the agent/proto sources (or the lockfile) it was built from."""
    sources = [repo / "Cargo.lock", *(p for crate in ("nap-vm-agent", "nap-vm-proto")
               for pat in ("*.rs", "Cargo.toml") for p in (repo / "crates" / crate).rglob(pat))]  # fmt: skip
    return any(p.stat().st_mtime > exe.stat().st_mtime for p in sources if p.is_file())


def deliver_script(exe: bytes) -> str:
    """``exec`` payload that stages the exe and schedules the restart."""
    digest = hashlib.sha256(exe).hexdigest()
    encoded = base64.b64encode(exe).decode("ascii")
    return f"""
$ErrorActionPreference = 'Stop'
$stage = '{_STAGE}'
[IO.File]::WriteAllBytes($stage, [Convert]::FromBase64String('{encoded}'))
$actual = (Get-FileHash -LiteralPath $stage -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actual -ne '{digest}') {{ Remove-Item -LiteralPath $stage -Force; throw 'agent delivery hash mismatch' }}
$helper = '{_RESTART_HELPER}'
if (-not (Test-Path -LiteralPath $helper)) {{ throw 'agent-restart.ps1 is missing in C:\\OEM' }}
Start-Process powershell -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',$helper,'-src',$stage
Write-Output $actual
""".strip()


def deploy_agent(cfg: Config, *, repo: Path | None = None, wait_seconds: float = 90.0) -> int:
    """Push the bundled agent into the running guest, restart it, wait for the link."""
    from nap_vm import daemon

    repo = repo or bundle_dir()
    exe_path = agent_exe()
    if not exe_path.is_file() or stale(exe_path, repo):
        try:
            exe_path = build_agent(repo)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"agent build failed: {exc}")
            return 1
    digest = hashlib.sha256(exe_path.read_bytes()).hexdigest()
    built = datetime.fromtimestamp(exe_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    print(f"agent exe {digest[:12]} built {built}")

    try:
        daemon.ensure_running(link=False)
        daemon.resume()
        daemon.wait_link()
        current = daemon.state()
        if current is None or current.get("link") != "up":
            why = daemon.link_error(current) if current else ""
            print(
                f"agent link down{f' ({why})' if why else ''}: start the VM first (nap-vm vm start)"
            )
            return 1
        result = daemon.exec(deliver_script(exe_path.read_bytes()), timeout_s=120)
    except daemon.DaemonError as exc:
        print(f"agent delivery failed: {exc}")
        return 1
    if not result.ok or result.stdout.strip().lower() != digest:
        detail = (result.stderr or result.stdout or "delivery rejected").strip()
        print(f"agent delivery failed: {detail[:300]}")
        return 1
    return _wait_up(daemon, wait_seconds, after_restart=True)


def _wait_up(daemon, wait_seconds: float, *, after_restart: bool = False) -> int:
    # exec path: the helper stops the old agent ~2 s after the exec returned, so a link that is
    # still up before it went down once is the old agent's. ssh path: the swap already happened.
    deadline = time.monotonic() + wait_seconds
    restarted = not after_restart
    current = None
    stale_why = ""
    while time.monotonic() < deadline:
        time.sleep(0.5)
        current = daemon.state()
        up = current is not None and current.get("link") == "up"
        if current is not None and (why := daemon.link_error(current)):
            if after_restart:
                print(f"PROTOCOL MISMATCH: {why}")
                return 1
            stale_why = (
                why  # ssh path: nap-vmd still shows the old agent's refusal until it reconnects
            )
        if not up:
            restarted = True
        elif restarted:
            print(f"agent {current.get('agent_version') or '?'} healthy")
            return 0
    print("agent did not restart" if not restarted else "agent did not come back after the restart")
    if stale_why:
        print(f"PROTOCOL MISMATCH: {stale_why}")
    if current is not None and "proto" not in current:
        # A daemon older than the protocol check cannot tell why the new agent refuses it.
        print(
            "PROTOCOL MISMATCH?: the running nap-vmd reports no protocol version, it is stale: "
            "install the matching build and `systemctl --user restart nap-vmd`"
        )
    return 1
