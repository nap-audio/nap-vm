# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from conftest import short_sock
from nap_vm.config import Config
from nap_vm.vm import qemu
from nap_vm.vm.qmp import QMP, QMPError


def _cfg(tmp_path: Path, **vm) -> Config:
    vm_dir = tmp_path / "win"
    vm_dir.mkdir(exist_ok=True)
    cfg = Config()
    cfg.vm.dir = str(vm_dir)
    for key, value in vm.items():
        setattr(cfg.vm, key, value)
    return cfg


def _pairs(cmd: list[str]) -> list[tuple[str, str]]:
    return list(zip(cmd[1::2], cmd[2::2], strict=False))


def test_argv_golden(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, downloads_share="/home/u", ram_max_gb=24, audio="hda")
    d = tmp_path / "win"
    cmd = qemu.argv(cfg)
    assert cmd[0] == "qemu-system-x86_64"
    args = cmd[1:]
    assert args[0] == "-nodefaults"
    pairs = _pairs(cmd[1:])  # skip -nodefaults so flags pair up
    assert ("-accel", "kvm") in pairs
    assert ("-machine", "memory-backend=ram") in pairs
    assert ("-machine", "q35,smm=off,usb=off,hpet=off,vmport=off,dump-guest-core=off") in pairs
    cpu = dict(pairs)["-cpu"]
    assert cpu.startswith("host,migratable=on,hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,")
    assert "hv_passthrough" not in cpu and cpu.endswith("+kvm_pv_unhalt,+kvm_pv_eoi")
    assert ("-rtc", "base=localtime,clock=host,driftfix=slew") in pairs
    assert ("-global", "kvm-pit.lost_tick_policy=discard") in pairs
    assert ("-smp", "4,sockets=1,cores=4,threads=1") in pairs and ("-m", "24G") in pairs
    assert ("-object", "memory-backend-memfd,id=ram,size=24G,share=on") in pairs
    code = qemu.find_ovmf()[0]
    assert ("-drive", f"file={code},if=pflash,unit=0,format=raw,readonly=on") in pairs
    assert ("-drive", f"file={d}/windows.vars,if=pflash,unit=1,format=raw") in pairs
    assert ("-display", "none") in pairs and ("-vnc", f"unix:{d}/vnc.sock") in pairs
    assert ("-device", "virtio-vga,bus=pcie.0,addr=0x1") in pairs
    netdev = dict(pairs)["-netdev"]
    assert netdev.startswith(
        "user,id=hostnet0,hostfwd=tcp:127.0.0.1:8768-:8766,"
        "hostfwd=tcp:127.0.0.1:55056-:55056,hostfwd=tcp:127.0.0.1:55088-:55088,"
    )
    assert "hostfwd=tcp:127.0.0.1:55103-:55103" in netdev
    assert "55104" not in netdev
    sock = qemu.runtime_dir() / "virtiofs-downloads.sock"
    assert ("-chardev", f"socket,id=fs-downloads,path={sock}") in pairs
    assert (
        "-device",
        "vhost-user-fs-pci,chardev=fs-downloads,tag=downloads,queue-size=1024,bus=pcie.0,addr=0xb",
    ) in pairs
    assert (
        "-device",
        f"virtio-net-pci,id=net0,netdev=hostnet0,romfile=,mac={qemu._mac(d)},bus=pcie.0,addr=0x3",
    ) in pairs
    assert (
        "-drive",
        f"file={d}/data.img,id=data3,format=raw,cache=none,aio=io_uring,discard=unmap,detect-zeroes=on,if=none",
    ) in pairs
    assert (
        "-device",
        "virtio-scsi-pci,id=data3,bus=pcie.0,addr=0xa,iothread=io2,hotplug=off",
    ) in pairs
    assert (
        "-device",
        "scsi-hd,drive=data3,bus=data3.0,channel=0,scsi-id=0,lun=0,rotation_rate=1,bootindex=3",
    ) in pairs
    devices = [v for k, v in pairs if k == "-device"]
    assert (
        "ivshmem-plain,id=nap-vm-heap,memdev=nap-vm-heap-mem,master=on,bus=pcie.0,addr=0x7"
        in devices
    )
    assert not any("addr=0x9" in d for d in devices)
    objs = [v for k, v in pairs if k == "-object"]
    assert any("size=512M,mem-path=/dev/shm/nap-vm/ivshmem,share=on" in o for o in objs)
    assert (
        "-audiodev",
        "pipewire,id=snd,out.stream-name=nap-vm-windows,out.frequency=48000",
    ) in pairs
    assert "ich9-intel-hda" in devices and "hda-output,audiodev=snd" in devices
    assert not any(d.startswith("virtio-sound") for d in devices)
    assert "virtio-balloon-pci,id=balloon0,free-page-reporting=on,deflate-on-oom=on" in devices
    assert ("-qmp", f"unix:{qemu.qmp_socket()},server=on,wait=off") in pairs
    assert "-smbios" not in cmd and "-tpmdev" not in cmd
    assert qemu._mac(d).startswith("52:54:00:") and qemu._mac(d) == qemu._mac(d)


def test_audio_none_has_no_sound_device(tmp_path: Path) -> None:
    cmd = qemu.argv(_cfg(tmp_path, audio="none"))
    assert "-audiodev" not in cmd and "ich9-intel-hda" not in cmd
    from nap_vm.config import VMConfig

    assert VMConfig(audio="scream").audio == "hda"  # unknown values fall back


def test_tpm_is_opt_in(tmp_path: Path) -> None:
    cmd = qemu.argv(_cfg(tmp_path, tpm=True))
    assert "-tpmdev" in cmd and "tpm-tis,tpmdev=tpm0" in cmd


def test_argv_commas_in_paths_are_escaped(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    odd = tmp_path / "a,b"
    odd.mkdir()
    cfg.vm.dir = str(odd)
    assert f"file={odd}/data.img".replace(",", ",,") in " ".join(qemu.argv(cfg))


def test_max_ram_defaults_to_half_the_host_capped_at_32(monkeypatch) -> None:
    from nap_vm.config import VMConfig

    pages = {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 0}
    monkeypatch.setattr(qemu.os, "sysconf", pages.__getitem__)
    pages["SC_PHYS_PAGES"] = 62 * 2**30 // 4096
    assert qemu.max_ram_gb(VMConfig()) == 31
    pages["SC_PHYS_PAGES"] = 128 * 2**30 // 4096
    assert qemu.max_ram_gb(VMConfig()) == 32
    assert qemu.max_ram_gb(VMConfig(ram_max_gb=48)) == 48


def test_share_renders_virtiofsd_and_device(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, downloads_share=str(tmp_path / "dl"))
    (down,) = qemu.shares(cfg)
    assert (down.tag, down.letter, down.readonly, down.dir) == (
        "downloads",
        "N",
        True,  # read-only to Windows by default
        tmp_path / "dl",
    )
    run = qemu.runtime_dir()
    assert qemu.virtiofsd_argv(down) == [
        "/nonexistent/virtiofsd", f"--socket-path={run}/virtiofs-downloads.sock",
        f"--shared-dir={tmp_path / 'dl'}", "--sandbox=none", "--cache=auto", "--inode-file-handles=never",
        "--readonly",
    ]  # fmt: skip
    cfg.vm.downloads_readonly = False
    assert "--readonly" not in qemu.virtiofsd_argv(qemu.shares(cfg)[0])
    assert qemu.share_in_argv(qemu.virtiofsd_argv(down)) == ("downloads", tmp_path / "dl")
    assert qemu.share_in_argv(["qemu-system-x86_64", "-chardev", "socket,id=fs-x"]) is None


def test_relative_paths_in_the_config_are_refused(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="absolute"):
        qemu.downloads_share(_cfg(tmp_path, downloads_share="dl"))
    cfg = _cfg(tmp_path)
    cfg.vm.dir = "relative/vm"
    with pytest.raises(RuntimeError, match="absolute"):
        cfg.vm.vm_dir()


def test_default_share_is_nap_vms_own_folder(tmp_path: Path) -> None:
    assert qemu.shares(_cfg(tmp_path))[0].dir == Path.home() / "nap-vm" / "share"


def test_drive_letters_are_validated() -> None:
    from nap_vm.config import VMConfig

    assert VMConfig(downloads_letter="x:").downloads_letter == "X"
    assert VMConfig(downloads_letter="C").downloads_letter == "N"  # C: is the system drive
    assert VMConfig(downloads_letter="N'; rm").downloads_letter == "N"


def test_library_disk_created_once_then_attached(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path)
    lib = tmp_path / "win" / "library.qcow2"
    assert qemu.library_disk_path(cfg) == lib  # relative to [vm] dir
    assert "id=library" not in " ".join(qemu.argv(cfg))  # no image: no disk
    assert qemu.qemu_img_create_argv(lib, 256) == [
        "qemu-img", "create", "-q", "-f", "qcow2",
        "-o", "preallocation=off,lazy_refcounts=on", str(lib), "256G",
    ]  # fmt: skip
    ran: list[list[str]] = []
    with monkeypatch.context() as patched:
        patched.setattr(
            qemu.subprocess,
            "run",
            lambda cmd, check: ran.append(cmd) or Path(cmd[-2]).write_bytes(b""),
        )
        assert qemu.ensure_library_image(cfg) is not None
        assert qemu.ensure_library_image(cfg) is None  # exists: never recreated
    want = qemu.qemu_img_create_argv(lib, 256)
    assert len(ran) == 1 and ran[0][:-2] == want[:-2] and ran[0][-1] == "256G"
    assert Path(ran[0][-2]).name == lib.name and Path(ran[0][-2]).parent != lib.parent
    pairs = _pairs(qemu.argv(cfg)[1:])
    assert (
        "-drive",
        f"file={lib},id=library,format=qcow2,cache=none,aio=io_uring,discard=unmap,detect-zeroes=on,if=none",
    ) in pairs
    assert (
        "-device",
        "scsi-hd,drive=library,bus=data3.0,channel=0,scsi-id=1,lun=0,rotation_rate=1,serial=nap-vm-library",
    ) in pairs
    cfg.vm.library_disk = str(tmp_path / "abs.qcow2")
    assert qemu.library_disk_path(cfg) == tmp_path / "abs.qcow2"
    cfg.vm.library_disk = ""
    assert qemu.library_disk_path(cfg) is None and qemu.ensure_library_image(cfg) is None
    assert "id=library" not in " ".join(qemu.argv(cfg))


def test_library_guest_init_script() -> None:
    from nap_vm.vm import launcher

    s = launcher.LIBRARY_INIT_PS
    assert "'nap-vm-library'" in s and "if ($d.PartitionStyle -eq 'RAW')" in s  # idempotent
    assert "Initialize-Disk -Number $d.Number -PartitionStyle GPT" in s
    assert "New-Partition -DiskNumber $d.Number -UseMaximumSize" in s
    assert "Format-Volume -DriveLetter L -FileSystem NTFS -NewFileSystemLabel Library" in s
    assert "Add-MpPreference" not in s  # installers are copied to L:: Defender scans it
    assert "{" in s and "{{" not in s  # f-string braces rendered


def test_config_vm_roundtrip() -> None:
    Config.update({("vm", "dir"): "/x", ("vm", "cores"): 6})
    loaded = Config.load()
    assert (loaded.vm.dir, loaded.vm.cores, loaded.vm.ram_gb, loaded.vm.idle_pause_s) == (
        "/x",
        6,
        8,
        30,
    )
    assert "# vCPUs and RAM" in Config.path().read_text()  # the documented comments survive


class FakeQemu:
    """Fake QMP server: greeting, then replies per command; closes after `system_powerdown`."""

    def __init__(self, path: Path, status: bool = True, close_on_powerdown: bool = True) -> None:
        self.seen: list[dict] = []
        self.status = status
        self.close_on_powerdown = close_on_powerdown
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(str(path))
        self.srv.listen(1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        try:
            self._serve_one()
        except OSError:
            pass  # client hung up

    def _serve_one(self) -> None:
        conn, _ = self.srv.accept()
        with conn, conn.makefile("rwb") as f:
            f.write(b'{"QMP": {"version": {}, "capabilities": []}}\n')
            f.flush()
            for line in f:
                req = json.loads(line)
                self.seen.append(req)
                name = req["execute"]
                if name == "bogus":
                    reply = {"error": {"class": "CommandNotFound", "desc": "nope"}}
                elif name == "query-status":
                    reply = {"return": {"status": "running", "running": self.status}}
                else:
                    reply = {"return": {}}
                f.write(b'{"event": "STOP"}\n' + json.dumps(reply).encode() + b"\n")
                f.flush()
                if name == "system_powerdown" and self.close_on_powerdown:
                    return
                if name == "quit":
                    return


def test_qmp_framing(tmp_path: Path) -> None:
    fake = FakeQemu(short_sock("q.sock"))
    with QMP(short_sock("q.sock")) as qmp:
        assert qmp.command("query-status") == {"status": "running", "running": True}
        assert qmp.command("stop") == {}
        assert qmp.command("cont") == {}
        with pytest.raises(QMPError, match="CommandNotFound: nope"):
            qmp.command("bogus")
        qmp.command("x-with-args", foo=1)
    assert [r["execute"] for r in fake.seen] == [
        "qmp_capabilities", "query-status", "stop", "cont", "bogus", "x-with-args",
    ]  # fmt: skip
    assert fake.seen[-1]["arguments"] == {"foo": 1}


@pytest.mark.parametrize("running,expected", [(True, "running"), (False, "paused")])
def test_state_pause_resume_stop(tmp_path: Path, monkeypatch, running: bool, expected: str) -> None:
    sock = short_sock("q.sock")
    monkeypatch.setattr(qemu, "qmp_socket", lambda: sock)
    assert qemu.state() == "off"
    fake = FakeQemu(sock, status=running)
    assert qemu.state() == expected
    fake.thread.join(timeout=2)


def test_stop_powerdown_then_quit_on_timeout(tmp_path: Path, monkeypatch) -> None:
    sock = short_sock("q.sock")
    monkeypatch.setattr(qemu, "qmp_socket", lambda: sock)
    fake = FakeQemu(sock, close_on_powerdown=False)
    qemu.stop(timeout=0.2)
    fake.thread.join(timeout=2)
    assert [r["execute"] for r in fake.seen] == [
        "qmp_capabilities",
        "cont",
        "system_powerdown",
        "quit",
    ]


def test_stop_clean_exit_and_not_running(tmp_path: Path, monkeypatch) -> None:
    sock = short_sock("q.sock")
    monkeypatch.setattr(qemu, "qmp_socket", lambda: sock)
    qemu.stop()  # no socket: no-op
    fake = FakeQemu(sock)
    qemu.stop(timeout=5)
    fake.thread.join(timeout=2)
    assert [r["execute"] for r in fake.seen][-1] == "system_powerdown"


def test_exec_qemu_prepares_files_and_execs(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path)
    shm = tmp_path / "shm"
    monkeypatch.setattr(qemu, "SHM_DIR", shm)
    monkeypatch.setattr(qemu, "HEAP_PATH", shm / "ivshmem")
    called = []
    monkeypatch.setattr(qemu.os, "execvp", lambda f, a: called.append((f, a)))
    monkeypatch.setattr(qemu, "_start_virtiofsd", lambda c: called.append(("virtiofsd", [])))
    qemu.exec_qemu(cfg)
    assert called[0] == ("virtiofsd", [])  # before QEMU, which connects to their sockets
    assert called[1][0] == "qemu-system-x86_64" and called[1][1] == qemu.argv(cfg)
    assert (shm / "ivshmem").stat().st_size == 512 * 2**20
    assert (tmp_path / "win" / "windows.vars").read_bytes() == b"vars"


def test_exec_qemu_with_a_bad_config_spawns_nothing(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path, extra_hostfwd=["tcp:1:2:3"])
    spawned: list[str] = []
    monkeypatch.setattr(qemu, "_prepare_files", lambda c: spawned.append("files"))
    monkeypatch.setattr(qemu, "_start_virtiofsd", lambda c: spawned.append("virtiofsd"))
    with pytest.raises(RuntimeError, match="extra_hostfwd"):
        qemu.exec_qemu(cfg)
    assert spawned == []


def test_extra_hostfwd(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, extra_hostfwd=["tcp:55061:55062", "udp:9000:9000"])
    netdev = dict(_pairs(qemu.argv(cfg)[1:]))["-netdev"]
    assert "-:55103,hostfwd=tcp:127.0.0.1:55061-:55062,hostfwd=udp:127.0.0.1:9000-:9000" in netdev
    cfg.vm.extra_hostfwd = ["tcp:1:2:3"]
    with pytest.raises(RuntimeError, match="extra_hostfwd"):
        qemu.argv(cfg)


def test_failed_virtiofsd_start_kills_the_spawned_one(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path, downloads_share=str(tmp_path / "dl"))
    started: list[subprocess.Popen[bytes]] = []
    real = subprocess.Popen

    def popen(args, **kw):
        if args[0] != "/nonexistent/virtiofsd":
            return real(args, **kw)
        proc = real(["sleep", "60"])  # never shows its socket
        started.append(proc)
        return proc

    monkeypatch.setattr(qemu.subprocess, "Popen", popen)
    monkeypatch.setattr(qemu.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="virtiofsd downloads socket"):
        qemu._start_virtiofsd(cfg)
    assert len(started) == 1 and all(p.returncode is not None for p in started)
