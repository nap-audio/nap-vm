# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import os
from types import SimpleNamespace

from nap_vm.apps import AppInfo
from nap_vm.omarchy.state import set_menu_placement
from nap_vm.omarchy.status import collect_state


def _app(name: str, full_name: str = "", exe: str = r"C:\x.exe") -> AppInfo:
    return AppInfo(name=name, full_name=full_name or name.title(), executable=exe, hidden=False)


def test_collect_state_full_document_is_json_and_secret_free() -> None:
    set_menu_placement("apps")
    probed: list[list[str]] = []

    def probe(names: list[str]) -> dict:
        probed.append(names)
        return {
            "vcpus": 4,
            "cpu_pct": 12.5,
            "ram_used_mb": 27000,  # Windows counts the balloon's 24 GiB as in use
            "procs": {
                "name": "Notepad",
                "pid": 7,
                "cpu_pct": 1.5,
                "ram_mb": 20,
            },  # one: a bare object
        }

    state = collect_state(
        apps=[_app("notepad", exe=r"C:\Windows\notepad.exe"), _app("paint")],
        vm_state=lambda: "running",
        vm_memory=lambda: (32768, 8192),
        daemon_state=lambda: {
            "link": "up",
            "agent_version": "0.1.0",
            "windows": [
                {
                    "hwnd": 1,
                    "title": "Untitled - Notepad",
                    "kind": "Toplevel",
                    "app": None,
                    "pid": 7,
                },
                {"hwnd": 2, "title": "Notepad", "kind": "Popup", "app": None, "pid": 7},
            ],
        },
        guest_probe=probe,
        qemu_pid=os.getpid,
    )
    json.dumps(state)
    assert probed == [["notepad", "x"]]
    assert state["vm"] == {"running": True, "paused": False}
    assert state["agent"] == {"ok": True, "version": "0.1.0"}
    assert state["session"] == {"presenters": 1}
    assert state["errors"] == []
    presented = [a for a in state["apps"] if a["presented"]]
    assert [a["slug"] for a in presented] == ["notepad"]
    assert state["procs"] == [{
        "slug": "notepad", "name": "Notepad", "ram_gb": 0, "keep_awake": False,
        "cpu_pct": 1.5, "ram_mb": 20, "windows": 1,
        "processes": [{"name": "Notepad", "pid": 7, "cpu_pct": 1.5, "ram_mb": 20, "windows": 1}],
    }]  # fmt: skip
    assert state["apps_known"] == []
    res = state["resources"]
    assert (res["cpu_pct"], res["vcpus"], res["host_cores"]) == (12.5, 4, os.cpu_count())
    assert (res["ram_max_mb"], res["ram_gets_mb"], res["balloon_mb"]) == (32768, 8192, 24576)
    assert res["ram_uses_mb"] == 27000 - 24576
    assert res["qemu_rss_mb"] > 0 and res["qemu_cpu_pct"] >= 0


def test_paused_vm_and_quick_state_skip_the_guest_probe() -> None:
    def probe(names: list[str]) -> dict:
        raise AssertionError("an exec would resume the VM")

    daemon = {"link": "up", "windows": []}
    for vm, live in (("paused", True), ("running", False)):
        state = collect_state(
            apps=[], vm_state=lambda vm=vm: vm, vm_memory=lambda: (8192, 8192),
            daemon_state=lambda: daemon, live=live, guest_probe=probe, qemu_pid=lambda: None,
        )  # fmt: skip
        assert state["procs"] == [] and state["resources"]["cpu_pct"] is None


def test_profiles_ride_on_running_groups_and_apps_known_lists_every_profile() -> None:
    ag = AppInfo(name="ag", full_name="AudioGridderServer", executable=r"C:\AG\AudioGridderServer.exe",
                 ram_gb=16, keep_awake=True)  # fmt: skip
    notator = AppInfo(
        name="notator", full_name="Notator 5", executable=r"C:\Notator.exe", ram_gb=24
    )
    apps = [notator, ag, _app("paint")]  # paint: no profile, never listed
    guest = {"procs": [{"name": "AudioGridderServer", "pid": 9, "cpu_pct": 1, "ram_mb": 300}]}
    kwargs = {
        "apps": apps, "vm_state": lambda: "running", "vm_memory": lambda: (32768, 16384),
        "daemon_state": lambda: {"link": "up", "windows": []},
        "guest_probe": lambda names: guest, "qemu_pid": lambda: None,
    }  # fmt: skip
    state = collect_state(**kwargs)
    group = state["procs"][0]
    assert (group["slug"], group["ram_gb"], group["keep_awake"]) == ("ag", 16, True)
    # Running or not: the panel's fast poll has no probe, so it sorts them out itself.
    profiled = [
        {"slug": "ag", "name": "AudioGridderServer", "ram_gb": 16, "keep_awake": True},
        {"slug": "notator", "name": "Notator 5", "ram_gb": 24, "keep_awake": False},
    ]
    assert state["apps_known"] == profiled
    assert collect_state(**kwargs, live=False)["apps_known"] == profiled


def test_procs_match_by_exe_stem_and_group_per_app() -> None:
    from nap_vm.omarchy.status import match_procs, proc_names

    ag = _app(
        "audiogridderserver", "AudioGridderServer", r"C:\Program Files\AG\AudioGridderServer.exe"
    )
    ua = _app(
        "example-vendor-hardware-and-application-manager",
        "Example Vendor Hardware and Application Manager",  # the exe's FileDescription
        r"C:\Program Files\Vendor Connect\Vendor Connect.exe",
    )
    shell = _app("file-explorer", exe=r"C:\WINDOWS\explorer.exe")
    store = AppInfo(
        name="settings", full_name="Settings", executable=r"C:\Windows\Imm", launch_uri="x!y"
    )
    names = proc_names([ag, ua, shell, store])
    assert set(names) == {"audiogridderserver", "vendor connect"}  # no shell, no packaged app
    guest = [
        {"name": "AudioGridderServer", "pid": 9, "cpu_pct": 3, "ram_mb": 300},
        {"name": "Vendor Connect", "pid": 4620, "cpu_pct": 0.1, "ram_mb": 57},
        {"name": "Vendor Connect", "pid": 7332, "cpu_pct": 0.2, "ram_mb": 56},
        {"name": "Vendor Connect", "pid": 7708, "cpu_pct": 1.5, "ram_mb": 239},
        {"name": "Vendor Connect", "pid": 8116, "cpu_pct": 0, "ram_mb": 38},
        {"name": "svchost", "pid": 4, "cpu_pct": 1, "ram_mb": 10},
        {"name": "svchost", "pid": 5, "cpu_pct": 1, "ram_mb": 12},
    ]
    groups = match_procs(guest, names, [{"pid": 7708}, {"pid": 7708}, {"pid": 5}])
    summary = [
        (g["slug"], g["name"], g["cpu_pct"], g["ram_mb"], g["windows"], [p["pid"] for p in g["processes"]])
        for g in groups
    ]  # fmt: skip
    assert summary == [
        ("example-vendor-hardware-and-application-manager", "Vendor Connect", 1.8, 390, 2,
         [7708, 4620, 7332, 8116]),
        ("audiogridderserver", "AudioGridderServer", 3.0, 300, 0, [9]),
        ("", "svchost", 2.0, 22, 1, [5, 4]),  # unknown exe: grouped by process name
    ]  # fmt: skip
    assert groups[1]["processes"] == [
        {"name": "AudioGridderServer", "pid": 9, "cpu_pct": 3.0, "ram_mb": 300, "windows": 0}
    ]


def test_collect_state_degrades_when_vm_and_daemon_fail() -> None:
    def boom() -> str:
        raise OSError("qmp gone")

    state = collect_state(apps=[], vm_state=boom, daemon_state=lambda: None)
    assert state["vm"]["running"] is False
    assert state["agent"]["ok"] is False
    assert state["session"]["presenters"] == 0
    assert any("VM state probe failed" in e for e in state["errors"])
    assert any("nap-vmd is not running" in e for e in state["errors"])


def test_collect_state_prefers_launch_target_over_title() -> None:
    from nap_vm.omarchy.status import _daemon_slugs

    notepad = SimpleNamespace(name="np", full_name="Notepad", launch_uri="", executable="C:\\n.exe")
    plus = SimpleNamespace(name="npp", full_name="Notepad++", launch_uri="", executable="C:\\p.exe")
    windows = [{"title": "Notepad++", "app": "C:\\p.exe", "kind": "Toplevel"}]
    assert _daemon_slugs(windows, [notepad, plus]) == {"npp"}


def test_collect_state_reports_app_catalog_failure(monkeypatch) -> None:
    import nap_vm.omarchy.status as status

    monkeypatch.setattr(
        status, "_default_apps", lambda: (_ for _ in ()).throw(RuntimeError("no cache"))
    )
    state = collect_state(vm_state=lambda: "off", daemon_state=lambda: None)
    assert state["apps"] == []
    assert any("app catalog unavailable" in e for e in state["errors"])
