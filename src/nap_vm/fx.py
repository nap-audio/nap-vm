# SPDX-License-Identifier: MIT
"""Side effects in one place: the dry-run switch, the log, commands and sudo.

Every command nap-vm runs that changes something goes through ``run`` (or
``sudo``). With ``dry_run`` on they are printed, never executed. Every call is
appended to ``~/.local/state/nap-vm/log`` (dry-runs too, marked as such), so
troubleshooting can read what happened in which order.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
from typing import Any

from nap_vm.paths import state_dir

DRY_RUN = False
LOGGING = True


def set_dry_run(value: bool) -> None:
    global DRY_RUN
    DRY_RUN = bool(value)


def log(message: str) -> None:
    """Append one line to the log; a log that cannot be written never stops a command."""
    if not LOGGING:
        return
    if DRY_RUN:
        message = f"[dry-run] {message}"
    try:
        path = state_dir() / "log"
        if not DRY_RUN:
            path.parent.mkdir(parents=True, exist_ok=True)
        elif not path.parent.is_dir():
            return  # a dry-run creates nothing, not even the log
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
    except OSError:
        pass


def say(message: str) -> None:
    """A line for the user (stdout) that also lands in the log."""
    print(message)
    log(message)


def would(message: str) -> None:
    """Report an action: ``would ...`` in a dry-run, the plain action otherwise."""
    say(f"would {message}" if DRY_RUN else message)


def quote(argv: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(a)) for a in argv)


def run(
    argv: Sequence[str], *, why: str = "", check: bool = True, **kwargs: Any
) -> subprocess.CompletedProcess[str] | None:
    """Run ``argv`` (never through a shell). Dry-run: print it and return None."""
    line = quote(argv) + (f"   # {why}" if why else "")
    if DRY_RUN:
        say(f"would run: {line}")
        return None
    log(f"run: {line}")
    kwargs.setdefault("text", True)
    try:
        return subprocess.run(list(argv), check=check, **kwargs)
    except FileNotFoundError:
        if check:
            raise RuntimeError(
                f"{argv[0]} is not installed (needed to {why or 'continue'})"
            ) from None
        log(f"skipped, not installed: {argv[0]}")
        return None


def sudo(argv: Sequence[str], *, why: str) -> subprocess.CompletedProcess[str] | None:
    """Run ``argv`` as root through sudo; says why first. Only for package installs."""
    if not why:
        raise ValueError("every sudo call needs a reason")
    print(f"sudo needed: {why}", file=sys.stderr)
    return run(["sudo", *argv], why=why)
