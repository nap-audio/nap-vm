# SPDX-License-Identifier: MIT
"""Resolve the guest display mode/scaling and keep the guest agent in sync.

``[display]`` fields set to 0 follow the host monitor that shows nap-vm:
its physical resolution, refresh rate and Hyprland scale. Matching the
guest's DPI scaling to the host scale lets presenters show guest pixels 1:1
on physical pixels (sharp text on HiDPI screens) instead of stretching a
100%-DPI frame.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any

from nap_vm.config import DPI_STEPS, Config, DisplayConfig

# Used for any auto field when no Hyprland monitor answers (1080p, 60 Hz, 100 %).
FALLBACK = DisplayConfig(width=1920, height=1080, hz=60, scale=100, max_fps=60)


@dataclass(frozen=True)
class ResolvedDisplay:
    width: int
    height: int
    hz: int
    scale: int  # Windows scaling in percent
    max_fps: int

    @property
    def pixel_ratio(self) -> float:
        """Guest pixels per host logical pixel."""
        return self.scale / 100.0


def host_monitor() -> dict[str, Any] | None:
    """Return the focused Hyprland monitor (``hyprctl -j monitors``), if any."""
    try:
        result = subprocess.run(
            ["hyprctl", "-j", "monitors"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
        monitors = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    if not isinstance(monitors, list) or not monitors:
        return None
    focused = [m for m in monitors if isinstance(m, dict) and m.get("focused")]
    return focused[0] if focused else monitors[0]


def nearest_dpi_step(scale_factor: float) -> int:
    return min(DPI_STEPS, key=lambda step: abs(step - scale_factor * 100))


def resolve(display: DisplayConfig, monitor: dict[str, Any] | None) -> ResolvedDisplay:
    """Fill the zero (auto) fields of ``display`` from ``monitor`` (FALLBACK without one)."""
    fallback = FALLBACK
    monitor = monitor or {}

    def pick(value: int, auto: Any, default: int) -> int:
        if value > 0:
            return value
        try:
            derived = int(round(float(auto)))
        except (TypeError, ValueError):
            derived = 0
        return derived if derived > 0 else default

    try:
        auto_scale = nearest_dpi_step(float(monitor.get("scale") or 1.0))
    except (TypeError, ValueError):
        auto_scale = fallback.scale
    refresh = monitor.get("refreshRate")
    return ResolvedDisplay(
        width=pick(display.width, monitor.get("width"), fallback.width),
        height=pick(display.height, monitor.get("height"), fallback.height),
        hz=pick(display.hz, refresh, fallback.hz),
        scale=display.scale if display.scale > 0 else auto_scale,
        max_fps=pick(display.max_fps, refresh, fallback.max_fps),
    )


def resolve_config(cfg: Config) -> ResolvedDisplay:
    display = cfg.display
    needs_monitor = 0 in (display.width, display.height, display.hz, display.scale, display.max_fps)
    return resolve(display, host_monitor() if needs_monitor else None)


def sync_guest_display(resolved: ResolvedDisplay) -> bool:
    """Push the display settings to the guest through the daemon.

    The daemon owns the agent link and applies the mode idempotently, so this
    returns True when the request was sent.
    """
    from nap_vm import daemon

    daemon.display(resolved.width, resolved.height, resolved.hz, resolved.scale)
    return True
