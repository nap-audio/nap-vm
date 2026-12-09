# SPDX-License-Identifier: MIT
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from nap_vm.config import Config
from nap_vm.vm import install, qemu


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real QMP socket or runtime dir."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(install, "press_return", lambda *a, **k: None)


KEY = "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE"


def test_autounattend_wellformed_with_key() -> None:
    xml = install.autounattend(KEY, "pw<&>", "Windows 11 Pro & <Co>")
    ET.fromstring(xml)  # escaping holds
    assert KEY in xml and "Windows 11 Pro &amp; &lt;Co&gt;" in xml
    assert "D:\\nap_vm\\drivers\\vioscsi" in xml and "firstlogon.ps1" in xml


def test_no_key_means_no_product_key_element() -> None:
    xml = install.autounattend(None, "p", "Windows 11 Home")
    ET.fromstring(xml)
    assert "<ProductKey>" not in xml


def test_key_comes_only_from_the_configured_file(tmp_path: Path) -> None:
    cfg = Config()
    assert install.read_key(cfg) is None
    (tmp_path / "key").write_text(f"  {KEY}\n")
    cfg.vm.product_key_file = str(tmp_path / "key")
    assert install.read_key(cfg) == KEY
    cfg.vm.product_key_file = "key"
    with pytest.raises(RuntimeError, match="absolute"):
        install.read_key(cfg)


def test_edition_is_never_assumed() -> None:
    names = ["Windows 11 Home", "Windows 11 Pro"]
    assert install.choose_edition(["Windows 11 Pro"], "") == "Windows 11 Pro"
    assert install.choose_edition(names, "Windows 11 Pro") == "Windows 11 Pro"
    with pytest.raises(RuntimeError, match="set \\[vm\\] image"):
        install.choose_edition(names, "")  # several, nobody to ask
    with pytest.raises(RuntimeError, match="not in this ISO"):
        install.choose_edition(names, "Windows 11 Education")
    assert install.choose_edition(names, "", ask=lambda prompt: "2") == "Windows 11 Pro"
    with pytest.raises(RuntimeError, match="no edition picked"):
        install.choose_edition(names, "", ask=lambda prompt: "9")


def test_no_tpm_requirement_and_labconfig_only_with_flag() -> None:
    plain = install.autounattend(KEY, "p", "n")
    assert "LabConfig" not in plain and "swtpm" not in plain
    flagged = install.autounattend(KEY, "p", "n", bypass_checks=True)
    ET.fromstring(flagged)
    assert all(v in flagged for v in ("BypassTPMCheck", "BypassSecureBootCheck", "BypassRAMCheck"))
    # The compat check runs while Setup parses DiskConfiguration/ImageInstall:
    # the LabConfig writes must come first (verified live on a Windows 11 ISO).
    assert flagged.index("RunSynchronous") < flagged.index("<DiskConfiguration>")


def test_firstlogon_script_policy_and_syntax() -> None:
    script = Path(__file__).resolve().parents[1] / "guest" / "oem" / "vm-firstlogon.ps1"
    text = script.read_text()
    assert "ToastEnabled" not in text and "DisableAntiSpyware" not in text
    assert '& "$PSScriptRoot\\install-agent.ps1"' in text
    assert text.rstrip().splitlines()[-2:] == ["Stop-Transcript | Out-Null", "Stop-Computer -Force"]


def test_firstlogon_keeps_windows_security_defaults() -> None:
    """Round-2 review: no signer goes into Root, only the pinned one into TrustedPublisher;
    VBS and Defender exclusions only when chosen in [guest]; Defender UI not silenced."""
    text = (Path(__file__).resolve().parents[1] / "guest" / "oem" / "vm-firstlogon.ps1").read_text()
    assert "LocalMachine\\Root" not in text and "Cert:\\LocalMachine\\TrustedPublisher" in text
    assert "$pinned = '66ED6843B0F6DC9B636C6814E53A26983EF32B4E'" in text
    assert "$sig.Status -ne 'Valid'" in text
    vbs = text[text.index("Step 'vbs'") : text.index("Step 'policies'")]
    assert vbs.index("disable-vbs.flag") < vbs.index("EnableVirtualizationBasedSecurity")
    defender = text[text.index("Step 'defender'") : text.index("Step 'power'")]
    assert defender.index("defender-agent-exclusion.flag") < defender.index("Add-MpPreference")
    assert "Set-MpPreference" not in text and "DisableNotifications" not in text
    assert "DisableCatchup" not in text


def test_guest_flags_follow_the_config() -> None:
    cfg = Config()
    assert install.guest_flags(cfg) == []
    cfg.guest.disable_vbs = True
    cfg.guest.defender_agent_exclusion = True
    assert install.guest_flags(cfg) == ["disable-vbs.flag", "defender-agent-exclusion.flag"]


def test_every_download_is_pinned_and_https() -> None:
    from nap_vm import download

    for url, sha in (
        (install.VIRTIO_URL, install.VIRTIO_SHA256),
        (install.IVSHMEM_URL, install.IVSHMEM_SHA256),
        (install.VDD_URL, install.VDD_SHA256),
        (install.WINFSP_URL, install.WINFSP_SHA256),
    ):
        download.check_pin(url, sha)
    assert "stable-virtio" not in install.VIRTIO_URL  # a moving target cannot be pinned


def test_firstlogon_script_parses() -> None:
    import shutil
    import subprocess

    script = Path(__file__).resolve().parents[1] / "guest" / "oem" / "vm-firstlogon.ps1"
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh not installed")
    cmd = f"[scriptblock]::Create((Get-Content -Raw '{script}')) | Out-Null"
    subprocess.run([pwsh, "-NoProfile", "-Command", cmd], check=True)


def test_refuses_existing_data_img(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "key").write_text(KEY)
    (tmp_path / "vm").mkdir()
    (tmp_path / "vm" / "data.img").write_bytes(b"")
    with pytest.raises(RuntimeError, match="data.img") as exc:
        cfg = Config()
        cfg.vm.product_key_file = str(tmp_path / "key")
        install.install(cfg, tmp_path / "w.iso", tmp_path / "vm")
    assert KEY not in str(exc.value)


def test_install_argv_golden(tmp_path: Path) -> None:
    cfg = Config()
    cfg.vm.dir = str(tmp_path)
    (tmp_path / "library.qcow2").write_bytes(b"")  # a configured library disk is still not attached
    cmd = install.install_argv(cfg, Path("/w.iso"), Path("/m.iso"))
    assert cmd[: len(cmd) - 8] == qemu.argv(cfg, install=True)
    text = " ".join(cmd)
    # Nobody runs virtiofsd during the install: QEMU would die on the socket.
    assert "vhost-user-fs" not in text and "id=library" not in text
    assert "vhost-user-fs-pci" in " ".join(qemu.argv(cfg))  # the normal VM does have it
    assert cmd[-8:] == [
        "-drive", "file=/w.iso,media=cdrom,if=none,id=winiso,format=raw,readonly=on",
        "-device", "ide-cd,drive=winiso,bus=ide.0,bootindex=1",
        "-drive", "file=/m.iso,media=cdrom,if=none,id=media,format=raw,readonly=on",
        "-device", "ide-cd,drive=media,bus=ide.1,bootindex=2",
    ]  # fmt: skip


def test_key_schedule_pure() -> None:
    t = install.key_schedule()
    assert t[0] == 0 and t[-1] == 15.0 and len(t) == 31
    assert all(b - a == 0.5 for a, b in zip(t, t[1:], strict=False))


def test_driver_paths_cover_d_to_h() -> None:
    xml = install.autounattend(KEY, "p", "n")
    assert all(f"{c}:\\nap_vm\\drivers\\NetKVM" in xml for c in "DEFGH")


def test_timezone_in_unattend_and_map(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    xml = install.autounattend(None, "p", "n", timezone="W. Europe Standard Time")
    assert "<TimeZone>W. Europe Standard Time</TimeZone>" in xml

    def fake(*a, **k):
        return sp.CompletedProcess(a, 0, stdout="Europe/Berlin\n")

    monkeypatch.setattr(install.subprocess, "run", fake)
    assert install.windows_timezone() == "W. Europe Standard Time"

    def boom(*a, **k):
        raise OSError

    monkeypatch.setattr(install.subprocess, "run", boom)
    assert install.windows_timezone() == "UTC"


def test_refuses_when_vm_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(install.qemu, "state", lambda: "running")
    with pytest.raises(RuntimeError, match="nap-vm off"):
        install.install(Config(), tmp_path / "w.iso", tmp_path / "vm")
    assert not (tmp_path / "vm").exists()


def test_early_qemu_exit_raises_and_does_not_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    iso = tmp_path / "w.iso"
    iso.write_bytes(b"")
    monkeypatch.setattr(install.qemu, "state", lambda: "off")
    monkeypatch.setattr(install.qemu, "_prepare_files", lambda cfg: None)
    monkeypatch.setattr(install, "build_media", lambda *a, **k: tmp_path / "m.iso")
    monkeypatch.setattr(install, "install_argv", lambda *a: ["false"])
    monkeypatch.setattr(install, "press_return", lambda sock, sched, proc: proc.wait())
    monkeypatch.setattr(install.shutil, "copyfile", lambda a, b: Path(b).write_bytes(b""))
    monkeypatch.setattr(install, "editions", lambda iso, tmp: ["Windows 11 Pro"])
    with pytest.raises(RuntimeError, match="install.log.*--retry"):
        install.install(Config(), iso, tmp_path / "vm")
    assert not Config.path().exists()
    from nap_vm import firstrun

    state = firstrun.load(tmp_path / "vm")  # kept, recorded: `install --retry` redoes it
    assert state["phase"] == "preparing" and "data.img" in state["files"]
    assert ((tmp_path / "vm").stat().st_mode & 0o777) == 0o700


def test_launcher_wait_uses_daemon_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from nap_vm import daemon
    from nap_vm.vm import launcher

    states = iter([None, {"link": "down"}, {"link": "up"}])
    monkeypatch.setattr(daemon, "ensure_running", lambda **k: None)
    monkeypatch.setattr(daemon, "resume", lambda: None)
    monkeypatch.setattr(daemon, "state", lambda: next(states))
    monkeypatch.setattr(launcher.qemu, "unit_active", lambda: True)
    monkeypatch.setattr(launcher.time, "sleep", lambda s: None)
    launcher.wait_for_agent(Config(), 30)
    assert next(states, "drained") == "drained"

    monkeypatch.setattr(daemon, "state", lambda: {"link": "down"})
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(launcher.time, "monotonic", lambda: next(clock))
    with pytest.raises(launcher.VmError, match="link"):
        launcher.wait_for_agent(Config(), 5)


def test_wait_for_agent_names_a_protocol_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    from nap_vm import daemon
    from nap_vm.vm import launcher

    refused = {"link": "down", "proto": 11, "link_error": "agent speaks protocol 10, nap-vmd 11"}
    monkeypatch.setattr(daemon, "ensure_running", lambda **k: None)
    monkeypatch.setattr(daemon, "resume", lambda: None)
    monkeypatch.setattr(daemon, "state", lambda: refused)
    monkeypatch.setattr(launcher.qemu, "unit_active", lambda: True)
    with pytest.raises(launcher.VmError, match="agent speaks protocol 10"):
        launcher.wait_for_agent(Config(), 300)  # fails at once, not after 300 s


def test_wait_for_agent_stops_waiting_when_the_unit_died(monkeypatch: pytest.MonkeyPatch) -> None:
    from nap_vm import daemon
    from nap_vm.vm import launcher

    monkeypatch.setattr(daemon, "ensure_running", lambda **k: None)
    monkeypatch.setattr(daemon, "resume", lambda: None)
    monkeypatch.setattr(daemon, "state", lambda: {"link": "down"})
    monkeypatch.setattr(launcher.qemu, "unit_active", lambda: False)
    with pytest.raises(launcher.VmError, match="not running"):
        launcher.wait_for_agent(Config(), 300)


def test_unmapped_timezone_warns(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import subprocess as sp

    monkeypatch.setattr(
        install.subprocess, "run", lambda *a, **k: sp.CompletedProcess(a, 0, stdout="Asia/Tokyo\n")
    )
    assert install.windows_timezone() == "UTC"
    assert "Asia/Tokyo" in capsys.readouterr().err


def test_firstlogon_script_guards_and_steps() -> None:
    text = (Path(__file__).resolve().parents[1] / "guest/oem/vm-firstlogon.ps1").read_text()
    assert "Test-Path -LiteralPath $Path" in text
    assert "PasswordNeverExpires" in text and "fDenyTSConnections" not in text
    assert "RunOnce" in text and "MttVDD virtual display" in text
    assert "StuckRects3" not in text.split("Step 'taskbar-autohide'")[0]
    assert "taskbar-autohide.log" in text and "re-registering" in text
    # driver signers are trusted before pnputil, and both drivers precede the agent
    assert text.index("Step 'driver-signers'") < text.index("Step 'drivers'")
    assert "TrustedPublisher" in text and "VEN_1AF4&DEV_1110" in text
    assert text.index("Step 'drivers'") < text.index("Step 'vdd'")
    assert text.index("Step 'vdd'") < text.index('& "$PSScriptRoot\\install-agent.ps1"')
    assert "vdd-install.ps1" in text and "ROOT\\MTTVDD" in text
    # virtiofs replaced QEMU's Samba: no SMB client weakening, the shares need the viofs driver
    assert "AllowInsecureGuestAuth" not in text and "10.0.2.4" not in text
    assert text.index("Step 'drivers'") < text.index("Step 'virtiofs'")
    assert '& "$PSScriptRoot\\virtiofs-setup.ps1" -Src $PSScriptRoot' in text
    assert "viofs" in install.DRIVERS


def test_virtiofs_setup_script() -> None:
    text = (Path(__file__).resolve().parents[1] / "guest/oem/virtiofs-setup.ps1").read_text()
    assert "[string]$Shares = 'downloads=N,library=M'" in text
    assert "HKLM:\\SOFTWARE\\WOW6432Node\\WinFsp\\Services\\virtiofs" in text
    assert "'-t %1 -m %2 -F NTFS'" in text  # elevated CreateProcess needs the NTFS name
    assert "$Src\\winfsp.msi" in text and '"$Src\\drivers\\viofs\\virtiofs.exe"' in text
    assert "Stop-Service VirtioFsSvc" in text  # the single-tag service must not grab a device
    assert "-TaskName NapVmShares" in text and "New-ScheduledTaskTrigger -AtStartup" in text
    assert '& $lc start virtiofs $name $tag "\\\\.\\${letter}:"' in text  # global drive


@pytest.mark.parametrize(
    "name",
    [
        "vm-firstlogon.ps1",
        "install-agent.ps1",
        "agent-restart.ps1",
        "vdd-install.ps1",
        "virtiofs-setup.ps1",
    ],
)
def test_guest_scripts_parse(name: str) -> None:
    import shutil
    import subprocess

    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh not installed")
    script = Path(__file__).resolve().parents[1] / "guest" / "oem" / name
    cmd = f"[scriptblock]::Create((Get-Content -Raw '{script}')) | Out-Null"
    subprocess.run([pwsh, "-NoProfile", "-Command", cmd], check=True)


def test_ivshmem_from_stable_iso_when_present(tmp_path: Path) -> None:
    dest = tmp_path / "drivers"
    flat = dest / "ivshmem" / "w11" / "amd64"
    flat.mkdir(parents=True)
    (flat / "ivshmem.inf").write_text("x")
    install._stage_ivshmem(dest)
    assert (dest / "ivshmem" / "ivshmem.inf").exists()
    assert not (dest / "ivshmem" / "w11").exists()


def test_ivshmem_falls_back_to_pinned_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    dest = tmp_path / "drivers"
    dest.mkdir()
    zip = tmp_path / "pin.zip"
    zip.write_bytes(b"")
    monkeypatch.setattr(install, "_ivshmem_zip", lambda: zip)
    calls: list[list[str]] = []

    def fake_run(argv, **kw):  # type: ignore[no-untyped-def]
        calls.append(argv)
        src = Path(next(a[2:] for a in argv if a.startswith("-o"))) / "Win10" / "amd64"
        src.mkdir(parents=True)
        (src / "ivshmem.inf").write_text("x")
        return sp.CompletedProcess(argv, 0)

    monkeypatch.setattr(install.subprocess, "run", fake_run)
    install._stage_ivshmem(dest)
    assert (dest / "ivshmem" / "ivshmem.inf").exists()
    assert not (dest / "Win10").exists()
    assert any("Win10/amd64/ivshmem*" in a for a in calls[0])


def test_fetch_rejects_bad_sha256(tmp_path: Path) -> None:
    src = tmp_path / "f.bin"
    src.write_bytes(b"data")
    with pytest.raises(RuntimeError, match="non-https"):
        install._fetch("http://example.invalid/x", src, "0" * 64)
    with pytest.raises(RuntimeError, match="malformed"):
        install._fetch("https://example.invalid/x", src, "0")


def test_stage_vdd_extracts_flat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    dest = tmp_path / "payload"
    dest.mkdir()
    zip = tmp_path / "vdd.zip"
    zip.write_bytes(b"")
    monkeypatch.setattr(install, "_vdd_zip", lambda: zip)
    calls: list[list[str]] = []

    def fake_run(argv, **kw):  # type: ignore[no-untyped-def]
        calls.append(argv)
        src = Path(next(a[2:] for a in argv if a.startswith("-o"))) / "VirtualDisplayDriver"
        src.mkdir(parents=True)
        for f in ("MttVDD.inf", "MttVDD.dll", "mttvdd.cat"):
            (src / f).write_text("x")
        return sp.CompletedProcess(argv, 0)

    monkeypatch.setattr(install.subprocess, "run", fake_run)
    install._stage_vdd(dest)
    assert (dest / "vdd" / "MttVDD.inf").is_file()
    assert not (dest / "VirtualDisplayDriver").exists()
    assert any("VirtualDisplayDriver/*" in a for a in calls[0])


def test_daemon_dropin_sets_idle_pause(tmp_path: Path) -> None:
    from nap_vm.token import token_path
    from nap_vm.vm import launcher

    cfg = Config()
    cfg.vm.idle_pause_s = 45
    (tmp_path / "dl 100%").mkdir()
    cfg.vm.downloads_share = str(tmp_path / "dl 100%")
    assert launcher.write_daemon_dropin(cfg, tmp_path)
    conf = tmp_path / "nap-vmd.service.d" / "nap-vm.conf"
    root = tmp_path.resolve()
    assert conf.read_text() == (
        "[Service]\nEnvironment=NAP_VM_IDLE_PAUSE_S=45\nEnvironment=NAP_VM_RAM_GB=8\n"
        f'Environment="NAP_VM_SHARES=N={root}/dl 100%%"\n'
        f'Environment="NAP_VM_TOKEN_FILE={token_path()}"\n'
    )
    assert not launcher.write_daemon_dropin(cfg, tmp_path)  # unchanged: no reload needed


def test_library_init_prunes_week_old_staged_installers() -> None:
    from nap_vm.vm import launcher

    ps = launcher.LIBRARY_INIT_PS
    assert r"Get-ChildItem -LiteralPath 'C:\ProgramData\nap-vm\runs'" in ps
    assert "CreationTime -lt (Get-Date).AddDays(-7)" in ps and "Remove-Item -Recurse" in ps
