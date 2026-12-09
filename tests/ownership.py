# SPDX-License-Identifier: MIT
"""Test helpers: record a file as if nap-vm had created it (what creation records)."""

from __future__ import annotations

from pathlib import Path

from nap_vm import firstrun, safedelete


def own(vm_dir: Path, name: str, *, frozen: bool = False) -> None:
    """Record ``vm_dir/name`` as created by install (as ``firstrun.create`` would)."""
    firstrun.add_file(vm_dir, name)
    ident = safedelete.identify(vm_dir / name)
    firstrun._set_id(vm_dir, name, ident if frozen else ident.inode())  # noqa: SLF001


def own_library(vm_dir: Path, path: Path) -> None:
    """Record ``path`` as the library disk nap-vm created (as ``ensure_library_image`` would)."""
    firstrun.record_library(vm_dir, path, safedelete.identify(path))
