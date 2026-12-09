# SPDX-License-Identifier: MIT
"""Delete a file only if it is still the very file nap-vm means (review R3-B2).

A name proves nothing: between a check and an ``unlink`` someone may restore a
backup, swap a disk image or put a link there. ``remove`` therefore

Every deletion: lstat semantics only (no link followed), a regular file with exactly
one link (``st_nlink == 1``: a hard link elsewhere makes it someone else's file too),
the exact name, the identity recorded at creation. In detail, ``remove``

1. opens the parent directory (``O_DIRECTORY | O_NOFOLLOW``) and, relative to that
   descriptor, the entry itself with ``O_NOFOLLOW | O_NONBLOCK``; ``fstat`` on that
   open file must match the expected identity (a regular file, same device and inode,
   and, where given, the same size and ``mtime_ns``);
2. renames the entry into a new private quarantine folder next to it (mode 0700,
   relative to the directory descriptor, so the name and the checked file cannot drift
   apart: whatever sat at the name is what moved);
3. checks the moved file again; only a match is unlinked (relative to the quarantine
   descriptor). On a mismatch the file goes back to its name (only if that name is
   still free) and nothing is deleted.

Identity = (dev, ino) for files that change after nap-vm created them (disk images,
firmware variables), (dev, ino, size, mtime_ns) when the caller has a snapshot that
must still hold, e.g. what a confirmation prompt showed.
"""

from __future__ import annotations

import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_ENTRY = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
QUARANTINE_PREFIX = ".nap-vm-delete-"


class NotOurs(RuntimeError):
    """The file at the name is not the one nap-vm expected; it was left in place."""


@dataclass(frozen=True)
class Ident:
    dev: int
    ino: int
    size: int | None = None
    mtime_ns: int | None = None

    @classmethod
    def of(cls, st: os.stat_result) -> Ident:
        return cls(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    def inode(self) -> Ident:
        return Ident(self.dev, self.ino)

    def matches(self, st: os.stat_result) -> bool:
        return (
            stat.S_ISREG(st.st_mode)
            and st.st_nlink == 1  # a second name: also someone else's file; never deleted
            and (st.st_dev, st.st_ino) == (self.dev, self.ino)
            and (self.size is None or st.st_size == self.size)
            and (self.mtime_ns is None or st.st_mtime_ns == self.mtime_ns)
        )

    def to_json(self) -> dict:
        return {"dev": self.dev, "ino": self.ino, "size": self.size, "mtime_ns": self.mtime_ns}

    @classmethod
    def from_json(cls, data: object) -> Ident | None:
        if not isinstance(data, dict):
            return None
        try:
            return cls(int(data["dev"]), int(data["ino"]), data.get("size"), data.get("mtime_ns"))
        except (KeyError, TypeError, ValueError):
            return None


def _stat_entry(dirfd: int, name: str) -> os.stat_result | None:
    try:
        fd = os.open(name, _ENTRY, dir_fd=dirfd)
    except FileNotFoundError:
        return None
    except OSError as exc:  # ELOOP: a symlink; ENXIO etc.: not a plain file
        raise NotOurs(f"{name}: not a plain file ({exc.strerror})") from exc
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def identify(path: Path) -> Ident | None:
    """The full identity of the regular file at ``path`` (never through a link), or None."""
    dirfd = os.open(path.parent, _DIR)
    try:
        st = _stat_entry(dirfd, path.name)
    finally:
        os.close(dirfd)
    if st is None or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None  # links, other types and files with a second name are never selected
    return Ident.of(st)


def check(path: Path, expected: Ident) -> Ident:
    """The current full identity, if it still matches ``expected``; else NotOurs."""
    try:
        dirfd = os.open(path.parent, _DIR)
    except OSError as exc:
        raise NotOurs(f"{path.parent}: {exc.strerror}") from exc
    try:
        st = _stat_entry(dirfd, path.name)
    finally:
        os.close(dirfd)
    if st is None or not expected.matches(st):
        raise NotOurs(f"{path} is not the file nap-vm created (or it changed since); left in place")
    return Ident.of(st)


def _before_rename(dirfd: int, name: str) -> None:
    """Test hook: called between the first check and the move (no-op)."""


def remove(path: Path, expected: Ident) -> None:
    """Delete ``path`` only if it is ``expected``; raises NotOurs (and deletes nothing) otherwise.
    A missing file is not an error."""
    name = path.name
    dirfd = os.open(path.parent, _DIR)
    try:
        st = _stat_entry(dirfd, name)
        if st is None:
            return
        if not expected.matches(st):
            raise NotOurs(
                f"{path} is not the file nap-vm created (or it changed since); left in place"
            )
        _before_rename(dirfd, name)
        qname = QUARANTINE_PREFIX + secrets.token_hex(8)
        os.mkdir(qname, 0o700, dir_fd=dirfd)
        qfd = os.open(qname, _DIR, dir_fd=dirfd)
        try:
            os.rename(name, name, src_dir_fd=dirfd, dst_dir_fd=qfd)
            moved = _stat_entry(qfd, name)
            if moved is not None and expected.matches(moved):
                os.unlink(name, dir_fd=qfd)
                return
            # Not ours after all: put it back under its name, never over another file.
            try:
                os.link(name, name, src_dir_fd=qfd, dst_dir_fd=dirfd, follow_symlinks=False)
            except FileExistsError as exc:
                raise NotOurs(
                    f"{path} changed while it was being deleted; the file found there was "
                    f"moved to {path.parent / qname / name} and left alone"
                ) from exc
            os.unlink(name, dir_fd=qfd)
            raise NotOurs(f"{path} changed while it was being deleted; left in place")
        finally:
            os.close(qfd)
            try:
                os.rmdir(qname, dir_fd=dirfd)
            except OSError:
                pass  # still holds a file we refused to delete (reported above)
    finally:
        os.close(dirfd)


def create_copy(dest: Path, src: Path) -> Ident:
    """Create ``dest`` exclusively (relative to its parent's descriptor, never through a
    link, never over a file), fill it with ``src`` and return the identity of the new file
    from its own descriptor: proof that this file is the one nap-vm made."""
    dirfd = os.open(dest.parent, _DIR)
    try:
        fd = os.open(
            dest.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dirfd,
        )
    finally:
        os.close(dirfd)
    with open(src, "rb") as source, os.fdopen(fd, "wb") as out:
        while chunk := source.read(1 << 20):
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
        return Ident.of(os.fstat(out.fileno()))
