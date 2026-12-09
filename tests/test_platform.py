# SPDX-License-Identifier: MIT
"""Supported platform: the VM needs x86_64 + KVM; other hosts get a clear refusal before
anything changes, and setup without Hyprland/Omarchy skips the look-and-feel parts."""

from __future__ import annotations

import pytest

from nap_vm import cli, deps

ARM = deps.machine_problem("aarch64")


def test_only_x86_64_runs_the_vm() -> None:
    assert deps.machine_problem("x86_64") is None and deps.machine_problem("AMD64") is None
    assert "x86_64 host" in ARM and "doctor" in ARM


@pytest.mark.parametrize(
    "argv",
    [["install", "--iso", "/x.iso"], ["setup"], ["open", "a.exe"], ["send", "a.exe"],
     ["vm", "start"], ["off"], ["audiogridder", "install"], ["watch", "--once"]],
)  # fmt: skip
def test_live_commands_stop_on_arm_before_writing_anything(argv, monkeypatch, capsys) -> None:
    from nap_vm.paths import state_dir

    monkeypatch.setattr(deps, "platform_problem", lambda: ARM)
    assert cli.main(argv) == cli.PLATFORM_REFUSED
    assert "x86_64 host" in capsys.readouterr().err
    assert not state_dir().exists()  # not even the log was written


@pytest.mark.parametrize(
    "argv", [["doctor"], ["vm", "status"], ["setup", "--dry-run"], ["uninstall", "--dry-run"]]
)
def test_reading_and_dry_run_commands_still_work_on_arm(argv, monkeypatch) -> None:
    monkeypatch.setattr(deps, "platform_problem", lambda: ARM)
    monkeypatch.setattr(cli, "_platform_refusal", cli._platform_refusal)
    import argparse

    args = cli._build_parser().parse_args(argv)
    from nap_vm import fx

    fx.set_dry_run(bool(getattr(args, "dry_run", False) or args.dry_run_top))
    try:
        assert cli._platform_refusal(args) is None
    finally:
        fx.set_dry_run(False)
    assert isinstance(args, argparse.Namespace)


def test_doctor_lists_the_cpu_check(monkeypatch) -> None:
    monkeypatch.setattr(deps, "platform_problem", lambda: ARM)
    cpu = next(c for c in deps.CHECKS if c.test == "arch")
    assert cpu.stage == "install" and not deps.passes(cpu)
    assert "doctor, --dry-run and uninstall" in deps.hint(cpu, "arch")


def test_setup_without_hyprland_skips_menu_and_applet(monkeypatch, capsys) -> None:
    import nap_vm.omarchy.setup as setup_mod

    monkeypatch.setattr(deps, "presentation_missing", lambda: ["hyprctl", "omarchy-shell"])
    monkeypatch.setattr(cli, "_check_deps", lambda stages: True)
    monkeypatch.setattr(cli, "_setup_refusal", lambda: None)
    monkeypatch.setattr(setup_mod, "install_daemon", lambda cfg: "daemon ok")
    seen = {}

    def fake_run_setup(**kw):
        seen.update(kw)
        return {"ok": False, "error": "stop here", "steps": []}

    monkeypatch.setattr(setup_mod, "run_setup", fake_run_setup)
    assert cli.main(["setup"]) == 1
    assert seen["install_applet"] is False and seen["sync"]() == 0
    assert "launcher entries and the bar applet are skipped" in capsys.readouterr().out
