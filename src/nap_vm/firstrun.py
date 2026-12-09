# SPDX-License-Identifier: MIT
r"""From ``nap-vm install`` to a usable VM: an explicit, resumable state machine.

The state lives in ``<vm dir>/nap-vm-state.json``; it is written before
anything else in that directory and is the only proof that nap-vm made it
(``created_by``, ``files``). Phases, in order:

``preparing``
    ``nap-vm install`` recorded the directory as its own (with its device and
    inode), and records each file it creates (``files``) before creating it and its
    identity (``ids``: device and inode; size and mtime too for files nap-vm never
    changes again) from the descriptor that created it exclusively; directories it
    makes (``dirs``: the TPM state folder) likewise. Ownership is only ever recorded at
    creation, never inferred later from what sits at a name. A name without an identity
    is ambiguous and treated as not nap-vm's. An install interrupted here is redone
    with ``nap-vm install --iso PATH --retry``, which deletes only files whose
    identity still matches (``nap_vm.safedelete``).
``installing``
    The install VM runs (QEMU pid recorded). Windows Setup, then the first logon
    (guest/oem/vm-firstlogon.ps1): on success it writes C:\OEM\firstlogon.done
    and shuts down; on a failure it writes C:\OEM\firstlogon.failed, shows it in
    Notepad and stays on so you can read it (``nap-vm vm console``).
``installed``
    The install VM's QEMU has exited and no VM runs. ``setup`` refuses to do
    anything before this.
``first-boot-verified``
    On the first normal boot ``setup`` read firstlogon.done through the agent.
    ``.failed``, no marker or no agent stops here with the reason and ``--retry``.
``guest-ready``
    The library disk is ``L:`` (each step reconciled on its own, see
    ``launcher.LIBRARY_INIT_PS``) and the shared folder is mounted; both checked
    in Windows. ``send``/``open`` need this.
``ready``
    App discovery, menu and applet are done.

Every ``setup`` run re-checks from the recorded phase on; nothing is skipped
on a guess.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from nap_vm import safedelete

PHASES = ("preparing", "installing", "installed", "first-boot-verified", "guest-ready", "ready")
STATE_FILE = "nap-vm-state.json"
CREATED_BY = "nap-vm install"
RETRY = "nap-vm install --iso PATH --retry"

FIRSTLOGON_PS = r"""if (Test-Path C:\OEM\firstlogon.failed) { 'failed: ' + ((Get-Content -Raw C:\OEM\firstlogon.failed) -replace '\s+', ' ') }
elseif (Test-Path C:\OEM\firstlogon.done) { 'done' } else { 'missing' }"""


class FirstRunError(RuntimeError):
    pass


def state_path(vm_dir: Path) -> Path:
    return vm_dir / STATE_FILE


def load(vm_dir: Path) -> dict:
    try:
        data = json.loads(state_path(vm_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise FirstRunError(f"{state_path(vm_dir)} is unreadable ({exc})") from exc
    return data if isinstance(data, dict) else {}


def load_valid(vm_dir: Path) -> dict | None:
    """The state only when it really is ``nap-vm install``'s: right marker, known phase,
    a list of plain file names; None otherwise (an empty or foreign file proves nothing)."""
    try:
        data = load(vm_dir)
    except FirstRunError:
        return None
    files = data.get("files")
    ok = (
        isinstance(data.get("ids", {}), dict)
        and isinstance(data.get("dirs", {}), dict)
        and data.get("created_by") == CREATED_BY
        and data.get("phase") in PHASES
        and isinstance(files, list)
        and all(
            isinstance(n, str) and n and "/" not in n and n not in (".", "..", STATE_FILE)
            for n in files
        )
    )
    return data if ok else None


def phase(vm_dir: Path) -> str | None:
    value = load(vm_dir).get("phase")
    return value if value in PHASES else None


def reached(vm_dir: Path, wanted: str) -> bool:
    current = phase(vm_dir)
    return current is not None and PHASES.index(current) >= PHASES.index(wanted)


def _write(vm_dir: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=vm_dir, prefix=".state-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
        os.replace(tmp, state_path(vm_dir))
    finally:
        Path(tmp).unlink(missing_ok=True)


def mark(vm_dir: Path, new_phase: str, **extra: object) -> None:
    """Record ``new_phase`` (atomic). Never moves backwards, except when an install
    (re)starts (``preparing``/``installing``)."""
    from nap_vm import fx

    if new_phase not in PHASES:
        raise ValueError(new_phase)
    if fx.DRY_RUN:
        fx.would(f"record VM phase {new_phase} in {state_path(vm_dir)}")
        return
    data = load(vm_dir)
    current = data.get("phase")
    restart = new_phase in ("preparing", "installing")
    if current in PHASES and not restart and PHASES.index(new_phase) < PHASES.index(current):
        return
    data.setdefault("created_by", CREATED_BY)
    data.setdefault("files", [])
    data.setdefault("ids", {})
    if new_phase == "preparing":
        st = os.stat(vm_dir, follow_symlinks=False)
        data["dir"] = {"dev": st.st_dev, "ino": st.st_ino}
    data.update(extra, phase=new_phase, updated=int(time.time()))
    _write(vm_dir, data)
    fx.log(f"VM phase: {new_phase}")


def add_file(vm_dir: Path, name: str) -> Path:
    """Record ``name`` as created by install BEFORE it is created (crash-safe ownership)."""
    from nap_vm import fx

    data = load(vm_dir)
    if name not in data.setdefault("files", []):
        data["files"].append(name)
        if not fx.DRY_RUN:
            _write(vm_dir, data)
    return vm_dir / name


def create(vm_dir: Path, name: str, mode: int = 0o600) -> int:
    """Create ``vm_dir/name`` exclusively (never through a link, never over a file) and
    record its identity; returns the open write descriptor. Recorded by name first, so a
    crash in between leaves an unidentified (thus not-owned) name, never a lost file."""
    add_file(vm_dir, name)
    dirfd = os.open(vm_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            mode,
            dir_fd=dirfd,
        )
    finally:
        os.close(dirfd)
    _set_id(vm_dir, name, safedelete.Ident.of(os.fstat(fd)).inode())
    return fd


def seal(vm_dir: Path, name: str, fd: int) -> None:
    """Record the full identity (with size and mtime) of a file nap-vm created with
    ``create`` and finished writing through ``fd``: for files nothing changes afterwards."""
    _set_id(vm_dir, name, safedelete.Ident.of(os.fstat(fd)))


def create_from(vm_dir: Path, name: str, src: Path, *, frozen: bool) -> None:
    """``create`` ``name`` and fill it with the bytes of ``src`` (a file a nap-vm step wrote
    into its own private temporary folder); identity from the new file's descriptor."""
    fd = create(vm_dir, name)
    with open(src, "rb") as source, os.fdopen(fd, "wb", closefd=False) as out:
        shutil.copyfileobj(source, out, 1 << 20)
        out.flush()
        os.fsync(fd)
    try:
        if frozen:
            seal(vm_dir, name, fd)
    finally:
        os.close(fd)


def make_dir(vm_dir: Path, name: str) -> Path:
    """Create the directory ``vm_dir/name`` exclusively (mode 0700) and record its identity;
    only files inside a directory recorded this way count as nap-vm's (swtpm's state)."""
    data = load(vm_dir)
    data.setdefault("dirs", {})[name] = None  # by name first: a crash leaves it unproven
    _write(vm_dir, data)
    dirfd = os.open(vm_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.mkdir(name, 0o700, dir_fd=dirfd)
        sub = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd
        )
        try:
            st = os.fstat(sub)
        finally:
            os.close(sub)
    finally:
        os.close(dirfd)
    data = load(vm_dir)
    data["dirs"][name] = {"dev": st.st_dev, "ino": st.st_ino}
    _write(vm_dir, data)
    return vm_dir / name


def owned_dir(vm_dir: Path, name: str) -> safedelete.Ident | None:
    """The recorded identity of a directory nap-vm created, if it is still that directory."""
    data = load_valid(vm_dir)
    rec = safedelete.Ident.from_json(((data or {}).get("dirs") or {}).get(name))
    if rec is None:
        return None
    try:
        st = os.stat(vm_dir / name, follow_symlinks=False)
    except OSError:
        return None
    ok = stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == (rec.dev, rec.ino)
    return rec if ok else None


# What nap-vm may delete inside its own folders, by exact name; anything else there stays.
# swtpm with --tpm2 --tpmstate dir=<dir> (one TPM, number 00, no ",backup" option) writes
# only these: swtpm src/swtpm/swtpm_nvstore.c, SWTPM_NVRAM_GetFilenameForName:
# "tpm2-%02lx.%s", temporary "TMP2-%02lx.%s"; the names from libtpms
# include/libtpms/tpm_nvfilename.h: "permall", "savestate", "volatilestate"; and the lock
# file "%s/.lock" from swtpm src/swtpm/swtpm_nvstore_dir.c, SWTPM_NVRAM_Lock_Dir.
SWTPM_FILES = frozenset(
    {".lock"}
    | {f"{p}-00.{n}" for p in ("tpm2", "TMP2") for n in ("permall", "savestate", "volatilestate")}
)
TPM_DIR = "tpm"
MAKE_DIR = ".nap-vm-make"  # the install media build folder: only the media themselves
OWN_FILES = {TPM_DIR: SWTPM_FILES, MAKE_DIR: frozenset({"unattend.iso"})}


def dir_contents(
    vm_dir: Path, name: str, expected: safedelete.Ident
) -> tuple[list[tuple[Path, safedelete.Ident]], list[Path]]:
    """Scan nap-vm's own folder ``name`` completely before anything is deleted:
    (plain files nap-vm can account for, by exact name, with their identity now;
    every other entry, which is never deleted). NotOurs if the folder is not the one
    nap-vm created."""
    allowed = OWN_FILES.get(name, frozenset())
    dirfd = os.open(vm_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        sub = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd
        )
    finally:
        os.close(dirfd)
    try:
        st = os.fstat(sub)
        if (st.st_dev, st.st_ino) != (expected.dev, expected.ino):
            raise safedelete.NotOurs(f"{vm_dir / name} is not the folder nap-vm created")
        entries = sorted(os.listdir(sub))
    finally:
        os.close(sub)
    ours, others = [], []
    for entry in entries:
        path = vm_dir / name / entry
        ident = None
        if entry in allowed:
            try:
                ident = safedelete.identify(path)  # None for links and anything not plain
            except (safedelete.NotOurs, OSError):
                ident = None
        if ident is None:
            others.append(path)
        else:
            ours.append((path, ident))
    return ours, others


def remove_empty_dir(
    vm_dir: Path, name: str, expected: safedelete.Ident, *, forget: bool = True
) -> None:
    """Remove nap-vm's own folder once it is empty (identity checked through an open fd;
    a folder that still holds anything stays). ``forget``: drop it from the state file
    (retry and normal cleanup); purge passes False so the state marker it previewed is
    not rewritten before it is deleted."""
    dirfd = os.open(vm_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        sub = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd
        )
        try:
            st = os.fstat(sub)
        finally:
            os.close(sub)
        if (st.st_dev, st.st_ino) != (expected.dev, expected.ino):
            raise safedelete.NotOurs(f"{vm_dir / name} is not the folder nap-vm created")
        os.rmdir(name, dir_fd=dirfd)  # fails (and keeps it) if anything is inside
    finally:
        os.close(dirfd)
    if not forget:
        return
    data = load(vm_dir)
    (data.get("dirs") or {}).pop(name, None)
    _write(vm_dir, data)


def clear_dir(vm_dir: Path, name: str, expected: safedelete.Ident) -> tuple[list[Path], list[Path]]:
    """Delete the files nap-vm can account for in its folder ``name`` (scanned first, each
    checked like any deletion) and the folder if nothing else is left; returns
    (deleted, kept). Nothing else in the folder is ever touched."""
    ours, others = dir_contents(vm_dir, name, expected)
    deleted = []
    for path, ident in ours:
        try:
            safedelete.remove(path, ident)
            deleted.append(path)
        except (safedelete.NotOurs, OSError):
            others.append(path)
    if not others:
        remove_empty_dir(vm_dir, name, expected)
    return deleted, others


def _set_id(vm_dir: Path, name: str, ident: safedelete.Ident) -> None:
    from nap_vm import fx

    if fx.DRY_RUN:
        return
    data = load(vm_dir)
    data.setdefault("ids", {})[name] = ident.to_json()
    _write(vm_dir, data)


def owned_ident(vm_dir: Path, name: str) -> safedelete.Ident | None:
    """The identity nap-vm recorded for ``name`` (None: not nap-vm's, or not provably)."""
    data = load_valid(vm_dir)
    if data is None or name not in data["files"]:
        return None
    return safedelete.Ident.from_json(data.get("ids", {}).get(name))


def forget(vm_dir: Path, name: str) -> None:
    data = load(vm_dir)
    if name in data.get("files", []):
        data["files"].remove(name)
    data.get("ids", {}).pop(name, None)
    _write(vm_dir, data)


def dir_matches(vm_dir: Path) -> bool:
    """``vm_dir`` is still the directory install recorded (not a link, same inode)."""
    data = load_valid(vm_dir)
    rec = safedelete.Ident.from_json((data or {}).get("dir"))
    try:
        st = os.stat(vm_dir, follow_symlinks=False)
    except OSError:
        return False
    return (
        rec is not None and (st.st_dev, st.st_ino) == (rec.dev, rec.ino) and not vm_dir.is_symlink()
    )


def record_library(vm_dir: Path, path: Path | None, ident: safedelete.Ident | None) -> None:
    """Remember the library disk nap-vm just created: its path and the identity taken from
    the descriptor that created it (``qemu.ensure_library_image``), never looked up later."""
    from nap_vm import fx

    if path is None or ident is None or fx.DRY_RUN or load_valid(vm_dir) is None:
        return
    data = load(vm_dir)
    data["library"] = {"path": str(path.resolve()), **ident.inode().to_json()}
    _write(vm_dir, data)


def owned_library(vm_dir: Path, path: Path | None) -> safedelete.Ident | None:
    """The recorded identity, when ``path`` is the very file nap-vm created as the library
    disk (same path, device and inode, a plain file); None otherwise."""
    data = load_valid(vm_dir)
    rec = (data or {}).get("library")
    if not isinstance(rec, dict) or path is None or path.is_symlink() or not path.is_file():
        return None
    ident = safedelete.Ident.from_json(rec)
    if ident is None or str(path.resolve()) != rec.get("path"):
        return None
    try:
        return ident if safedelete.check(path, ident) else None
    except safedelete.NotOurs:
        return None


def _qemu_alive(pid: int) -> bool:
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"qemu-system" in cmdline


def install_finished(
    vm_dir: Path,
    *,
    qemu_alive: Callable[[int], bool] | None = None,
    vm_state: Callable[[], str] | None = None,
) -> str:
    """Move ``installing`` -> ``installed`` once the install VM is gone; returns the phase.
    Raises with what to do while Windows is still installing or nothing was installed.
    Changes nothing but the state file, and only on that transition."""
    if vm_state is None:
        from nap_vm.vm import qemu

        vm_state = qemu.state
    qemu_alive = qemu_alive or _qemu_alive
    data = load(vm_dir)
    current = data.get("phase")
    if current is None:
        if (vm_dir / "data.img").exists():
            raise FirstRunError(
                f"{vm_dir} has a VM disk but no {STATE_FILE}: it was not made by `nap-vm install`; "
                "nap-vm only sets up VMs it installed"
            )
        raise FirstRunError("No Windows VM yet: run `nap-vm install --iso PATH` first")
    if current == "preparing":
        raise FirstRunError(
            "The Windows install was interrupted before Windows Setup started. "
            f"Start it again: {RETRY}"
        )
    if current != "installing":
        return current
    pid = int(data.get("install_pid", 0) or 0)
    if pid and qemu_alive(pid):
        raise FirstRunError(
            "Windows is still installing (the install VM is running). It switches itself off "
            "when it is done; then run `nap-vm setup` again. Progress: `nap-vm vm console`; "
            "if it stays on showing a Notepad window, the first logon failed: read it there, "
            f"stop the VM and start over with {RETRY}."
        )
    if vm_state() != "off":
        raise FirstRunError(
            "a VM is running; wait for the install VM to switch off (`nap-vm vm status`)"
        )
    mark(vm_dir, "installed")
    return "installed"


def check_first_logon(exec_ps: Callable[[str], str]) -> None:
    """On the first normal boot: the guest's first logon must have finished without failures."""
    out = exec_ps(FIRSTLOGON_PS).strip()
    if out == "done":
        return
    if out.startswith("failed:"):
        raise FirstRunError(
            f"the Windows first logon reported failures:{out[7:]} "
            f"(log: C:\\nap-vm-firstlogon.log). Start over with {RETRY}"
        )
    raise FirstRunError(
        "the Windows first logon did not finish (no C:\\OEM\\firstlogon.done). "
        f"Check `nap-vm vm console`; start over with {RETRY}"
    )


def guest_check_ps(letters: list[str]) -> str:
    return (
        "; ".join(
            f"if (-not (Test-Path '{x}:\\')) {{ throw '{x}: is not available' }}" for x in letters
        )
        + "; 'ok'"
    )


def prepare_guest(cfg, exec_ps: Callable[[str], str] | None = None) -> list[str]:  # noqa: ANN001
    """Library disk as L: (each step reconciled, so a retry finishes a half-done one) and the
    shares at their letters, then checked. Idempotent; needs the agent link."""
    from nap_vm.vm import launcher, qemu

    if exec_ps is None:
        from nap_vm.desktop.open import _exec as exec_ps
    lines = []
    letters = [s.letter for s in qemu.shares(cfg)]
    if qemu.library_disk_path(cfg) is not None:
        lines.append(launcher.ensure_library_disk(cfg) or "library disk L: present")
        letters.append("L")
    lines.append(launcher.ensure_shares(cfg))
    if exec_ps(guest_check_ps(letters)).strip() != "ok":
        raise FirstRunError(f"Windows does not show {', '.join(x + ':' for x in letters)}")
    return [line for line in lines if line]
