# SPDX-License-Identifier: MIT
from __future__ import annotations

import types
from pathlib import Path

import pytest

from nap_vm import cli
from nap_vm.config import Config
from nap_vm.vm import launcher, qemu


def test_vm_stop_from_unit_skips_retire(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(cli, "_retire_presentation", lambda: calls.append("retire"))
    monkeypatch.setattr(qemu, "stop", lambda wait_unit: calls.append(f"stop wait_unit={wait_unit}"))
    assert cli.main(["vm", "stop", "--from-unit"]) == 0
    assert cli.main(["vm", "stop"]) == 0
    assert calls == ["stop wait_unit=False", "retire", "stop wait_unit=True"]


def test_console_prints_socket(tmp_path: Path, capsys) -> None:
    Config.update({("vm", "dir"): str(tmp_path)})
    assert cli.main(["vm", "console"]) == 0
    assert str(tmp_path / "vnc.sock") in capsys.readouterr().out


def test_vm_start_and_restart_resume_the_daemon(tmp_path: Path, monkeypatch) -> None:
    Config.update({("vm", "dir"): str(tmp_path)})
    calls: list[str] = []
    monkeypatch.setattr(
        launcher, "start", lambda c, wait=True, **kw: calls.append(f"start wait={wait}")
    )
    monkeypatch.setattr(qemu, "stop", lambda wait_unit: calls.append("stop"))
    monkeypatch.setattr(qemu, "state", lambda: "running")
    monkeypatch.setattr("nap_vm.daemon.close_all_windows", lambda: [])
    monkeypatch.setattr(cli, "_retire_presentation", lambda: calls.append("retire"))
    monkeypatch.setattr(cli, "_resume_daemon", lambda: calls.append("resume"))
    monkeypatch.setattr(launcher, "ensure_library_disk", lambda c: calls.append("library") or "")
    monkeypatch.setattr(launcher, "ensure_shares", lambda c: calls.append("shares") or "")
    assert cli.main(["vm", "start", "--no-wait"]) == 0
    assert cli.main(["vm", "start"]) == 0
    assert cli.main(["vm", "restart"]) == 0
    assert cli.main(["vm", "stop"]) == 0
    assert calls == [
        "start wait=False",
        "resume",
        "start wait=True",
        "resume",
        "library",
        "shares",
        "retire",
        "stop",
        "start wait=True",
        "resume",
        "library",
        "shares",
        "retire",
        "stop",
    ]


def _off_env(monkeypatch, left: list[dict] | Exception, vm: str = "running") -> list[str]:
    from nap_vm import daemon

    calls: list[str] = []

    def ask():
        calls.append("ask")
        if isinstance(left, Exception):
            raise left
        return left

    monkeypatch.setattr(daemon, "close_all_windows", ask)
    monkeypatch.setattr(qemu, "state", lambda: vm)
    monkeypatch.setattr(cli, "_retire_presentation", lambda: calls.append("retire"))
    monkeypatch.setattr(cli, "_resume_daemon", lambda: calls.append("resume"))
    monkeypatch.setattr(qemu, "stop", lambda wait_unit: calls.append(f"stop wait_unit={wait_unit}"))
    monkeypatch.setattr(
        "nap_vm.desktop.notify.send_notification", lambda *a, **k: calls.append("toast")
    )
    return calls


def test_off_refuses_when_nobody_can_be_asked(monkeypatch, capsys) -> None:
    from nap_vm import daemon

    calls = _off_env(monkeypatch, daemon.DaemonError("nap-vmd is not running"))
    assert cli.main(["off"]) == cli.OFF_REFUSED  # could not ask is not "nothing left"
    assert calls == ["ask", "toast"]
    assert "could not ask" in capsys.readouterr().err
    calls.clear()
    assert cli.main(["off", "--force"]) == 0
    assert calls == ["retire", "stop wait_unit=True"]


def test_off_of_a_stopped_vm_asks_nobody(monkeypatch) -> None:
    calls = _off_env(
        monkeypatch,
        [{"pid": 1, "app": "x", "title": "", "class": "", "kind": "Toplevel"}],
        vm="off",
    )
    assert cli.main(["off"]) == 0
    assert calls == ["retire", "stop wait_unit=True"]


@pytest.mark.parametrize("argv", [["vm", "stop"], ["vm", "restart"]])
def test_vm_stop_and_restart_share_the_unsaved_work_guard(monkeypatch, argv) -> None:
    left = [{"pid": 7, "app": "notator", "title": "x", "class": "Qt", "kind": "Dialog"}]
    calls = _off_env(monkeypatch, left)
    assert cli.main(argv) == cli.OFF_REFUSED
    assert "stop wait_unit=True" not in calls and "retire" not in calls
    calls.clear()
    assert cli.main(["vm", "stop", "--force"]) == 0
    assert calls == ["retire", "stop wait_unit=True"]


def test_a_failed_stop_gives_the_daemon_back(monkeypatch, capsys) -> None:
    calls = _off_env(monkeypatch, [])

    def boom(wait_unit):
        raise OSError("QMP gone")

    monkeypatch.setattr(qemu, "stop", boom)
    assert cli.main(["off"]) == 1
    assert calls == ["ask", "retire", "resume"]  # presentation restored, VM still up
    assert "QMP gone" in capsys.readouterr().err


def test_off_asks_windows_then_pauses_then_stops(monkeypatch) -> None:
    calls = _off_env(monkeypatch, [])
    assert cli.main(["off"]) == 0
    assert calls == ["ask", "retire", "stop wait_unit=True"]


def test_off_keeps_the_vm_while_windows_stay_open(monkeypatch, capsys) -> None:
    left = [
        {"pid": 7, "app": None, "title": "Notepad", "class": "Notepad", "kind": "Dialog"},
        {"pid": 7, "app": None, "title": "Notepad", "class": "Notepad", "kind": "Toplevel"},
        {"pid": 9, "app": "notator", "title": "x", "class": "Qt", "kind": "Dialog"},
    ]
    calls = _off_env(monkeypatch, left)
    assert cli.main(["off"]) == cli.OFF_REFUSED
    assert calls == ["ask", "toast"]  # no pause, no powerdown
    assert capsys.readouterr().err == (
        "off: Windows has unsaved work in Notepad, notator; answer the dialogs or use nap-vm off --force\n"
    )


def test_off_force_skips_the_asking(monkeypatch) -> None:
    calls = _off_env(
        monkeypatch, [{"pid": 7, "app": None, "title": "Notepad", "class": "N", "kind": "Dialog"}]
    )
    assert cli.main(["off", "--force"]) == 0
    assert calls == ["retire", "stop wait_unit=True"]


def test_vm_resume_conts_then_resyncs_the_clock(monkeypatch) -> None:
    from nap_vm import daemon

    calls: list[str] = []
    monkeypatch.setattr(qemu, "resume", lambda: calls.append("cont"))
    monkeypatch.setattr(daemon, "wake", lambda: calls.append("wake"))
    assert cli.main(["vm", "resume"]) == 0
    assert calls == ["cont", "wake"]


def test_bundle_dir_honours_the_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nap_vm.paths import bundle_dir

    (tmp_path / "guest").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("NAP_VM_BUNDLE_DIR", str(tmp_path))
    assert bundle_dir() == tmp_path


def test_deploy_waits_for_the_new_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nap_vm import daemon
    from nap_vm.guest import deploy

    exe = tmp_path / "agent.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(deploy, "agent_exe", lambda: exe)
    monkeypatch.setattr(deploy, "stale", lambda exe, repo: False)
    for name in ("ensure_running", "resume", "wait_link"):
        monkeypatch.setattr(daemon, name, lambda *a, **k: None)
    digest = __import__("hashlib").sha256(b"MZ").hexdigest()
    monkeypatch.setattr(daemon, "exec", lambda *a, **k: daemon.ExecResult(0, digest, ""))
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    # The old agent's link is still up right after the exec; only up after down is the new one.
    links = iter(["up", "up", "up", "down", "down", "up"])  # first: the pre-exec link check
    polls = []

    def state():
        polls.append(next(links))
        return {"link": polls[-1], "agent_version": "1"}

    monkeypatch.setattr(daemon, "state", state)
    assert deploy.deploy_agent(Config(), repo=tmp_path) == 0
    assert polls == ["up", "up", "up", "down", "down", "up"]


def _deploy_with_states(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, states: list):
    from nap_vm import daemon
    from nap_vm.guest import deploy

    exe = tmp_path / "agent.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(deploy, "agent_exe", lambda: exe)
    monkeypatch.setattr(deploy, "stale", lambda exe, repo: False)
    for name in ("ensure_running", "resume", "wait_link"):
        monkeypatch.setattr(daemon, name, lambda *a, **k: None)
    digest = __import__("hashlib").sha256(b"MZ").hexdigest()
    monkeypatch.setattr(daemon, "exec", lambda *a, **k: daemon.ExecResult(0, digest, ""))
    clock = iter(x * 0.4 for x in range(1000))
    fake_time = types.SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda s: None)
    monkeypatch.setattr(deploy, "time", fake_time)
    it = iter(states)
    monkeypatch.setattr(daemon, "state", lambda: next(it, states[-1]))
    return deploy.deploy_agent(Config(), repo=tmp_path, wait_seconds=1.0)


def test_deploy_reports_a_protocol_mismatch_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = {"link": "down", "proto": 10, "link_error": "agent speaks protocol 9, nap-vmd 10"}
    up = {"link": "up", "proto": 10}
    assert _deploy_with_states(tmp_path, monkeypatch, [up, up, refused]) == 1
    assert "PROTOCOL MISMATCH: agent speaks protocol 9, nap-vmd 10" in capsys.readouterr().out


def test_deploy_flags_a_daemon_without_the_protocol_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    up, down = {"link": "up"}, {"link": "down"}
    assert _deploy_with_states(tmp_path, monkeypatch, [up, up, down]) == 1
    assert "stale" in capsys.readouterr().out


def test_deploy_refuses_without_an_agent_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _deploy_with_states(tmp_path, monkeypatch, [{"link": "down"}]) == 1
    assert "start the VM first" in capsys.readouterr().out
