# SPDX-License-Identifier: MIT
"""Ownership is proven when nap-vm creates a file, never inferred later (review R4-B1).

Sol's repro: an existing VM directory holds a windows.tpm nap-vm did not make; after
install and its completion, `uninstall --purge` must leave it and list it as not proven."""

from __future__ import annotations

from pathlib import Path

import pytest

from nap_vm import firstrun, uninstall
from nap_vm.config import Config
from nap_vm.vm import install
from test_lifecycle import host  # noqa: F401 - fixture
from test_recovery import _fake_install, _Proc


def _install_into(tmp_path: Path, monkeypatch, vm: Path, *, tpm: bool) -> None:
    import subprocess

    iso = tmp_path / "win.iso"
    iso.write_bytes(b"iso")
    popen = subprocess.Popen
    _fake_install(monkeypatch, tmp_path, lambda *a, **k: _Proc())
    cfg = Config()
    cfg.vm.tpm = tpm
    try:
        install.install(cfg, iso, vm)
    finally:
        monkeypatch.setattr(subprocess, "Popen", popen)  # uninstall runs real commands


def test_a_pre_existing_tpm_file_survives_install_completion_and_purge(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    vm = Config().vm.vm_dir()
    vm.mkdir(parents=True, mode=0o700)
    (vm / "windows.tpm").write_bytes(b"independent TPM backup")
    _install_into(tmp_path, monkeypatch, vm, tpm=True)
    firstrun.install_finished(vm, qemu_alive=lambda pid: False, vm_state=lambda: "off")
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "off")
    rc = uninstall.run(
        Config(),
        purge=True,
        remove_config=False,
        ask=lambda q: uninstall.CONFIRM_WORD,
        remove_command=False,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert (vm / "windows.tpm").read_bytes() == b"independent TPM backup"
    assert "not proven to be nap-vm's" in out and str(vm / "windows.tpm") in out
    assert not (vm / "data.img").exists()  # nap-vm's own files did go


def test_install_creates_the_tpm_directory_itself_and_purge_removes_only_that(
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
) -> None:
    vm = Config().vm.vm_dir()
    _install_into(tmp_path, monkeypatch, vm, tpm=True)
    state = firstrun.load(vm)
    assert "tpm" in state.get("dirs", {})
    (vm / "tpm" / "tpm2-00.permall").write_bytes(b"swtpm state")  # what swtpm writes there
    firstrun.install_finished(vm, qemu_alive=lambda pid: False, vm_state=lambda: "off")
    monkeypatch.setattr("nap_vm.vm.qemu.state", lambda: "off")
    uninstall.run(Config(), purge=True, remove_config=False,
                  ask=lambda q: uninstall.CONFIRM_WORD, remove_command=False)  # fmt: skip
    assert not (vm / "tpm").exists()


def test_swtpm_keeps_its_state_in_the_recorded_directory(tmp_path: Path) -> None:
    from nap_vm.vm import qemu

    cfg = Config()
    cfg.vm.dir = str(tmp_path / "vm")
    argv = qemu.swtpm_argv(cfg)
    assert f"dir={tmp_path / 'vm' / 'tpm'}" in argv[argv.index("--tpmstate") + 1]


@pytest.mark.parametrize("name", ["install.log", "unattend.iso", "tpm", "windows.vars"])
def test_install_refuses_names_it_would_create_before_writing_anything(
    tmp_path: Path, monkeypatch, name: str
) -> None:
    vm = tmp_path / "vm"
    vm.mkdir()
    if name == "tpm":
        (vm / name).mkdir()
    else:
        (vm / name).write_bytes(b"mine")
    with pytest.raises(RuntimeError, match="not nap-vm's"):
        _install_into(tmp_path, monkeypatch, vm, tpm=True)
    assert not firstrun.state_path(vm).exists()
    assert sorted(p.name for p in vm.iterdir()) == [name]


def test_no_ownership_is_recorded_from_a_final_path_after_the_fact() -> None:
    src = (Path(__file__).resolve().parents[1] / "src" / "nap_vm").rglob("*.py")
    text = "\n".join(p.read_text() for p in src)
    for gone in ("adopt_install_outputs", "firstrun.record(", "def record(vm_dir"):
        assert gone not in text, gone


def test_the_library_disk_is_recorded_from_the_file_nap_vm_created(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    from nap_vm.vm import qemu

    vm = tmp_path / "vm"
    vm.mkdir()
    firstrun.mark(vm, "preparing", files=[])
    cfg = Config()
    cfg.vm.dir = str(vm)
    lib = qemu.library_disk_path(cfg)

    def fake_qemu_img(argv, check):
        Path(argv[-2]).write_bytes(b"QFI\xfb fresh image")

    monkeypatch.setattr(subprocess, "run", fake_qemu_img)
    ident = qemu.ensure_library_image(cfg)
    assert ident is not None and lib.read_bytes() == b"QFI\xfb fresh image"
    firstrun.record_library(vm, lib, ident)
    assert firstrun.owned_library(vm, lib) is not None
    assert not list(vm.glob(".nap-vm-make-*"))
    # an existing file at the library path is never created, so never recorded
    other = tmp_path / "vm2"
    other.mkdir()
    cfg.vm.dir = str(other)
    qemu.library_disk_path(cfg).write_bytes(b"someone's samples")
    assert qemu.ensure_library_image(cfg) is None


@pytest.mark.parametrize("make", ["own_tree", "own_dir"])
def test_a_folder_that_appears_before_mkdir_is_never_adopted(
    tmp_path: Path, monkeypatch, make: str
) -> None:
    from nap_vm import owned

    target = tmp_path / "x" / "nap-vm-build"
    target.mkdir(parents=True)
    (target / "theirs.txt").write_text("keep")
    monkeypatch.setattr(owned, "status", lambda path: "absent")  # it appeared after the check
    assert getattr(owned, make)(target) == owned.SKIP_FOREIGN
    assert str(target) not in owned.load()
