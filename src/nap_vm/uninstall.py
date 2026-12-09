# SPDX-License-Identifier: MIT
"""``nap-vm uninstall``: take nap-vm off this computer, keep Windows unless asked.

Order: stop the VM and the units, take nap-vm's block out of the Omarchy menu,
remove every file/link nap-vm recorded as its own (``nap_vm.owned``; edited
or foreign files are left and listed), the cache, the state, the config (only
after a yes), and last the ``nap-vm`` command itself (install.sh's record).

The VM disk holds your Windows installation and plugin licences, so it stays
unless ``--purge`` is given AND you type the confirmation word.
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from nap_vm import fx, owned, safedelete
from nap_vm.paths import (
    bundle_dir,
    cache_dir,
    config_dir,
    data_dir,
    state_dir,
    systemd_user_dir,
)

CONFIRM_WORD = "delete-windows"
USER_UNITS = ("nap-vm-watch.path", "nap-vm-watch.service", "nap-vmd.service", "nap-vm.service")
CONFIG_FILES = ("config", "agent_token.txt", "omarchy.json")
STATE_FILES = ("watch-seen.json", "log", "owned.json")


def _stop_everything(cfg) -> None:  # noqa: ANN001 - Config
    from nap_vm.vm import qemu

    if not fx.DRY_RUN and qemu.state() != "off":
        fx.say("Stopping Windows (ACPI shutdown, up to 2 minutes)…")
        qemu.stop(wait_unit=True)
    present = [u for u in USER_UNITS if (systemd_user_dir() / u).exists()]
    if present:
        fx.run(["systemctl", "--user", "disable", "--now", *present], check=False,
               why="stop nap-vm's user units")  # fmt: skip


@dataclass(frozen=True)
class Target:
    """A file ``--purge`` may delete, with the identity the preview showed (device, inode,
    size, mtime): it is deleted only if that identity still holds at the deletion."""

    path: Path
    ident: safedelete.Ident
    folder: bool = False  # nap-vm's own folder (the TPM state): its plain files go with it


def _target(path: Path, recorded: safedelete.Ident | None) -> Target | None:
    if recorded is None:
        return None
    try:
        return Target(path, safedelete.check(path, recorded))
    except safedelete.NotOurs:
        return None


def vm_files(vm_dir: Path, library: Path | None) -> tuple[list[Target], Target | None]:
    """(files ``--purge`` deletes in the VM directory, an external library disk or None).

    Only what ``nap-vm install`` recorded as created by itself, by identity: a valid state
    file in the directory it recorded, each file with the device and inode recorded when
    nap-vm created it (``firstrun``), the library disk by path AND identity, never through
    a symlink. A configured path or a name alone proves nothing; a file replaced since
    (a restored backup, another disk) is not selected. A recorded library disk outside
    the VM directory is returned separately: it needs its own confirmation."""
    from nap_vm import firstrun

    state = firstrun.load_valid(vm_dir)
    if state is None or not firstrun.dir_matches(vm_dir):
        return [], None
    inside = []
    for name in state["files"]:
        target = _target(vm_dir / name, firstrun.owned_ident(vm_dir, name))
        if target is not None:
            inside.append(target)
    folders = []
    for name in state.get("dirs") or {}:
        ident = firstrun.owned_dir(vm_dir, name)
        if ident is None:
            continue
        try:
            ours, others = firstrun.dir_contents(vm_dir, name, ident)
        except (safedelete.NotOurs, OSError):
            continue
        inside += [Target(path, file_ident) for path, file_ident in ours]
        if not others:  # the folder goes only when nothing else is in it
            folders.append(Target(vm_dir / name, ident, folder=True))
    inside += folders  # after their files
    marker = safedelete.identify(firstrun.state_path(vm_dir))
    if marker is not None:
        inside.append(Target(firstrun.state_path(vm_dir), marker))
    external = None
    recorded = firstrun.owned_library(vm_dir, library) if library is not None else None
    target = _target(library, recorded) if library is not None else None
    if target is not None:
        if library.resolve().parent == vm_dir.resolve():
            inside.append(target)
        else:
            external = Target(library.resolve(), target.ident)
    return inside, external


def _blocks(path: Path) -> int:
    """Disk use by lstat only: links are counted as themselves, never followed."""
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode):
        with os.scandir(path) as entries:
            return st.st_blocks + sum(_blocks(Path(e.path)) for e in entries)
    return st.st_blocks


def _size(target: Target | Path) -> str:
    path = target.path if isinstance(target, Target) else target
    try:
        return f"{_blocks(path) * 512 / 2**30:.1f} GiB on disk"
    except OSError as exc:
        return f"size unknown: {exc.strerror}"


def unproven(
    vm_dir: Path, selected: list[Target], library: Path | None, external: Target | None = None
) -> list[Path]:
    """Files and folders at the names nap-vm uses whose origin is not proven (no identity
    recorded at creation, a link, a second hard link, or something else there now): never
    deleted automatically. Listed by their own path; nothing here is ever resolved."""
    from nap_vm import firstrun
    from nap_vm.vm.install import CREATES, VM_FILES

    chosen = {t.path for t in selected}
    state = firstrun.load(vm_dir) if os.path.lexists(firstrun.state_path(vm_dir)) else {}
    owned_dirs = {d for d in state.get("dirs") or {} if firstrun.owned_dir(vm_dir, d) is not None}
    names = {*VM_FILES, *CREATES, "windows.tpm", *(state.get("files") or [])}
    names |= set(state.get("dirs") or {})
    names -= owned_dirs
    out = [vm_dir / n for n in sorted(names) if os.path.lexists(vm_dir / n)]
    for name in sorted(owned_dirs):
        try:
            _, others = firstrun.dir_contents(vm_dir, name, firstrun.owned_dir(vm_dir, name))
        except (safedelete.NotOurs, OSError):
            continue
        out += others
    out = [p for p in out if p not in chosen]
    # The library disk: its own check, separate from the entries above.
    if library is not None and os.path.lexists(library) and library not in chosen:
        # external.path was resolved once already, so resolving here cannot loop
        if external is None or external.path not in (library, library.resolve()):
            out.append(library)
    return out


def run(
    cfg,  # noqa: ANN001 - Config
    *,
    purge: bool = False,
    remove_config: bool | None = None,
    ask: Callable[[str], str] = input,
    remove_command: bool = True,
) -> int:
    from nap_vm.omarchy.menu import remove_menu_block
    from nap_vm.omarchy.plugin import remove_plugin
    from nap_vm.vm import qemu

    vm_dir = cfg.vm.vm_dir()
    library = qemu.library_disk_path(cfg)
    purge_files: list[Target] = []
    external: Target | None = None
    if purge and not fx.DRY_RUN and qemu.state() != "off":
        print("--purge: Windows is running. Stop it first (nap-vm off), then run this again.")
        return 1
    if purge:
        purge_files, external = vm_files(vm_dir, library)
        if not purge_files and (vm_dir / "data.img").exists():
            print(
                f"--purge: {vm_dir} is not marked as made by nap-vm install; nothing will be deleted there."
            )
        print(
            "--purge would delete these files:"
            if purge_files
            else "--purge: no VM files to delete."
        )
        for target in purge_files:
            if target.folder:
                print(f"  {target.path}/ (the folder, once the files above are gone)")
            else:
                print(f"  {target.path} ({_size(target)})")
        if external:
            print(
                f"  and, only if you confirm it separately: {external.path} ({_size(external)}), "
                f"outside {vm_dir}"
            )
        others = unproven(vm_dir, purge_files, library, external)
        if others:
            print("not proven to be nap-vm's, delete by hand if you want (--purge leaves them):")
            for path in others:
                print(f"  {path} ({_size(path)})")
        if fx.DRY_RUN:
            fx.say(f"--purge: would ask you to type {CONFIRM_WORD!r} before deleting them")
            purge_files, external = [], None
        elif purge_files or external:
            try:
                answer = ask(
                    "These hold Windows, your installed plugins and licences. "
                    f"Type {CONFIRM_WORD} to confirm: "
                ).strip()
            except EOFError:
                answer = ""  # no terminal: never confirmed
            if answer != CONFIRM_WORD:
                print("Not confirmed: nothing was removed.")
                return 1
            if external:
                try:
                    again = ask(
                        f"Delete {external.path} too? Type its file name ({external.path.name}) "
                        "to confirm: "
                    )
                except EOFError:
                    again = ""
                if again.strip() != external.path.name:
                    print(f"kept {external.path}")
                    external = None

    _stop_everything(cfg)
    try:
        remove_menu_block()
    except ValueError as exc:
        fx.say(f"left the Omarchy menu alone: {exc}")
    remove_plugin()
    skipped = []
    for path in reversed(owned.paths()):
        outcome = owned.remove(path)
        if outcome.startswith("skipped"):
            skipped.append(f"{path} ({outcome})")
    fx.run(["systemctl", "--user", "daemon-reload"], check=False)

    # The download cache, the build directory and discovered app data are recorded in the
    # manifest like every other file (removed above when unchanged); anything else there
    # is yours and stays, with the directories that hold it.
    for folder in (cache_dir(), data_dir() / "apps", data_dir() / "discovered"):
        _rmdir(folder)

    for target in [*purge_files, *([external] if external else [])]:
        try:
            if target.folder:
                from nap_vm import firstrun

                firstrun.remove_empty_dir(
                    target.path.parent, target.path.name, target.ident, forget=False
                )
            else:
                safedelete.remove(target.path, target.ident)
        except (safedelete.NotOurs, OSError) as exc:
            fx.say(f"kept {target.path}: it changed since the list above ({exc})")
            continue
        fx.say(f"deleted {target.path}")
    if purge_files:
        _rmdir(vm_dir)
        if vm_dir.exists():
            fx.say(f"kept {vm_dir}: it holds files nap-vm did not create")
    elif (vm_dir / "data.img").exists():
        fx.say(f"kept your Windows VM in {vm_dir} (delete it with: nap-vm uninstall --purge)")

    if remove_config is None:
        if fx.DRY_RUN:
            fx.say(f"would ask whether to delete your config in {config_dir()}")
            remove_config = False
        elif ask is input and not sys.stdin.isatty():
            remove_config = False  # nobody to ask: keep it
        else:
            remove_config = ask(
                f"Also delete your config in {config_dir()}? [y/N] "
            ).strip().lower() in ("y", "yes")
    if remove_config and os.path.islink(config_dir()):
        # A redirected config folder (e.g. into a dotfiles repo): never deleted through.
        fx.say(
            f"kept your config in {config_dir()}: it is a link to {os.readlink(config_dir())}; "
            "nap-vm never deletes through a link (not proven to be nap-vm's)"
        )
    elif remove_config:
        for name in CONFIG_FILES:
            path = config_dir() / name
            if _plain(path):
                if fx.DRY_RUN:
                    fx.would(f"delete {path}")
                elif _remove_plain(path):
                    fx.say(f"deleted {path}")
            elif os.path.lexists(path):
                fx.say(f"kept {path}: a link, or a file with another hard link")
        if not fx.DRY_RUN:
            _rmdir(config_dir())
    elif config_dir().exists():
        fx.say(f"kept your config in {config_dir()}")

    fx.say("nap-vm changed no groups and no system services, so there is nothing to revert there.")
    for line in skipped:
        fx.say(f"left in place: {line}")
    if not fx.DRY_RUN:
        fx.LOGGING = False  # the log goes with the state
        for name in STATE_FILES:
            path = state_dir() / name
            if _plain(path):
                _remove_plain(path)
        _rmdir(state_dir())
        _rmdir(data_dir())  # only when empty: a kept VM keeps it

    script = bundle_dir() / "uninstall.sh"
    if remove_command and script.is_file():
        fx.run([str(script), *(["--dry-run"] if fx.DRY_RUN else [])], check=False,
               why="remove the nap-vm command (install.sh's record)")  # fmt: skip
    return 0


def _plain(path: Path) -> bool:
    """lstat only: a regular file with exactly one link (never a link, never shared), in a
    folder that is not itself a link."""
    try:
        if os.path.islink(path.parent):
            return False
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _remove_plain(path: Path) -> bool:
    """Delete nap-vm's own config/state file by its exact name, re-checked right before the
    unlink (safedelete: lstat, one link, the identity just seen)."""
    try:  # per item: one entry that cannot be checked never stops the rest
        ident = safedelete.identify(path)
        if ident is None:
            return False
        safedelete.remove(path, ident)
    except (safedelete.NotOurs, OSError) as exc:
        fx.say(f"kept {path}: {exc}")
        return False
    return True


def _rmdir(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass
