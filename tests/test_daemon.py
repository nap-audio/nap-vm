# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import socket
import subprocess
import threading
from types import SimpleNamespace

import pytest

from conftest import short_sock
from nap_vm import daemon
from nap_vm.config import Config
from nap_vm.daemon import ExecResult


@pytest.fixture
def server(monkeypatch, tmp_path):
    """Fake nap-vmd: answers each request line with the next canned reply."""
    path = short_sock("d.sock")
    monkeypatch.setattr(daemon, "socket_path", lambda: path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(4)
    seen: list[dict] = []
    replies: list[dict] = []

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn, conn.makefile("rwb") as f:
                seen.append(json.loads(f.readline()))
                f.write(json.dumps(replies.pop(0)).encode() + b"\n")
                f.flush()

    threading.Thread(target=loop, daemon=True).start()
    yield SimpleNamespace(seen=seen, replies=replies)
    srv.close()


def test_run_framing_and_uwp_target(server):
    server.replies.append({"ok": True, "pid": 7, "hwnd": 9})
    app = SimpleNamespace(name="x", launch_uri="Pkg!App", executable="C:\\x.exe", args='/a "b c"')
    assert daemon.run(app) == {"ok": True, "pid": 7, "hwnd": 9}
    assert server.seen == [
        {
            "cmd": "run",
            "app": "shell:AppsFolder\\Pkg!App",
            "args": ["/a", "b c"],
            "slug": "x",
            "env": {},
        }
    ]


def test_error_reply_raises(server):
    server.replies.append({"ok": False, "error": "boom"})
    with pytest.raises(daemon.DaemonError, match="boom"):
        daemon.close(1)


def test_exec_result(server):
    server.replies.append({"ok": True, "rc": 0, "stdout": "hi", "stderr": ""})
    assert daemon.exec("echo", 5) == ExecResult(rc=0, stdout="hi", stderr="")
    assert server.seen[0] == {"cmd": "exec", "script": "echo", "timeout_s": 5}


def test_apps_show(server, capsys):
    from nap_vm import cli

    server.replies += [
        {"ok": True, "detail": "AudioGridderServer: clicked its tray icon"},
        {"ok": False, "error": "AudioGridderServer is not running"},
    ]
    assert cli.main(["apps", "show", "audiogridder"]) == 0
    assert capsys.readouterr().out == "AudioGridderServer: clicked its tray icon\n"
    assert cli.main(["apps", "show", "audiogridder"]) == 1
    assert "apps show: AudioGridderServer is not running" in capsys.readouterr().err
    assert server.seen == [{"cmd": "show", "slug": "audiogridder"}] * 2


def test_state_none_without_socket():
    assert daemon.state() is None
    daemon.quit()  # no-op when not running


def test_unknown_app_unchanged(monkeypatch, capsys):
    from nap_vm import cli

    monkeypatch.setattr("nap_vm.apps.find_app", lambda name: None)
    assert cli.main(["open", "nope"]) == 1
    assert "Unknown app: nope" in capsys.readouterr().err


@pytest.fixture
def run_env(monkeypatch):
    """`nap-vm run a` with the VM, the daemon and notify-send faked."""
    from nap_vm.vm import launcher, qemu

    app = SimpleNamespace(
        name="a",
        full_name="A",
        launch_uri="",
        executable="a.exe",
        args="",
        cores=0,
        keep_awake=False,
    )
    env = SimpleNamespace(calls=[], toasts=[], vm="off", app=app)
    monkeypatch.setattr("nap_vm.apps.find_app", lambda name: app)
    monkeypatch.setattr(Config, "load", classmethod(lambda cls: Config()))
    monkeypatch.setattr(qemu, "state", lambda: env.vm)
    monkeypatch.setattr(
        launcher, "start", lambda cfg, timeout: env.calls.append(("start", timeout))
    )
    monkeypatch.setattr(daemon, "run", lambda a: env.calls.append(("run", a.name)))
    env.running = False
    monkeypatch.setattr(daemon, "already_running", lambda a: env.running)

    def toast(title, body, urgency="normal", replace_id=0, **k):
        env.toasts.append((title, replace_id))
        return 7

    monkeypatch.setattr("nap_vm.desktop.notify.send_notification", toast)
    return env


def test_run_boots_a_stopped_vm_with_progress_toast(run_env):
    from nap_vm import cli

    assert cli.main(["open", "a"]) == 0
    assert run_env.calls == [("start", 90), ("run", "a")]
    assert run_env.toasts == [("Starting Windows…", 0), ("Opening A", 7)]


def test_run_on_a_running_or_paused_vm_shows_no_toast(run_env):
    from nap_vm import cli

    for vm in ("running", "paused"):
        run_env.vm = vm
        assert cli.main(["open", "a"]) == 0
    assert run_env.calls == [("start", 90), ("run", "a")] * 2
    assert run_env.toasts == []


def test_run_skips_an_already_running_server(run_env, capsys):
    from nap_vm import cli

    run_env.vm, run_env.running = "running", True
    assert cli.main(["open", "a"]) == 0
    assert run_env.calls == [("start", 90)]
    assert "A is already running" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("keep_awake", "uri", "stdout", "want", "asked"),
    [
        (True, "", "yes\r\n", True, True),
        (True, "", "", False, True),
        (False, "", "yes", False, False),  # normal apps may run twice
        (True, "Pkg!App", "yes", False, False),  # packaged: no process name
    ],
)
def test_already_running(monkeypatch, keep_awake, uri, stdout, want, asked):
    scripts = []

    def fake_exec(script, timeout_s=60):
        scripts.append(script)
        return ExecResult(0, stdout, "")

    monkeypatch.setattr(daemon, "exec", fake_exec)
    app = SimpleNamespace(
        executable="C:\\AG\\AudioGridderServer.exe", launch_uri=uri, keep_awake=keep_awake
    )
    assert daemon.already_running(app) is want
    assert bool(scripts) is asked
    if asked:
        assert "Get-Process -Name 'AudioGridderServer'" in scripts[0]


def test_apps_set_writes_an_overlay_that_follows_discovery(capsys):
    import shutil
    import tomllib

    from nap_vm import cli
    from nap_vm.apps import discovered_apps_dir, find_app, list_available_apps, user_apps_dir

    src = discovered_apps_dir() / "notepad"
    src.mkdir(parents=True)
    (src / "app.toml").write_text(
        'name = "notepad"\nexecutable = "C:\\\\Windows\\\\notepad.exe"\nsource = "discovered"\n'
    )
    assert cli.main(["apps", "set", "notepad", "ram_gb=16", "keep_awake=true"]) == 0
    assert "notepad: ram_gb=16 keep_awake=true cores=0" in capsys.readouterr().out
    data = tomllib.loads((user_apps_dir() / "notepad" / "app.toml").read_text())
    assert (data["ram_gb"], data["keep_awake"], "executable" in data) == (16, True, False)
    assert "ram_gb" not in (src / "app.toml").read_text()
    assert cli.main(["apps", "set", "notepad", "ram_gb=4"]) == 0  # edits the overlay
    app = find_app("notepad")
    assert (app.ram_gb, app.keep_awake, app.executable) == (4, True, "C:\\Windows\\notepad.exe")
    # a later discovery moves the exe: the profile stays, the new path arrives
    (src / "app.toml").write_text(
        'name = "notepad"\nexecutable = "D:\\\\n.exe"\nsource = "discovered"\n'
    )
    assert find_app("notepad").executable == "D:\\n.exe"
    assert find_app("notepad").ram_gb == 4
    shutil.rmtree(src)  # the app was uninstalled in the guest: no ghost entry
    assert list_available_apps() == []
    assert cli.main(["apps", "set", "notepad", "ram=4"]) == 2
    assert cli.main(["apps", "set", "notepad", "keep_awake=maybe"]) == 2
    assert cli.main(["apps", "set", "nope", "ram_gb=4"]) == 1


def test_hand_edited_app_toml_never_breaks_the_list(tmp_path):
    from nap_vm.apps import _env, list_available_apps, user_apps_dir

    bad = user_apps_dir() / "bad"
    bad.mkdir(parents=True)
    (bad / "app.toml").write_text('name = 5\nexecutable = "x.exe"\n')
    ok = user_apps_dir() / "ok"
    ok.mkdir()
    (ok / "app.toml").write_text('name = "ok"\nexecutable = "x.exe"\nenv = \'{"A": {"x": 1}}\'\n')
    assert [(a.name, a.env) for a in list_available_apps()] == [("ok", {})]
    assert _env('{"A": 1}') == {"A": "1"}


def test_apps_set_rejects_a_nested_env(capsys):
    from nap_vm import cli
    from nap_vm.apps import discovered_apps_dir

    src = discovered_apps_dir() / "a"
    src.mkdir(parents=True)
    (src / "app.toml").write_text('name = "a"\nexecutable = "a.exe"\n')
    assert cli.main(["apps", "set", "a", 'env={"A": {"x": 1}}']) == 2


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Windows did not get ready within 90 s"),
        # `systemctl --user start` refusing the unit: a menu launch has no terminal for a traceback.
        subprocess.CalledProcessError(1, ["systemctl", "--user", "start", "nap-vm.service"]),
    ],
)
def test_run_failure_replaces_the_progress_toast(run_env, monkeypatch, capsys, error):
    from nap_vm import cli
    from nap_vm.vm import launcher

    def boom(cfg, timeout):
        raise error

    monkeypatch.setattr(launcher, "start", boom)
    assert cli.main(["open", "a"]) == 1
    assert "open failed" in capsys.readouterr().err
    assert run_env.toasts == [("Starting Windows…", 0), ("nap-vm Error", 7)]


def test_install_daemon_skips_without_cargo(tmp_path):
    from nap_vm.omarchy.setup import install_daemon

    assert "cargo not found" in install_daemon(which=lambda n: None)


def test_pause_resume_noop_without_daemon():
    daemon.pause()
    daemon.resume()


def test_pause_resume_wake_framing(server):
    server.replies += [{"ok": True}, {"ok": True}, {"ok": True}]
    daemon.pause()
    daemon.resume()
    daemon.wake()
    assert server.seen == [{"cmd": "pause"}, {"cmd": "resume"}, {"cmd": "wake"}]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('--profile-directory="Profile 1"', ["--profile-directory=Profile 1"]),
        ('/select,"C:\\a b\\x.txt"', ["/select,C:\\a b\\x.txt"]),
        ('/a "b c" d', ["/a", "b c", "d"]),
        ('"unbalanced arg', ["unbalanced arg"]),
        ('a\\\\"b c"', ["a\\b c"]),
        ('a\\"b', ['a"b']),
        ("", []),
    ],
)
def test_split_args(text, expected):
    assert daemon.split_args(text) == expected


def test_ensure_running_waits_for_link(monkeypatch):
    states = iter([{"link": "down"}, {"link": "down"}, {"link": "up"}])
    monkeypatch.setattr(daemon, "state", lambda: next(states))
    monkeypatch.setattr(daemon.time, "sleep", lambda s: None)
    daemon.ensure_running()
    assert list(states) == []


def test_ensure_running_skips_link_wait_when_paused(monkeypatch):
    monkeypatch.setattr(daemon, "state", lambda: {"link": "down", "paused": True})
    daemon.ensure_running()


def test_ensure_running_link_false_does_not_wait(monkeypatch):
    monkeypatch.setattr(daemon, "state", lambda: {"link": "down"})
    monkeypatch.setattr(daemon, "wait_link", lambda *a: pytest.fail("waited"))
    daemon.ensure_running(link=False)


def test_discovery_execs_through_the_daemon(monkeypatch):
    from nap_vm.guest import discovery

    monkeypatch.setattr(daemon, "ensure_running", lambda **k: None)
    used: list[str] = []
    monkeypatch.setattr(
        daemon, "exec", lambda script, timeout=60: used.append(script) or ExecResult(1, "", "stop")
    )
    with pytest.raises(discovery.DiscoveryError):
        discovery.discover_apps(Config())
    assert used


def test_display_command_framing(server):
    server.replies.append({"ok": True})
    daemon.display(3200, 2000, 120, 200)
    assert server.seen == [{"cmd": "display", "w": 3200, "h": 2000, "hz": 120, "dpi": 200}]


def _win(hwnd: int, kind: str = "Toplevel") -> dict:
    return {"hwnd": hwnd, "kind": kind, "pid": hwnd, "title": "", "class": "", "app": None}


@pytest.fixture
def closer(monkeypatch):
    """`close_all_windows` against a scripted daemon: ``env.states`` is what `state` answers in turn (the last one repeats)."""
    env = SimpleNamespace(states=[], closed=[], clock=0.0)
    monkeypatch.setattr(
        daemon, "state", lambda: env.states.pop(0) if len(env.states) > 1 else env.states[0]
    )
    monkeypatch.setattr(daemon, "close", lambda hwnd: env.closed.append(hwnd))
    monkeypatch.setattr(daemon.time, "monotonic", lambda: env.clock)
    monkeypatch.setattr(daemon.time, "sleep", lambda s: setattr(env, "clock", env.clock + s))
    return env


def _up(*windows: dict) -> dict:
    return {"link": "up", "paused": False, "windows": list(windows)}


def test_close_all_asks_toplevels_only_and_waits_for_them(closer) -> None:
    closer.states = [
        _up(_win(1), _win(2), _win(3, "OwnedPopup")),
        _up(_win(2)),
        _up(_win(3, "OwnedPopup")),
        _up(),
    ]
    assert daemon.close_all_windows() == []
    assert closer.closed == [1, 2]  # never the popup


def test_close_all_reports_what_stays_after_the_wait(closer) -> None:
    prompt = _win(5, "Dialog")  # "Save changes?": left to the user
    closer.states = [_up(_win(4)), _up(prompt)]
    assert daemon.close_all_windows(wait=15) == [prompt]
    assert closer.clock >= 15 and closer.closed == [4]  # it did wait, and asked once


def test_close_all_has_nothing_to_ask_when_the_daemon_is_paused(closer) -> None:
    closer.states = [{"link": "up", "paused": True, "windows": [_win(1)]}]
    assert daemon.close_all_windows() == []
    assert closer.closed == []


@pytest.mark.parametrize("st", [None, {"link": "down", "paused": False, "windows": [_win(1)]}])
def test_close_all_raises_when_nobody_can_be_asked(closer, st) -> None:
    closer.states = [st]
    with pytest.raises(daemon.DaemonError):  # "could not ask" is not "nothing left"
        daemon.close_all_windows()
    assert closer.closed == []


def test_close_all_raises_when_a_close_fails_or_the_daemon_vanishes(closer, monkeypatch) -> None:
    closer.states = [_up(_win(1)), None]
    with pytest.raises(daemon.DaemonError):  # state gone mid-wait
        daemon.close_all_windows()

    def refused(hwnd):
        raise daemon.DaemonError("close refused")

    monkeypatch.setattr(daemon, "close", refused)
    closer.states = [_up(_win(1))]
    with pytest.raises(daemon.DaemonError, match="close refused"):
        daemon.close_all_windows()
