# SPDX-License-Identifier: MIT
"""Desktop notification integration via D-Bus / libnotify."""

from __future__ import annotations

import logging
import shutil
import subprocess

log = logging.getLogger(__name__)


def _sanitize(text: str) -> str:
    """Strip control chars, truncate to 200, then HTML-escape (order preserves entities)."""
    cleaned = "".join(c for c in text if c.isprintable())
    cleaned = cleaned[:200]
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_notification(
    title: str,
    body: str,
    icon: str = "nap-vm",
    urgency: str = "normal",
    replace_id: int = 0,
) -> int:
    """Send a desktop notification using notify-send; returns its id (0 if unknown).

    A nonzero ``replace_id`` updates that notification in place."""
    # Resolve the absolute path: a DE that launches a nap-vm .desktop as a
    # systemd transient unit strips PATH, so a bare "notify-send" raises
    # FileNotFoundError and the error toast silently never shows (#675).
    notify_send = shutil.which("notify-send") or "notify-send"
    cmd = [
        notify_send,
        f"--urgency={urgency}",
        f"--icon={icon}",
        "--app-name=nap-vm",
        "--print-id",
        f"--replace-id={replace_id}",
        _sanitize(title),
        _sanitize(body),
    ]
    # 5s cap: notify-send may block on Wayland sessions without a daemon.
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except FileNotFoundError:
        return 0  # notify-send not available
    except subprocess.TimeoutExpired:
        log.debug("notify-send timed out after 5s (no notification daemon?)")
        return 0
    return int(out) if out.strip().isdigit() else 0


def notify_error(message: str, replace_id: int = 0) -> None:
    send_notification("nap-vm Error", message, urgency="critical", replace_id=replace_id)
