# SPDX-License-Identifier: MIT
"""Client for the nap-vmd control socket (JSON lines over a unix stream)."""

from __future__ import annotations

import json
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from nap_vm.apps import AppInfo
from nap_vm.paths import runtime_dir


class DaemonError(RuntimeError):
    """The daemon is unreachable or answered ``ok: false``."""


@dataclass(frozen=True)
class ExecResult:
    """Outcome of a guest-side script run (the control socket's ``exec`` reply)."""

    rc: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


def ps_literal(text: str) -> str:
    """``text`` as a PowerShell single-quoted string: PowerShell also treats the typographic quotes as quotes."""
    return "'" + "".join(c * 2 if c in "'\u2018\u2019\u201a\u201b" else c for c in text) + "'"


def socket_path() -> Path:
    return runtime_dir() / "nap-vmd.sock"


MAX_LINE = 16 << 20  # nap-vmd drops longer request lines (crates/nap-vmd ctl.rs)


def request(obj: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    """Send one request line, return the parsed response (raises on ``ok: false``)."""
    payload = json.dumps(obj).encode("utf-8") + b"\n"
    if len(payload) > MAX_LINE:
        raise DaemonError(
            f"request is {len(payload) >> 20} MiB; the control socket takes {MAX_LINE >> 20} MiB at most"
        )
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(socket_path()))
            sock.sendall(payload)
            with sock.makefile("rb") as reader:
                line = reader.readline()
    except OSError as exc:  # includes timeout, refused, missing socket
        raise DaemonError(f"nap-vmd unreachable: {exc}") from exc
    try:
        reply = json.loads(line)
    except json.JSONDecodeError as exc:
        raise DaemonError("nap-vmd sent an invalid response") from exc
    if not isinstance(reply, dict) or not reply.get("ok"):
        error = reply.get("error") if isinstance(reply, dict) else None
        raise DaemonError(str(error or "nap-vmd request failed"))
    return reply


def run_target(app: AppInfo) -> str:
    """The ``app`` string the daemon gets (and echoes back per window in ``state``)."""
    return f"shell:AppsFolder\\{app.launch_uri}" if app.launch_uri else app.executable


def split_args(text: str) -> list[str]:
    """Split a Windows command-line tail into argv items (CommandLineToArgvW rules).

    Never raises: an unbalanced quote runs to the end of the text.
    """
    out: list[str] = []
    cur: list[str] = []
    have = False
    quoted = False
    i, n = 0, len(text or "")
    while i < n:
        c = text[i]
        if c == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            count = j - i
            if j < n and text[j] == '"':
                cur.append("\\" * (count // 2))
                if count % 2:
                    cur.append('"')
                    j += 1
                have = True
                i = j
                continue
            cur.append("\\" * count)
            have = True
            i = j
            continue
        if c == '"':
            if quoted and text[i + 1 : i + 2] == '"':
                cur.append('"')
                i += 2
                continue
            quoted = not quoted
            have = True
        elif c in " \t" and not quoted:
            if have:
                out.append("".join(cur))
                cur, have = [], False
        else:
            cur.append(c)
            have = True
        i += 1
    if have:
        out.append("".join(cur))
    return out


def run(app: AppInfo) -> dict[str, Any]:
    msg = {
        "cmd": "run",
        "app": run_target(app),
        "args": split_args(app.args),
        "slug": app.name,
        "env": getattr(app, "env", {}) or {},
    }
    return request(msg, timeout=45)


def process_name(app: AppInfo) -> str:
    """The guest process name to look for; empty for packaged (UWP) apps."""
    return "" if app.launch_uri else PureWindowsPath(app.executable).stem


def process_running(app: AppInfo) -> bool:
    """Whether the app's process runs in the guest (by executable name)."""
    name = process_name(app)
    if not name:
        return False
    script = f"if (Get-Process -Name {ps_literal(name)} -ErrorAction SilentlyContinue) {{ 'yes' }}"
    return exec(script, timeout_s=15).stdout.strip() == "yes"


def already_running(app: AppInfo) -> bool:
    """A ``keep_awake`` app (a server: one instance) whose process already runs in the guest.

    Other apps may run twice (two Notepads); packaged apps have no process name to look for.
    """
    return app.keep_awake and process_running(app)


def state() -> dict[str, Any] | None:
    """The daemon state, or ``None`` when it is not running."""
    try:
        return request({"cmd": "state"}, timeout=5)
    except DaemonError:
        return None


def link_error(current: dict[str, Any]) -> str:
    """Why nap-vmd refuses the agent (protocol mismatch), empty when it reports nothing."""
    err = current.get("link_error")
    if not err:
        return ""
    proto = current.get("proto")
    return f"{err} (nap-vmd speaks protocol {proto})" if proto is not None else str(err)


def close(hwnd: int) -> None:
    request({"cmd": "close", "hwnd": hwnd})


CLOSE_WAIT_S = 15.0


def close_all_windows(wait: float = CLOSE_WAIT_S) -> list[dict[str, Any]]:
    """Ask every presented guest window to close; the windows still open after ``wait`` seconds.

    Save prompts and Yes/No boxes stay up by design, so what remains is what needs the user.
    Menus (``OwnedPopup``) do not count. A paused daemon presents nothing: nothing to ask.
    Raises DaemonError when asking is impossible (daemon down, agent link down, a close or the
    follow-up state failing): "could not ask" is not "nothing left"."""
    st = state()
    if st is None:
        raise DaemonError("nap-vmd is not running")
    if st.get("paused"):
        return []
    if st.get("link") != "up":
        raise DaemonError("the agent link is down")
    for w in st["windows"]:
        if w["kind"] == "Toplevel":
            close(w["hwnd"])
    deadline = time.monotonic() + wait
    while True:
        current = state()
        if current is None:
            raise DaemonError("nap-vmd went away while the windows were closing")
        left = [w for w in current.get("windows", []) if w["kind"] != "OwnedPopup"]
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(0.5)


def show(slug: str) -> str:
    """Open the window of a running background/tray app; returns what the guest did."""
    return request({"cmd": "show", "slug": slug}, timeout=15).get("detail", "")


def display(width: int, height: int, hz: int, dpi: int) -> None:
    request({"cmd": "display", "w": width, "h": height, "hz": hz, "dpi": dpi})


def exec(script: str, timeout_s: int = 60) -> ExecResult:  # noqa: A001 - mirrors the socket verb
    reply = request(
        {"cmd": "exec", "script": script, "timeout_s": timeout_s}, timeout=timeout_s + 10
    )
    return ExecResult(
        rc=int(reply.get("rc", 1)),
        stdout=str(reply.get("stdout", "")),
        stderr=str(reply.get("stderr", "")),
    )


def pause() -> None:
    """Drop all windows and the agent link; no-op when the daemon is not running."""
    try:
        request({"cmd": "pause"})
    except DaemonError:
        pass


def resume() -> None:
    """Reconnect to the agent; no-op when the daemon is not running."""
    try:
        request({"cmd": "resume"})
    except DaemonError:
        pass


def wake() -> None:
    """The VM runs again after a pause: nap-vmd resyncs the guest clock; no-op when it is not running."""
    try:
        request({"cmd": "wake"})
    except DaemonError:
        pass


def quit() -> None:  # noqa: A001
    """Ask a running daemon to shut down; no-op when it is not running."""
    try:
        request({"cmd": "quit"})
    except DaemonError:
        pass


def wait_link(wait: float = 20.0) -> None:
    """Wait until the agent link is up; returns silently on timeout (``run`` queues)."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        current = state()
        if current is None or current.get("paused") or current.get("link") == "up":
            return
        time.sleep(0.25)


def ensure_running(wait: float = 10.0, *, link: bool = True) -> None:
    """Start the daemon if needed; wait for the agent link unless it is paused."""
    if state() is None:
        try:
            subprocess.run(["systemctl", "--user", "start", "nap-vmd"], check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DaemonError(f"could not start nap-vmd: {exc}") from exc
        deadline = time.monotonic() + wait
        while state() is None:
            if time.monotonic() >= deadline:
                raise DaemonError("nap-vmd did not open its control socket in time")
            time.sleep(0.2)
    if link:
        wait_link()
