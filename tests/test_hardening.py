# SPDX-License-Identifier: MIT
"""Behaviour of the fixes from the 2026-10-17 review: config coercion, request limits, deploy, usb, overlays."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from nap_vm import daemon
from nap_vm.config import Config


def test_config_bad_values_warn_and_keep_defaults(caplog) -> None:
    Config.path().parent.mkdir(parents=True, exist_ok=True)
    Config.path().write_text(
        '[vm]\ncores = "x"\ntpm = "true"\nextra_hostfwd = "tcp:1:2"\naudio = "virtio"\nram_gb = "16"\n'
        '[display]\nwidth = "a"\n'
    )
    cfg = Config.load()
    assert (cfg.vm.cores, cfg.vm.tpm, cfg.vm.extra_hostfwd) == (4, False, [])
    assert cfg.vm.audio == "hda" and cfg.vm.ram_gb == 16  # a numeric string still fits
    assert cfg.display.width == 0
    assert "config VMConfig.cores" in caplog.text


def test_ps_literal_doubles_every_quote_powershell_knows() -> None:
    assert daemon.ps_literal("Bob\u2019s") == "'Bob\u2019\u2019s'"
    assert daemon.ps_literal("it's") == "'it''s'"


def test_request_refuses_a_line_the_daemon_would_drop() -> None:
    with pytest.raises(daemon.DaemonError, match="MiB"):
        daemon.request({"cmd": "exec", "script": "x" * daemon.MAX_LINE})


def test_link_error_names_the_protocol() -> None:
    assert daemon.link_error({"link": "up"}) == ""
    assert (
        daemon.link_error({"link_error": "agent speaks 9", "proto": 11})
        == "agent speaks 9 (nap-vmd speaks protocol 11)"
    )


def test_status_surfaces_a_link_error() -> None:
    from nap_vm.omarchy.status import collect_state

    state = collect_state(
        apps=[],
        live=False,
        vm_state=lambda: "running",
        daemon_state=lambda: {
            "link": "down",
            "link_error": "agent speaks protocol 9, nap-vmd 11",
            "windows": [],
        },
    )
    assert state["agent"]["ok"] is False
    assert state["agent"]["link_error"].startswith("agent speaks protocol 9")
    assert any("agent speaks protocol 9" in e for e in state["errors"])
    assert state["vm"] == {"running": True, "paused": False}


def test_deploy_rebuilds_a_stale_exe_and_prints_its_sha(tmp_path, monkeypatch, capsys) -> None:
    from nap_vm.guest import deploy

    exe = tmp_path / "agent.exe"
    exe.write_bytes(b"MZ")
    src = tmp_path / "crates" / "nap-vm-agent" / "src"
    src.mkdir(parents=True)
    (src / "main.rs").write_text("fn main() {}")
    old = time.time() - 3600
    os.utime(exe, (old, old))
    assert deploy.stale(exe, tmp_path)
    os.utime(src / "main.rs", (old - 60, old - 60))
    assert not deploy.stale(exe, tmp_path)

    os.utime(src / "main.rs")  # edited after the build
    built: list[Path] = []
    monkeypatch.setattr(deploy, "AGENT_EXE", exe.relative_to(tmp_path))
    monkeypatch.setattr(deploy, "build_agent", lambda repo: built.append(repo) or exe)
    monkeypatch.setattr(
        daemon, "ensure_running", lambda **k: (_ for _ in ()).throw(daemon.DaemonError("stop here"))
    )
    assert deploy.deploy_agent(Config(), repo=tmp_path) == 1
    assert built == [tmp_path]
    assert "agent exe " in capsys.readouterr().out


def test_a_user_show_survives_the_next_discovery_sweep(tmp_path) -> None:
    from nap_vm.guest.discovery import DiscoveredApp, persist_discovered

    def sweep() -> None:
        persist_discovered(
            [
                DiscoveredApp(
                    name="microsoft-store-server", full_name="Store", executable="C:\\s.exe"
                )
            ],
            target_dir=tmp_path,
            add_essentials=False,
        )

    app_toml = tmp_path / "microsoft-store-server" / "app.toml"
    sweep()
    assert "hidden = true" in app_toml.read_text()  # the denylist hides it
    app_toml.write_text(
        app_toml.read_text().replace("hidden = true", "hidden = false")
    )  # the user shows it
    sweep()
    sweep()
    assert "hidden = false" in app_toml.read_text()


def test_send_refuses_a_backslash_in_the_name() -> None:
    from nap_vm import transfer

    transfer.check_name("a.exe")
    with pytest.raises(transfer.TransferError, match="does not allow"):
        transfer.check_name("a\\b.exe")


def test_plugin_install_restarts_the_shell_only_for_a_new_link(tmp_path) -> None:
    from nap_vm.omarchy.plugin import install_plugin

    source = tmp_path / "plugin"
    source.mkdir()
    link = tmp_path / "plugins" / "p"
    ran: list[list[str]] = []

    def run(cmd, **kw):
        ran.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    assert install_plugin(source=source, link=link, run=run)["shell_restarted"] is True
    ran.clear()
    again = install_plugin(source=source, link=link, run=run)
    assert "shell_restarted" not in again and ["omarchy-restart-shell"] not in ran


def test_visibility_all_refreshes_the_icon_cache_once(monkeypatch) -> None:
    from nap_vm import apps
    from nap_vm.desktop import entries, icons

    for slug in ("a", "b", "c"):
        d = apps.user_apps_dir() / slug
        d.mkdir(parents=True)
        (d / "app.toml").write_text(f'name = "{slug}"\nexecutable = "x.exe"\n')
    refreshed: list[int] = []
    monkeypatch.setattr(icons, "refresh_icon_cache", lambda: refreshed.append(1))
    monkeypatch.setattr(entries, "install_desktop_entry", lambda app, **k: None)
    monkeypatch.setattr(entries, "remove_desktop_entry", lambda name: None)
    from nap_vm import cli_omarchy

    monkeypatch.setattr(cli_omarchy, "_run_sync", lambda: 0)
    assert (
        cli_omarchy._cmd_apps(
            SimpleNamespace(apps_command="visibility", all=True, none=False, show=None, hide=None)
        )
        == 0
    )
    assert refreshed == [1]
    assert json.dumps(sorted(a.name for a in apps.list_available_apps())) == '["a", "b", "c"]'
