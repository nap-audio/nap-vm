# SPDX-License-Identifier: MIT
"""--purge deletes only files nap-vm install recorded as created (review R2-3)."""

from __future__ import annotations

import os
from pathlib import Path

from nap_vm import firstrun, uninstall
from ownership import own, own_library


def _vm(tmp_path: Path) -> Path:
    vm = tmp_path / "vm"
    vm.mkdir()
    return vm


def test_an_empty_or_foreign_marker_selects_nothing(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    (vm / "nap-vm-state.json").write_text("{}")
    (vm / "data.img").write_bytes(b"x")
    (vm / "notes.txt").write_text("mine")
    files, external = uninstall.vm_files(vm, vm / "notes.txt")
    assert files == [] and external is None


def test_only_recorded_files_are_selected(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    firstrun.mark(vm, "preparing", files=["data.img", "windows.vars", "unattend.iso"])
    for n in ("data.img", "windows.vars", "unattend.iso", "notes.txt"):
        (vm / n).write_bytes(b"x")
    own(vm, "data.img", frozen=False)
    own(vm, "windows.vars", frozen=False)
    # unattend.iso: recorded by name only (no identity): ambiguous, so not nap-vm's
    files, external = uninstall.vm_files(vm, vm / "notes.txt")
    names = sorted(p.path.name for p in files)
    assert names == ["data.img", "nap-vm-state.json", "windows.vars"] and external is None


def test_a_configured_library_is_selected_only_if_nap_vm_created_that_file(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    firstrun.mark(vm, "preparing", files=["data.img"])
    (vm / "data.img").write_bytes(b"x")
    lib = vm / "library.qcow2"
    lib.write_bytes(b"lib")
    own_library(vm, lib)
    files, _ = uninstall.vm_files(vm, lib)
    assert lib in [f.path for f in files]
    # replaced by another file at the same path: no longer the one nap-vm made
    os.unlink(lib)
    (vm / "other").write_bytes(b"someone's disk")
    os.rename(vm / "other", lib)
    files, _ = uninstall.vm_files(vm, lib)
    assert lib not in [f.path for f in files]


def test_a_changed_library_setting_does_not_adopt_another_file(tmp_path: Path) -> None:
    vm = _vm(tmp_path)
    firstrun.mark(vm, "preparing", files=["data.img"])
    (vm / "data.img").write_bytes(b"x")
    made = vm / "library.qcow2"
    made.write_bytes(b"lib")
    own_library(vm, made)
    elsewhere = tmp_path / "samples.qcow2"
    elsewhere.write_bytes(b"not nap-vm's")
    files, external = uninstall.vm_files(vm, elsewhere)
    assert elsewhere not in [f.path for f in files] and external is None
