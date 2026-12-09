# SPDX-License-Identifier: MIT
"""Opt-in: offer downloaded Windows installers for installation inside the VM.

Off unless ``[auto_install] enabled = true`` (``nap-vm install`` asks). A
systemd path unit watches one folder (``watch_dir``: nap-vm's shared folder by
default; ``~/Downloads`` only if you set it) and runs ``nap-vm watch --once`` when it changes. For each
new ``.exe``/``.msi`` that has finished downloading, nap-vm first copies the
file into a private staging folder (``nap_vm.transfer``: no symlinks, regular
files only, content must really be an .exe/.msi), then a notification asks
"Install in Windows?" showing the name, size and SHA-256 of that copy. Only a
click on Install sends exactly those staged bytes into the VM, where their
SHA-256 is checked again before the installer starts. A file that changes
after the question is not what runs. Nothing is ever executed on the Linux
host, and every file is asked about once.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from nap_vm import fx, owned, transfer
from nap_vm.paths import bundle_dir, state_dir, systemd_user_dir
from nap_vm.units import render_unit

if TYPE_CHECKING:
    from nap_vm.transfer import Staged

EXTENSIONS = (".exe", ".msi")
# Browsers write here first and rename when done.
PARTIAL_SUFFIXES = (".part", ".crdownload", ".download", ".tmp")
SETTLE_S = 3.0
MAX_WAITS = 40  # up to two minutes for a download to finish after the path unit fired
UNITS = ("nap-vm-watch.service", "nap-vm-watch.path")


def watch_dir(cfg) -> Path:  # noqa: ANN001 - Config
    """``[auto_install] watch_dir`` (absolute, e.g. ~/Downloads: your explicit choice) or the
    shared folder. Any folder works: installers are copied (staged) before anything else."""
    from nap_vm.vm import qemu

    if not cfg.auto_install.watch_dir:
        return qemu.downloads_share(cfg)
    path = Path(cfg.auto_install.watch_dir).expanduser()
    if not path.is_absolute():
        raise RuntimeError(f"[auto_install] watch_dir must be absolute, not {path}")
    return path


def seen_path() -> Path:
    return state_dir() / "watch-seen.json"


def load_seen() -> dict[str, list[int]]:
    try:
        data = json.loads(seen_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_seen(seen: dict[str, list[int]]) -> None:
    if fx.DRY_RUN:
        return
    path = seen_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(seen, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _stamp(path: Path) -> list[int]:
    st = path.stat()
    return [st.st_size, st.st_mtime_ns]


def candidates(
    folder: Path, seen: dict[str, list[int]], now: float | None = None
) -> tuple[list[Path], list[Path]]:
    """(ready, settling): new Windows installers directly in ``folder`` (no subfolders, no
    symlinks); ``settling`` ones were written in the last few seconds or are still downloading."""
    now = time.time() if now is None else now
    out: list[Path] = []
    settling: list[Path] = []
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return [], []
    names = {p.name for p in entries}
    for path in entries:
        if path.suffix.lower() not in EXTENSIONS or path.is_symlink() or not path.is_file():
            continue
        stamp = _stamp(path)
        if seen.get(str(path)) == stamp:
            continue
        if any(path.name + s in names for s in PARTIAL_SUFFIXES) or stamp[0] == 0:
            settling.append(path)  # still downloading / empty
        elif now - stamp[1] / 1e9 < SETTLE_S:
            settling.append(path)  # still being written
        else:
            out.append(path)
    return out, settling


def _markup_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def ask(staged: Staged) -> bool:
    """A notification with Install / Not now buttons; True only on an explicit Install click."""
    sha = staged.files.get(staged.name, "")
    body = (
        f"{staged.size / 2**20:.1f} MB, SHA-256 {sha[:16]}…\n"
        "It runs inside the Windows VM, never on Linux."
    )
    argv = [
        "notify-send", "--app-name=nap-vm", "--icon=nap-vm", "--wait",
        "--action=install=Install in Windows", "--action=skip=Not now",
        f"Install {_markup_escape(staged.name)} in Windows?", _markup_escape(body),
    ]  # fmt: skip
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:  # no action support: tell the user how instead of guessing
        subprocess.run(
            ["notify-send", "--app-name=nap-vm", f"New Windows installer: {_markup_escape(staged.name)}",
             "Install it in the VM with: nap-vm send --run <the file>"],
            check=False, capture_output=True,
        )  # fmt: skip
        return False
    return done.stdout.strip() == "install"


def _stage_one(path: Path, cfg) -> Staged:  # noqa: ANN001 - Config
    from nap_vm.vm import launcher, qemu

    share = qemu.shares(cfg)[0]
    launcher.ensure_share(cfg)
    staged = transfer.stage(
        path, share.dir.resolve(), max_bytes=cfg.transfer.max_bytes(), max_files=1
    )
    with staged.item.open("rb") as handle:
        head = handle.read(8)
    if not transfer.kind_ok(staged.name, head):
        transfer.discard(staged)
        raise transfer.TransferError(f"{path.name}: not really a {path.suffix} file; not offered")
    return staged


def once(
    cfg,  # noqa: ANN001 - Config
    *,
    prompt: Callable[[Staged], bool] = ask,
    deliver: Callable[..., list[str]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """One scan of ``watch_dir``: stage each new installer, ask about exactly that copy,
    send the accepted ones (``nap_vm.desktop.send.send_staged``)."""
    if not cfg.auto_install.enabled:
        return ["auto-install is off ([auto_install] enabled = false)"]
    from nap_vm.vm import qemu

    if deliver is None:
        from nap_vm.desktop.send import send_staged

        deliver = send_staged
    folder = watch_dir(cfg)
    seen = load_seen()
    lines: list[str] = []
    ready, settling = candidates(folder, seen)
    for _ in range(MAX_WAITS):  # the path unit fires on the rename; wait for the file to settle
        if not settling or fx.DRY_RUN:
            break
        sleep(SETTLE_S)
        ready, settling = candidates(folder, seen)
    for path in ready:
        seen[str(path)] = _stamp(path)
        save_seen(seen)  # asked once, even if what follows fails
        if fx.DRY_RUN:
            lines.append(f"would stage {path.name} and ask: install it in Windows?")
            continue
        try:
            staged = _stage_one(path, cfg)
        except (transfer.TransferError, OSError) as exc:
            fx.log(f"watch: not offered {path}: {exc}")
            lines.append(f"not offered: {exc}")
            continue
        try:
            accepted = prompt(staged)
        except BaseException:
            transfer.discard(staged)
            raise
        if accepted:
            fx.log(f"watch: user accepted {path} sha256 {staged.files.get(staged.name)}")
            lines += deliver(staged, qemu.shares(cfg)[0], cfg, run=True)  # discards the staging
        else:
            transfer.discard(staged)
            fx.log(f"watch: user declined {path}")
            lines.append(f"skipped {path.name}")
    return lines


def install_units(cfg) -> list[str]:  # noqa: ANN001 - Config
    """Write and enable the path/service unit pair (only with auto-install on)."""
    folder = watch_dir(cfg)
    if "\n" in str(folder):
        raise RuntimeError("the watch folder name contains a newline")
    for name in UNITS:
        template = (bundle_dir() / "data" / "systemd" / name).read_text(encoding="utf-8")
        text = render_unit(template).replace("@WATCH_DIR@", str(folder).replace("%", "%%"))
        owned.write_text(systemd_user_dir() / name, text)
    fx.run(["systemctl", "--user", "daemon-reload"], check=False)
    fx.run(
        ["systemctl", "--user", "enable", "--now", "nap-vm-watch.path"], why="watch for installers"
    )
    return [f"watching {folder} for .exe/.msi (asks before each install)"]


def remove_units() -> None:
    if any((systemd_user_dir() / n).exists() for n in UNITS):
        fx.run(["systemctl", "--user", "disable", "--now", "nap-vm-watch.path"], check=False)
    for name in UNITS:
        owned.remove(systemd_user_dir() / name)


def enabled_on_disk() -> bool:
    return os.path.exists(systemd_user_dir() / "nap-vm-watch.path")
