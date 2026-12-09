# SPDX-License-Identifier: MIT
"""Staging what goes into Windows: exact bytes, a fresh folder, a SHA-256 for every file.

Everything nap-vm copies into the VM (``send``, ``open``, the download watcher,
the AudioGridder server installer) goes through here:

1. ``stage``/``stage_bytes`` copy the bytes into a new, randomly named folder
   ``<share>/.nap-vm-transfer/<id>/`` that nap-vm creates itself (it is never
   an existing path). The source tree is walked through directory descriptors:
   every entry is opened relative to its parent's descriptor with
   ``O_NOFOLLOW | O_NONBLOCK`` and checked with ``fstat`` on that open
   descriptor, so a directory swapped for a link, or a file swapped for a FIFO,
   between listing and opening is refused and never followed or blocked on.
   Names must be valid on Windows, unique there (Windows ignores case), and
   short enough for the guest's paths. Byte and file-count limits and free
   space are checked by a first pass; the copying pass checks everything again.
   A file that changes while it is copied is refused.
2. The staged files are read-only and hashed while copied (``Staged.files``),
   and ``nap-vm-manifest.txt`` (``<sha256><TAB><path>`` per file) is written
   next to them; its own SHA-256 is ``Staged.manifest_sha``.
3. ``nap_vm.desktop.send`` runs guest/scripts/verify-and-run.ps1 in Windows:
   it copies the staged folder to a new folder there, hashes every file through
   a handle that denies writers, compares with the manifest and only then
   starts the program, while those handles are still open.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import re
import secrets
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from nap_vm import fx, owned

STAGING = ".nap-vm-transfer"
MANIFEST = "nap-vm-manifest.txt"
CHUNK = 1 << 20
FREE_MARGIN = 512 << 20  # keep this much free on the share's file system
# The guest compares against the manifest itself and reports one line, so this bounds the
# guest's file walk and the manifest size (about 6 MB at the longest allowed paths).
MAX_FILES = 20000
# Windows paths stay below MAX_PATH (259 characters) in the deepest guest folder,
# C:\ProgramData\nap-vm\runs\<16 hex>\ (44 characters), with room to spare.
MAX_GUEST_REL = 200
# Windows: reserved device names (any extension), forbidden characters, no trailing dot/space.
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(\..*)?$", re.IGNORECASE)
_FORBIDDEN = set('<>:"/\\|?*')
# File types Windows would start, checked by content, not only by name.
MAGIC = {".exe": b"MZ", ".msi": bytes.fromhex("d0cf11e0a1b11ae1")}
_OPEN = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class TransferError(RuntimeError):
    pass


@dataclass
class Staged:
    root: Path  # <share>/.nap-vm-transfer/<id> (owned tree)
    name: str  # the staged file or folder inside root
    files: dict[str, str] = field(default_factory=dict)  # posix relpath (from root) -> sha256
    size: int = 0
    manifest_sha: str = ""

    @property
    def item(self) -> Path:
        return self.root / self.name

    @property
    def id(self) -> str:
        return self.root.name


def check_name(name: str) -> None:
    """Refuse a path component Windows cannot hold or would read differently."""
    bad = sorted({c for c in name if c in _FORBIDDEN or ord(c) < 32})
    if not name or name in (".", ".."):
        raise TransferError(f"{name!r}: not a usable file name")
    if bad:
        raise TransferError(
            f"{name!r}: Windows does not allow {''.join(bad)!r} in names; rename it"
        )
    if name[-1] in ". ":
        raise TransferError(f"{name!r}: Windows drops a trailing dot or space; rename it")
    if _RESERVED.match(name):
        raise TransferError(f"{name!r}: a reserved device name on Windows; rename it")
    if name == MANIFEST:
        raise TransferError(f"{name!r}: nap-vm uses this name itself; rename it")


def _check_rel(rel: PurePosixPath) -> None:
    if len(str(rel)) > MAX_GUEST_REL:
        raise TransferError(
            f"{rel}: the path is too long for Windows inside the VM "
            f"({len(str(rel))} characters, at most {MAX_GUEST_REL}); shorten it"
        )


def _check_aliases(names: list[str], rel: PurePosixPath) -> None:
    seen: dict[str, str] = {}
    for name in names:
        key = name.casefold()
        if key in seen:
            raise TransferError(
                f"{rel / seen[key]} and {rel / name} have the same name on Windows "
                "(it ignores case); rename one"
            )
        seen[key] = name


def kind_ok(name: str, head: bytes) -> bool:
    """True when the content starts like the file type its name claims (.exe/.msi)."""
    magic = MAGIC.get(PurePosixPath(name).suffix.lower())
    return magic is None or head.startswith(magic)


def _before_open(dirfd: int, name: str) -> None:
    """Test hook: called right before each entry is opened (no-op)."""


def _open_at(dirfd: int | None, name: str, where: object) -> tuple[int, os.stat_result]:
    """Open one entry without following a link and without blocking; fstat decides its kind."""
    _before_open(dirfd if dirfd is not None else -1, name)
    try:
        fd = os.open(name, _OPEN, dir_fd=dirfd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise TransferError(f"{where}: a symlink; nap-vm does not send links") from exc
        raise TransferError(f"{where}: cannot open it ({exc.strerror})") from exc
    st = os.fstat(fd)
    if stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode):
        return fd, st
    os.close(fd)
    raise TransferError(f"{where}: not a regular file or folder")


class _Walk:
    """One pass over a tree through descriptors; ``dst`` None = only count and check."""

    def __init__(self, budget: int, max_files: int, dst: Path | None) -> None:
        self.budget, self.max_files, self.dst = budget, max_files, dst
        self.files: dict[str, str] = {}
        self.count = self.size = 0

    def file(self, fd: int, st: os.stat_result, rel: PurePosixPath, where: object) -> None:
        self.count += 1
        if self.count > self.max_files:
            raise TransferError(
                f"more than {self.max_files} files; not sent ([transfer] max_files)"
            )
        if st.st_size > self.budget - self.size:
            raise TransferError(f"{where}: over the size limit ([transfer] max_mb)")
        if self.dst is None:
            self.size += st.st_size
            return
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
        sha, n = _copy_fd(fd, st, self.dst / rel, self.budget - self.size, where)
        self.size += n
        self.files[rel.as_posix()] = sha

    def tree(self, dirfd: int, rel: PurePosixPath, where: Path) -> None:
        names = sorted(os.listdir(dirfd))
        _check_aliases(names, rel)
        for name in names:
            check_name(name)
            child = rel / name
            _check_rel(child)
            fd, st = _open_at(dirfd, name, where / name)
            try:
                if stat.S_ISDIR(st.st_mode):
                    if self.dst is not None:
                        (self.dst / child).mkdir()
                    self.tree(fd, child, where / name)
                else:
                    self.file(fd, st, child, where / name)
            finally:
                os.close(fd)


def _copy_fd(
    fd: int, before: os.stat_result, dst: Path, budget: int, where: object
) -> tuple[str, int]:
    """Copy from an open regular file; refuse it if it changes meanwhile."""
    digest = hashlib.sha256()
    total = 0
    out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(out_fd, "wb") as out:
        while block := os.read(fd, CHUNK):
            total += len(block)
            if total > budget:
                raise TransferError(f"{where}: grew past the size limit while copying")
            digest.update(block)
            out.write(block)
    after = os.fstat(fd)
    if (after.st_size, after.st_mtime_ns) != (
        before.st_size,
        before.st_mtime_ns,
    ) or total != after.st_size:
        raise TransferError(f"{where}: changed while it was copied; not sent")
    os.chmod(dst, 0o444)
    return digest.hexdigest(), total


def _new_root(share_dir: Path) -> Path:
    parent = share_dir / STAGING
    if parent.is_symlink():
        raise TransferError(f"{parent} is a symlink; refusing to stage there")
    if not fx.DRY_RUN:
        parent.mkdir(mode=0o755, exist_ok=True)
    root = parent / secrets.token_hex(8)
    if owned.own_tree(root) != owned.CREATED:
        raise TransferError(f"{root} could not be created as a new folder; nothing staged")
    return root


def _space(share_dir: Path, need: int) -> None:
    free = shutil.disk_usage(share_dir).free
    if need + FREE_MARGIN > free:
        raise TransferError(
            f"not enough free space in {share_dir}: {need >> 20} MB needed, {free >> 20} MB free"
        )


def _write_manifest(staged: Staged) -> None:
    text = "".join(f"{sha}\t{rel}\n" for rel, sha in sorted(staged.files.items()))
    data = text.encode("utf-8")
    path = staged.root / MANIFEST
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
    os.chmod(path, 0o444)
    staged.manifest_sha = hashlib.sha256(data).hexdigest()


def _pass(src: Path, max_bytes: int, max_files: int, dst: Path | None) -> _Walk:
    walk = _Walk(max_bytes, max_files, dst)
    fd, st = _open_at(None, str(src), src)
    try:
        name = PurePosixPath(src.name)
        if stat.S_ISDIR(st.st_mode):
            if dst is not None:
                (dst / name).mkdir()
            walk.tree(fd, name, src)
        else:
            walk.file(fd, st, name, src)
    finally:
        os.close(fd)
    return walk


def stage(src: Path, share_dir: Path, *, max_bytes: int, max_files: int) -> Staged:
    """Copy the file or folder ``src`` into a new staging folder in ``share_dir``."""
    max_files = min(max_files, MAX_FILES)
    check_name(src.name)
    _check_rel(PurePosixPath(src.name))
    total = _pass(src, max_bytes, max_files, None).size  # check everything before copying
    if fx.DRY_RUN:
        fx.would(f"stage {src} ({total >> 20} MB) in {share_dir / STAGING}/<new>/")
        return Staged(share_dir / STAGING / "<new>", src.name, {}, total)
    _space(share_dir, total)
    root = _new_root(share_dir)
    staged = Staged(root, src.name)
    try:
        walk = _pass(src, max_bytes, max_files, root)  # every entry checked again while copied
        staged.files, staged.size = walk.files, walk.size
        _write_manifest(staged)
    except BaseException:
        discard(staged)
        raise
    return staged


def stage_bytes(data: bytes, name: str, share_dir: Path, *, sha256: str) -> Staged:
    """Stage verified in-memory bytes (a pinned download) as ``name``; checks the digest again."""
    check_name(name)
    got = hashlib.sha256(data).hexdigest()
    if got != sha256:
        raise TransferError(f"{name}: sha256 {got} is not the pinned {sha256}; not staged")
    if fx.DRY_RUN:
        fx.would(f"stage {name} (sha256 {sha256}) in {share_dir / STAGING}/<new>/")
        return Staged(share_dir / STAGING / "<new>", name, {name: sha256}, len(data))
    _space(share_dir, len(data))
    root = _new_root(share_dir)
    staged = Staged(root, name, {name: sha256}, len(data))
    try:
        fd = os.open(root / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.chmod(root / name, 0o444)
        _write_manifest(staged)
    except BaseException:
        discard(staged)
        raise
    return staged


def discard(staged: Staged) -> None:
    """Remove the staging folder (nap-vm's own tree); never anything else."""
    if fx.DRY_RUN or not staged.root.exists():
        return
    for top, dnames, _ in os.walk(staged.root):  # read-only files sit in writable dirs; dirs need w
        for d in dnames:
            os.chmod(Path(top) / d, 0o755)
    owned.remove(staged.root)


def describe(staged: Staged) -> str:
    sha = next(iter(staged.files.values()), "")
    one = len(staged.files) == 1
    return f"{staged.name} ({staged.size / 2**20:.1f} MB" + (
        f", sha256 {sha[:16]}…)" if one else f", {len(staged.files)} files)"
    )
