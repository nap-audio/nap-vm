# SPDX-License-Identifier: MIT
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nap_vm.omarchy.plugin import PluginError
from nap_vm.omarchy.setup import run_setup


class _App:
    def __init__(self, name: str) -> None:
        self.name = name
        self.slug = name


def _base_kwargs(calls: list[str], **overrides: Any) -> dict[str, Any]:
    """Fully-injected happy-path defaults; override per test."""

    def rec(name: str, ret: Any = None):
        def _fn(*a: Any, **k: Any) -> Any:
            calls.append(name)
            return ret

        return _fn

    kwargs: dict[str, Any] = {
        "cfg": SimpleNamespace(vm=SimpleNamespace(dir="/vms/win", vm_dir=lambda: Path("/vms/win"))),
        "timeout": 5,
        "clock": lambda: 0.0,
        "sleep": rec("sleep"),
        "vm_configured": lambda: True,
        "start": rec("start"),
        "link_ready": rec("link_ready", True),
        "discover": rec("discover", ([_App("acrobat"), _App("word"), _App("excel")], [])),
        "persist": rec("persist"),
        "sync": rec("sync", 3),
        "applet": rec("applet", {"enabled": True, "warnings": []}),
        "install_gate": rec("install_gate", "installed"),
        "first_boot": rec("first_boot"),
        "prepare_guest": rec("prepare_guest", ["initialized L:", "N: = downloads"]),
        "record": lambda cfg, phase: calls.append(f"phase:{phase}"),
    }
    kwargs.update(overrides)
    return kwargs


def test_happy_path_runs_steps_in_order() -> None:
    calls: list[str] = []
    result = run_setup(**_base_kwargs(calls))

    assert result["ok"] is True
    assert result["stage"] == "done"
    assert result["apps"] == 3
    assert result["warnings"] == []
    assert calls == [
        "install_gate", "start", "link_ready", "first_boot", "phase:first-boot-verified",
        "prepare_guest", "phase:guest-ready", "discover", "persist", "sync", "applet", "phase:ready",
    ]  # fmt: skip
    step_names = [s["name"] for s in result["steps"]]
    assert step_names == [
        "preflight", "start", "wait-agent", "first-logon", "guest", "discover", "menu", "applet",
    ]  # fmt: skip


def test_setup_refuses_while_windows_is_still_installing() -> None:
    from nap_vm.firstrun import FirstRunError

    calls: list[str] = []

    def still(cfg):
        raise FirstRunError("Windows is still installing (the install VM is running).")

    result = run_setup(**_base_kwargs(calls, install_gate=still))
    assert result["ok"] is False and result["stage"] == "preflight"
    assert "still installing" in result["error"] and calls == []


def test_a_failed_first_logon_stops_before_anything_is_sent() -> None:
    from nap_vm.firstrun import FirstRunError

    calls: list[str] = []

    def failed(cfg):
        raise FirstRunError("the Windows first logon reported failures: drivers")

    result = run_setup(**_base_kwargs(calls, first_boot=failed))
    assert result["stage"] == "first-logon" and "prepare_guest" not in calls
    assert not any(c.startswith("phase:") for c in calls)


def test_missing_library_disk_or_share_stops_setup() -> None:
    from nap_vm.firstrun import FirstRunError

    calls: list[str] = []

    def no_l(cfg):
        raise FirstRunError("Windows does not show N:, L:")

    result = run_setup(**_base_kwargs(calls, prepare_guest=no_l))
    assert result["stage"] == "guest" and "discover" not in calls
    assert "phase:guest-ready" not in calls


def test_preflight_fails_when_no_vm_is_configured() -> None:
    calls: list[str] = []
    result = run_setup(**_base_kwargs(calls, vm_configured=lambda: False))

    assert result["ok"] is False
    assert result["stage"] == "preflight"
    assert calls == []
    assert "nap-vm install --iso" in result["error"]


def test_start_failure_returns_error() -> None:
    calls: list[str] = []

    def boom(cfg: Any) -> None:
        calls.append("start")
        raise RuntimeError("qemu missing")

    result = run_setup(**_base_kwargs(calls, start=boom))

    assert result["ok"] is False
    assert result["stage"] == "start"
    assert "discover" not in calls


def test_agent_link_timeout_fails_before_discovery() -> None:
    calls: list[str] = []
    result = run_setup(**_base_kwargs(calls, timeout=0, link_ready=lambda cfg: False))

    assert result["ok"] is False
    assert result["stage"] == "wait-agent"
    assert "discover" not in calls
    assert "sync" not in calls


def test_plugin_error_degrades_to_warning() -> None:
    calls: list[str] = []

    def _applet() -> dict[str, Any]:
        calls.append("applet")
        raise PluginError("omarchy-shell not running")

    result = run_setup(**_base_kwargs(calls, applet=_applet))

    assert result["ok"] is True
    assert any("applet" in w for w in result["warnings"])
    applet_step = next(s for s in result["steps"] if s["name"] == "applet")
    assert applet_step["status"] == "warning"


def test_no_applet_skips_plugin_install() -> None:
    calls: list[str] = []
    result = run_setup(**_base_kwargs(calls, install_applet=False))

    assert result["ok"] is True
    assert "applet" not in calls
    applet_step = next(s for s in result["steps"] if s["name"] == "applet")
    assert applet_step["status"] == "skipped"


# --- CLI wiring ---------------------------------------------------------------


def test_cmd_setup_returns_0_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    import nap_vm.omarchy.setup as setup_mod
    from nap_vm.cli_omarchy import _cmd_setup

    def _fake_run_setup(**kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "stage": "done",
            "apps": 4,
            "steps": [{"name": "applet", "status": "ok", "detail": "enabled"}],
            "warnings": [],
        }

    monkeypatch.setattr(setup_mod, "run_setup", _fake_run_setup)
    monkeypatch.setattr(setup_mod, "install_daemon", lambda cfg: "nap-vmd installed")
    from nap_vm.config import Config

    monkeypatch.setattr(Config, "load", classmethod(lambda cls: object()))
    args = SimpleNamespace(timeout=300, no_applet=False)
    assert _cmd_setup(args) == 0


def test_cmd_setup_returns_1_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import nap_vm.omarchy.setup as setup_mod
    from nap_vm.cli_omarchy import _cmd_setup

    def _fake_run_setup(**kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "stage": "start",
            "error": "qemu missing",
            "steps": [{"name": "start", "status": "failed", "detail": "qemu missing"}],
            "warnings": [],
        }

    monkeypatch.setattr(setup_mod, "run_setup", _fake_run_setup)
    monkeypatch.setattr(setup_mod, "install_daemon", lambda cfg: "nap-vmd installed")
    from nap_vm.config import Config

    monkeypatch.setattr(Config, "load", classmethod(lambda cls: object()))
    args = SimpleNamespace(timeout=300, no_applet=False)
    assert _cmd_setup(args) == 1
