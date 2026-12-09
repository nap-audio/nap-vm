# SPDX-License-Identifier: MIT
"""Start-menu AppID resolution and executable dedupe (#discovery)."""

from __future__ import annotations

import json

from nap_vm.guest.discovery import (
    _dedupe_by_executable,
    _entry_to_discovered,
    _normalize_exe_path,
    _parse_discovery_output,
    resolve_start_menu_appid,
)

_CALC_APPID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\win32calc.exe"


def test_resolves_known_folder_appid_to_absolute_exe() -> None:
    assert resolve_start_menu_appid(_CALC_APPID) == r"c:\windows\system32\win32calc.exe"


def test_resolver_accepts_lowercase_guid_and_absolute_path() -> None:
    assert (
        resolve_start_menu_appid(r"{1ac14e77-02e7-4e5d-b744-2eb1ae5198b7}\win32calc.exe")
        == r"c:\windows\system32\win32calc.exe"
    )
    assert resolve_start_menu_appid(r"C:\Tools\thing.exe") == r"C:\Tools\thing.exe"


def test_resolver_rejects_aumids_unknown_guids_and_non_exes() -> None:
    assert resolve_start_menu_appid("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App") == ""
    assert resolve_start_menu_appid("{00000000-0000-0000-0000-000000000000}\\x.exe") == ""
    assert resolve_start_menu_appid("Calculator") == ""
    assert resolve_start_menu_appid(_CALC_APPID.replace(".exe", ".dll")) == ""
    assert resolve_start_menu_appid("") == ""


def test_normalize_expands_guid_and_lowercases() -> None:
    assert _normalize_exe_path(_CALC_APPID) == _normalize_exe_path(
        r"C:\WINDOWS\system32\win32calc.exe"
    )
    assert _normalize_exe_path(r"%SystemRoot%/System32/win32calc.exe") == _normalize_exe_path(
        _CALC_APPID
    )


def test_appid_entry_becomes_a_win32_app_launched_directly() -> None:
    app = _entry_to_discovered(
        {"name": "Calculator", "path": _CALC_APPID, "source": "uwp", "launch_uri": _CALC_APPID}
    )
    assert app is not None
    assert app.source == "win32"
    assert app.launch_uri == ""  # never explorer.exe shell:AppsFolder
    assert app.executable == r"c:\windows\system32\win32calc.exe"
    assert app.from_start_appid is True


def test_real_aumid_still_launches_through_the_shell() -> None:
    app = _entry_to_discovered(
        {
            "name": "Settings",
            "path": r"C:\Program Files\WindowsApps\settings",
            "source": "uwp",
            "launch_uri": "windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel",
        }
    )
    assert app is not None
    assert app.source == "uwp"
    assert app.launch_uri.startswith("windows.immersivecontrolpanel_")
    assert app.from_start_appid is False


def test_dedupe_merges_same_exe_and_keeps_the_start_menu_name() -> None:
    payload = [
        # Start-menu AppID entry (what Windows itself shows for Calculator).
        {
            "name": "Calculator",
            "path": _CALC_APPID,
            "source": "uwp",
            "launch_uri": _CALC_APPID,
        },
        # The .lnk-derived twin, with the icon.
        {
            "name": "Windows Calculator",
            "path": r"C:\WINDOWS\system32\win32calc.exe",
            "source": "win32",
        },
    ]
    apps, _ = _parse_discovery_output(json.dumps(payload))
    assert [a.name for a in apps] == ["calculator"]
    merged = apps[0]
    assert merged.full_name == "Calculator"
    assert merged.source == "win32"
    assert merged.executable == r"c:\windows\system32\win32calc.exe"


def test_dedupe_prefers_the_icon_bearing_twin_bytes() -> None:
    a = _entry_to_discovered(
        {"name": "Calculator", "path": _CALC_APPID, "source": "uwp", "launch_uri": _CALC_APPID}
    )
    b = _entry_to_discovered(
        {
            "name": "Windows Calculator",
            "path": r"C:\WINDOWS\system32\win32calc.exe",
            "source": "win32",
            "icon_b64": "aGVsbG8=",
        }
    )
    assert a is not None and b is not None
    merged = _dedupe_by_executable([a, b])
    assert len(merged) == 1
    assert merged[0].icon_bytes == b"hello"


def test_dedupe_leaves_distinct_executables_and_pathless_entries_alone() -> None:
    payload = [
        {"name": "Notepad", "path": r"C:\Windows\notepad.exe"},
        {"name": "Calculator", "path": _CALC_APPID, "source": "uwp", "launch_uri": _CALC_APPID},
        {
            "name": "Settings",
            "path": r"C:\Program Files\WindowsApps\settings",
            "source": "uwp",
            "launch_uri": "x!y",
        },
    ]
    apps, _ = _parse_discovery_output(json.dumps(payload))
    assert sorted(a.name for a in apps) == ["calculator", "notepad", "settings"]


def test_uninstallers_are_dropped_by_target_and_products_named_license_kept() -> None:
    def kept(name: str, path: str, args: str = "") -> bool:
        return _entry_to_discovered({"name": name, "path": path, "args": args}) is not None

    pf = r"C:\Program Files (x86)"
    assert kept("iLok License Manager", pf + r"\iLok License Manager\iLok License Manager.exe")
    assert kept("Revo Uninstaller", pf + r"\VS Revo Group\Revo Uninstaller\RevoUnin.exe")
    assert not kept("Foo", pf + r"\Foo\unins000.exe")
    assert not kept("Foo", pf + r"\Foo\Uninstaller.exe")
    assert not kept("Foo", pf + r"\Foo\uninstall.exe")
    assert not kept("Foo", r"C:\Windows\System32\MsiExec.exe", "/X{1234-ABCD}")
    assert not kept("Foo", r"C:\Windows\System32\msiexec.exe", "/uninstall {1234}")
    assert kept("Foo", r"C:\Windows\System32\msiexec.exe", "/i {1234}")


def test_app_url_schemes_keep_only_apps_own_schemes() -> None:
    def s(scheme: str, exe: str) -> dict[str, str]:
        return {"scheme": scheme, "command": f'"{exe}" "%1"', "exe": exe}

    sam = r"C:\Program Files\ExampleVendor\Activation Manager\ExampleActivationManager.exe"
    edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    guest = [
        s("net-example-activation-manager", sam),
        s("uaconnect", r"C:\Program Files\Vendor Connect\Vendor Connect.exe"),
        s("https", edge),
        s("ms-msdt", r"C:\WINDOWS\system32\msdt.exe"),
        s("windowsdefender", r"C:\Program Files\x\a.exe"),
        s("calculator", r"C:\Windows\System32\win32calc.exe"),
        s("NapVmURL", r"C:\OEM\nap-vm-agent.exe"),
        s("MMS", r"C:\Program Files (x86)\Windows Media Player\wmplayer.exe"),
        s("IE.HTTP", r"C:\Program Files\Internet Explorer\iexplore.exe"),
        s("bad scheme", sam),
    ]
    payload = [{"name": "Notepad", "path": r"C:\Windows\notepad.exe"}, {"_schemes": guest}]
    apps, schemes = _parse_discovery_output(json.dumps(payload))
    assert [a.name for a in apps] == ["notepad"]
    assert schemes == ["net-example-activation-manager", "uaconnect"]
