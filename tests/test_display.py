# SPDX-License-Identifier: MIT
from __future__ import annotations

import pytest

from nap_vm.config import DisplayConfig
from nap_vm.display import ResolvedDisplay, resolve, sync_guest_display

MONITOR = {"width": 3200, "height": 2000, "refreshRate": 120.0, "scale": 2.0, "focused": True}


def test_defaults_follow_the_host_monitor():
    assert resolve(DisplayConfig(), MONITOR) == ResolvedDisplay(3200, 2000, 120, 200, 60)


def test_auto_fields_follow_the_host_monitor():
    resolved = resolve(DisplayConfig(width=0, height=0, hz=0, scale=0, max_fps=0), MONITOR)
    assert resolved == ResolvedDisplay(3200, 2000, 120, 200, 120)
    assert resolved.pixel_ratio == 2.0


@pytest.mark.parametrize(("factor", "percent"), [(1.0, 100), (1.25, 125), (1.6, 150), (2.4, 250)])
def test_fractional_host_scales_snap_to_windows_steps(factor, percent):
    assert resolve(DisplayConfig(scale=0), {"scale": factor}).scale == percent


def test_auto_without_a_monitor_falls_back_to_defaults():
    resolved = resolve(DisplayConfig(width=0, height=0, hz=0, scale=0, max_fps=0), None)
    assert resolved == ResolvedDisplay(1920, 1080, 60, 100, 60)


def test_configured_scale_snaps_to_a_windows_step():
    assert DisplayConfig(scale=190).scale == 200


def test_sync_sends_the_display_through_the_daemon(monkeypatch):
    from nap_vm import daemon

    sent: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr(daemon, "display", lambda w, h, hz, dpi: sent.append((w, h, hz, dpi)))
    assert sync_guest_display(ResolvedDisplay(3200, 2000, 120, 200, 120)) is True
    assert sent == [(3200, 2000, 120, 200)]
