# SPDX-License-Identifier: MIT
"""Dry-run changes nothing; setup-style writes are idempotent; uninstall returns to baseline.

Host tools (systemctl, omarchy-shell, ...) are fake scripts on PATH that log
their arguments; the VM, QEMU and the guest are not involved.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nap_vm import cli
from nap_vm.apps import AppInfo
from ownership import own, own_library

FAKE_TOOLS = (
    "systemctl", "omarchy-shell", "omarchy-plugin-enable", "omarchy-restart-shell",
    "update-desktop-database", "gtk-update-icon-cache", "xdg-icon-resource", "notify-send",
    "xdg-mime", "cargo",
)  # fmt: skip


@pytest.fixture
def host(tmp_path: Path, monkeypatch):
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    log = tmp_path / "tools.log"
    for name in FAKE_TOOLS:
        script = bin_dir / name
        script.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 0\n')
        script.chmod(0o755)
    xdg = bin_dir / "xdg-user-dir"
    xdg.write_text(f'#!/bin/sh\necho "{Path.home()}/Downloads"\n')
    xdg.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "off")
    apps = [AppInfo(name="notepad", full_name="Notepad", executable="C:\\notepad.exe")]
    monkeypatch.setattr("nap_vm.apps.list_available_apps", lambda: apps)
    return log


def snapshot(root: Path) -> dict[str, bytes | str]:
    out: dict[str, bytes | str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            rel = str(p.relative_to(root))
            if p.is_symlink():
                out[rel] = "-> " + os.readlink(p)
            elif p.is_file():
                out[rel] = p.read_bytes()
            else:
                out[rel] = "dir"
    return out


def _roots() -> list[Path]:
    return [Path(os.environ[v]) for v in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                                          "XDG_STATE_HOME", "XDG_CACHE_HOME")]  # fmt: skip


def _nolog(snap: dict) -> dict:
    return {
        k: {p: v for p, v in s.items() if not p.endswith("nap-vm/log")} for k, s in snap.items()
    }


def _all() -> dict:
    return {str(r): snapshot(r) for r in _roots()}


@pytest.mark.parametrize(
    "argv",
    [
        ["install", "--iso", "/nonexistent/windows.iso", "--yes", "--dry-run"],
        ["setup", "--dry-run"],
        ["menu", "sync", "--dry-run"],
        ["applet", "install", "--dry-run"],
        ["--dry-run", "audiogridder", "install"],
        ["uninstall", "--dry-run"],
        ["watch", "--once", "--dry-run"],
    ],
)
def test_dry_run_changes_nothing(host: Path, argv: list[str], capsys) -> None:
    before = _all()
    rc = cli.main(argv)
    assert rc in (0, 1)
    assert _all() == before, f"{argv} changed files"
    assert (
        not host.exists() or "enable" not in host.read_text()
    )  # no real tool calls that change things


def test_sync_twice_is_a_no_op_and_uninstall_returns_to_baseline(host: Path, capsys) -> None:
    baseline = _all()
    vm_dir = Path(os.environ["XDG_DATA_HOME"]) / "nap-vm" / "vm"
    vm_dir.mkdir(parents=True)
    (vm_dir / "data.img").write_bytes(b"windows")
    assert cli.main(["menu", "sync"]) == 0
    assert cli.main(["applet", "install"]) == 0
    first = _all()
    entry = Path(os.environ["XDG_DATA_HOME"]) / "applications" / "nap-vm-notepad.desktop"
    assert "open notepad" in entry.read_text()
    capsys.readouterr()
    assert cli.main(["menu", "sync"]) == 0
    assert cli.main(["applet", "install"]) == 0
    assert _nolog(_all()) == _nolog(first)
    assert "created" not in capsys.readouterr().out  # second run: nothing new

    # A file the user owns in nap-vm's paths survives the uninstall.
    users = Path(os.environ["XDG_DATA_HOME"]) / "applications" / "nap-vm-mine.desktop"
    users.write_text("[Desktop Entry]\nName=mine\n")
    assert cli.main(["uninstall", "--remove-config", "--keep-command"]) == 0
    after = _all()
    assert users.exists()
    users.unlink()
    after = _all()
    # Everything nap-vm wrote is gone; the VM disk stays (no --purge).
    kept = {k: {p: v for p, v in snap.items()} for k, snap in after.items()}
    data_root = os.environ["XDG_DATA_HOME"]
    assert kept[data_root].pop("nap-vm/vm/data.img") == b"windows"
    assert kept[data_root].pop("nap-vm/vm") == "dir"
    assert kept[data_root].pop("nap-vm") == "dir"
    for root in kept:
        leftovers = {p for p in kept[root] if p not in baseline[root]}
        # empty shared dirs (applications/, icons/...) may stay; no files may
        assert all(kept[root][p] == "dir" for p in leftovers), (root, leftovers)


def _vm_dir_made_by_install() -> Path:
    from nap_vm import firstrun

    vm_dir = Path(os.environ["XDG_DATA_HOME"]) / "nap-vm" / "vm"
    vm_dir.mkdir(parents=True)
    (vm_dir / "data.img").write_bytes(b"windows")
    firstrun.mark(vm_dir, "preparing", files=["data.img"])
    own(vm_dir, "data.img", frozen=False)
    firstrun.mark(vm_dir, "ready")
    lib = vm_dir / "library.qcow2"
    if lib.exists():
        own_library(vm_dir, lib)
    return vm_dir


def test_purge_needs_the_typed_word(host: Path, monkeypatch) -> None:
    from nap_vm import uninstall
    from nap_vm.config import Config

    vm_dir = _vm_dir_made_by_install()
    assert uninstall.run(Config(), purge=True, ask=lambda q: "yes", remove_command=False) == 1
    assert (vm_dir / "data.img").exists()
    rc = uninstall.run(Config(), purge=True, remove_config=False,
                       ask=lambda q: uninstall.CONFIRM_WORD, remove_command=False)  # fmt: skip
    assert rc == 0 and not vm_dir.exists()


def test_purge_keeps_files_nap_vm_did_not_create(host: Path) -> None:
    from nap_vm import uninstall
    from nap_vm.config import Config

    vm_dir = _vm_dir_made_by_install()
    (vm_dir / "my-notes.txt").write_text("keep me")
    uninstall.run(Config(), purge=True, remove_config=False,
                  ask=lambda q: uninstall.CONFIRM_WORD, remove_command=False)  # fmt: skip
    assert not (vm_dir / "data.img").exists() and (vm_dir / "my-notes.txt").read_text() == "keep me"


def test_purge_lists_every_path_before_asking(host: Path, capsys) -> None:
    from nap_vm import uninstall
    from nap_vm.config import Config

    vm_dir = _vm_dir_made_by_install()
    (vm_dir / "library.qcow2").write_bytes(b"lib")
    own_library(vm_dir, vm_dir / "library.qcow2")
    questions = []
    uninstall.run(
        Config(), purge=True, ask=lambda q: questions.append(q) or "no", remove_command=False
    )
    out = capsys.readouterr().out
    assert f"{vm_dir / 'data.img'} (" in out and f"{vm_dir / 'library.qcow2'} (" in out
    assert out.index("library.qcow2") < out.index("Not confirmed")
    assert (vm_dir / "data.img").exists() and (vm_dir / "library.qcow2").exists()


def test_purge_never_deletes_a_directory_nap_vm_did_not_install(host: Path, capsys) -> None:
    from nap_vm import uninstall
    from nap_vm.config import Config

    vm_dir = Path(os.environ["XDG_DATA_HOME"]) / "nap-vm" / "vm"
    vm_dir.mkdir(parents=True)
    (vm_dir / "data.img").write_bytes(b"someone else's windows")
    rc = uninstall.run(Config(), purge=True, remove_config=False,
                       ask=lambda q: pytest.fail("asked"), remove_command=False)  # fmt: skip
    assert rc == 0 and (vm_dir / "data.img").exists()
    assert "not marked as made by nap-vm install" in capsys.readouterr().out


def test_an_external_library_disk_needs_its_own_confirmation(host: Path, tmp_path: Path) -> None:
    from nap_vm import uninstall
    from nap_vm.config import Config

    vm_dir = _vm_dir_made_by_install()
    outside = tmp_path / "big-disk" / "library.qcow2"
    outside.parent.mkdir()
    outside.write_bytes(b"samples")

    own_library(vm_dir, outside)
    cfg = Config()
    cfg.vm.library_disk = str(outside)
    answers = iter([uninstall.CONFIRM_WORD, "yes"])
    uninstall.run(
        cfg, purge=True, remove_config=False, ask=lambda q: next(answers), remove_command=False
    )
    assert not (vm_dir / "data.img").exists()
    assert outside.read_bytes() == b"samples"  # "yes" is not its file name
    own_library(_vm_dir_made_by_install(), outside)
    answers = iter([uninstall.CONFIRM_WORD, "library.qcow2"])
    uninstall.run(
        cfg, purge=True, remove_config=False, ask=lambda q: next(answers), remove_command=False
    )
    assert not outside.exists()


def test_plain_uninstall_keeps_unrecorded_files_in_the_cache_and_app_folders(host: Path) -> None:
    from nap_vm import download, uninstall
    from nap_vm.config import Config
    from nap_vm.paths import cache_dir, data_dir

    cache_dir().mkdir(parents=True, exist_ok=True)
    (cache_dir() / "my-notes.txt").write_text("mine")
    (data_dir() / "apps" / "myapp").mkdir(parents=True)
    (data_dir() / "apps" / "myapp" / "app.toml").write_text("name = 'mine'")
    data = b"pinned"
    import hashlib

    download.fetch("https://x.test/p", hashlib.sha256(data).hexdigest(), max_bytes=100,
                   cache_name="p.zip", opener=lambda u, timeout: _Resp(data, u))  # fmt: skip
    assert (cache_dir() / "p.zip").exists()
    uninstall.run(Config(), remove_config=False, remove_command=False)
    assert not (cache_dir() / "p.zip").exists()  # nap-vm's download: gone
    assert (cache_dir() / "my-notes.txt").read_text() == "mine"
    assert (data_dir() / "apps" / "myapp" / "app.toml").exists()


class _Resp:
    def __init__(self, data: bytes, url: str) -> None:
        import io

        self._b = io.BytesIO(data)
        self.url = url
        self.headers = {}

    def read(self, n: int = -1) -> bytes:
        return self._b.read(n)

    def geturl(self) -> str:
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None
