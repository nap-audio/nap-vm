# SPDX-License-Identifier: MIT
"""Ownership-safe file writes: nap-vm only replaces or deletes what it wrote itself.

Every file, symlink and private directory tree nap-vm creates is recorded in
``~/.local/state/nap-vm/owned.json`` with its content hash (or link target).
Before it overwrites or removes a path it checks that record:

* absent              -> create it and record it
* recorded, unchanged -> update/remove it
* recorded, but edited by the user since -> leave it alone and say so
* not recorded (someone else's file) or a symlink we did not make -> leave it alone

Previews (``fx.DRY_RUN``) run the same checks and print what would happen,
including the conflicts, and change nothing (not even the manifest).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any

from nap_vm import fx
from nap_vm.paths import state_dir

# Outcomes of write/remove, printed to the user.
CREATED, UPDATED, UNCHANGED = "created", "updated", "unchanged"
REMOVED, GONE = "removed", "already gone"
SKIP_FOREIGN = "skipped: not created by nap-vm"
SKIP_EDITED = "skipped: changed since nap-vm wrote it"
SKIP_SYMLINK = "skipped: is a symlink nap-vm did not create"
SKIP_NOT_EMPTY = "skipped: not empty, your files stay"


def manifest_path() -> Path:
    return state_dir() / "owned.json"


def _check_abs(path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError(f"refusing a relative path: {path}")
    return Path(os.path.normpath(path))


def load() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(manifest_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"{manifest_path()} is unreadable ({exc}); nap-vm will not guess what it owns"
        ) from exc
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, dict[str, Any]]) -> None:
    if fx.DRY_RUN:
        return
    path = manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".owned-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def status(path: Path) -> str:
    """``absent`` | ``ours`` | ``edited`` | ``foreign`` | ``symlink`` for ``path``."""
    path = _check_abs(path)
    rec = load().get(str(path))
    if path.is_symlink():
        if rec and rec.get("kind") == "symlink" and os.readlink(path) == rec.get("target"):
            return "ours"
        return "symlink"
    if not path.exists():
        return "absent"
    if rec is None:
        return "foreign"
    kind = rec.get("kind")
    if kind in ("tree", "dir"):
        return "ours" if path.is_dir() else "foreign"
    if kind == "file" and path.is_file():
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return "foreign"  # a second hard link: someone else's name for it too
        return "ours" if _file_sha(path) == rec.get("sha256") else "edited"
    return "foreign"


def write_bytes(path: Path, data: bytes, mode: int = 0o644) -> str:
    """Create or update ``path`` with ``data`` when nap-vm owns it (see module doc)."""
    path = _check_abs(path)
    state = status(path)
    if state == "symlink":
        outcome = SKIP_SYMLINK
    elif state == "foreign":
        outcome = SKIP_FOREIGN
    elif state == "edited":
        outcome = SKIP_EDITED
    elif state == "ours" and _file_sha(path) == _sha(data):
        outcome = UNCHANGED
    else:
        outcome = UPDATED if state == "ours" else CREATED
        if not fx.DRY_RUN:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.chmod(tmp, mode)
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
            manifest = load()
            manifest[str(path)] = {"kind": "file", "sha256": _sha(data)}
            _save(manifest)
    _report("write", path, outcome)
    return outcome


def record_file(path: Path, sha256: str) -> None:
    """Record a file nap-vm has just written itself (big streamed downloads)."""
    path = _check_abs(path)
    if fx.DRY_RUN:
        return
    manifest = load()
    manifest[str(path)] = {"kind": "file", "sha256": sha256}
    _save(manifest)


def write_text(path: Path, text: str, mode: int = 0o644) -> str:
    return write_bytes(path, text.encode("utf-8"), mode)


def copy_file(src: Path, dst: Path, mode: int = 0o644) -> str:
    """Copy a regular file (never through a symlink) to an owned destination."""
    if src.is_symlink() or not src.is_file():
        raise RuntimeError(f"{src} is not a regular file")
    return write_bytes(dst, src.read_bytes(), mode)


def symlink(link: Path, target: Path) -> str:
    """Create ``link -> target`` unless something not ours is already there."""
    link = _check_abs(link)
    state = status(link)
    if state == "ours" and os.readlink(link) == str(target):
        outcome = UNCHANGED
    elif state in ("symlink", "foreign", "edited"):
        outcome = SKIP_SYMLINK if state == "symlink" else SKIP_FOREIGN
    else:
        outcome = UPDATED if state == "ours" else CREATED
        if not fx.DRY_RUN:
            link.parent.mkdir(parents=True, exist_ok=True)
            if state == "ours":
                link.unlink()
            os.symlink(str(target), str(link))
            manifest = load()
            manifest[str(link)] = {"kind": "symlink", "target": str(target)}
            _save(manifest)
    _report("link", link, outcome)
    return outcome


def own_tree(path: Path) -> str:
    """Create (or adopt, when nap-vm created it before) a private directory tree.

    Trees are nap-vm's own namespaced directories (discovered app data, the
    rack build); ``remove`` deletes them whole. A pre-existing directory that
    is not recorded is never adopted."""
    path = _check_abs(path)
    state = status(path)
    if state == "ours":
        return UNCHANGED
    if state != "absent":
        _report("create", path, SKIP_FOREIGN)
        return SKIP_FOREIGN
    if not fx.DRY_RUN:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.mkdir()  # exclusive: a folder that appeared meanwhile is not ours
        except FileExistsError:
            _report("create", path, SKIP_FOREIGN)
            return SKIP_FOREIGN
        manifest = load()
        manifest[str(path)] = {"kind": "tree"}
        _save(manifest)
    _report("create", path, CREATED)
    return CREATED


def build_env() -> dict[str, str]:
    """``cargo`` environment with the build directory as nap-vm's own tree (so ``uninstall``
    removes it whole); refuses to build into a directory nap-vm did not create."""
    from nap_vm.paths import cargo_env, cargo_target_dir

    if own_tree(cargo_target_dir()) == SKIP_FOREIGN:
        raise RuntimeError(
            f"{cargo_target_dir()} exists but nap-vm did not create it; not building there"
        )
    return cargo_env()


def own_dir(path: Path) -> str:
    """Create (or keep, when nap-vm created it before) a folder that holds YOUR files.

    Unlike a tree, ``remove`` deletes it only when it is empty; anything you put
    there stays, and so does the folder."""
    path = _check_abs(path)
    state = status(path)
    if state == "ours":
        return UNCHANGED
    if state != "absent":
        if path.is_dir() and not path.is_symlink():
            return UNCHANGED  # yours already: used as it is, never removed by nap-vm
        _report("create", path, SKIP_FOREIGN)
        return SKIP_FOREIGN
    if not fx.DRY_RUN:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.mkdir(mode=0o755)  # exclusive: a folder that appeared meanwhile is not ours
        except FileExistsError:
            _report("create", path, SKIP_FOREIGN)
            return SKIP_FOREIGN
        manifest = load()
        manifest[str(path)] = {"kind": "dir"}
        _save(manifest)
    _report("create", path, CREATED)
    return CREATED


def remove(path: Path) -> str:
    """Remove ``path`` if nap-vm still owns it unchanged; drop it from the manifest."""
    path = _check_abs(path)
    manifest = load()
    rec = manifest.get(str(path))
    state = status(path)
    if rec is None:
        outcome = (
            GONE if state == "absent" else (SKIP_SYMLINK if state == "symlink" else SKIP_FOREIGN)
        )
    elif state == "absent":
        outcome = GONE
    elif state == "edited":
        outcome = SKIP_EDITED
    elif state in ("symlink", "foreign"):
        outcome = SKIP_SYMLINK if state == "symlink" else SKIP_FOREIGN
    elif rec.get("kind") == "dir" and any(path.iterdir()):
        outcome = SKIP_NOT_EMPTY
    else:
        outcome = REMOVED
        if not fx.DRY_RUN:
            if rec.get("kind") == "dir":
                path.rmdir()
            elif rec.get("kind") == "tree":
                shutil.rmtree(path)
            else:
                path.unlink()
            _prune_parents(path)
    if rec is not None and outcome in (REMOVED, GONE) and not fx.DRY_RUN:
        manifest.pop(str(path), None)
        _save(manifest)
    _report("remove", path, outcome)
    return outcome


def _prune_parents(path: Path) -> None:
    """rmdir empty parents whose name says they are nap-vm's (never anything shared)."""
    parent = path.parent
    while "nap-vm" in parent.name or "nap_vm" in parent.name:
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def paths() -> list[Path]:
    return [Path(p) for p in sorted(load())]


def _report(verb: str, path: Path, outcome: str) -> None:
    if outcome in (UNCHANGED, GONE):
        fx.log(f"{verb} {path}: {outcome}")
        return
    if fx.DRY_RUN:
        fx.say(f"would {verb} {path} ({outcome})")
    else:
        fx.say(f"{verb} {path}: {outcome}")
