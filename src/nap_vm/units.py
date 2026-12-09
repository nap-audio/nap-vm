# SPDX-License-Identifier: MIT
"""The absolute ``nap-vm`` command and how to write it into unit and desktop files.

Launchers and systemd run entries with a minimal PATH, so every generated
``Exec=``/``ExecStart=`` line names the command by its absolute path, encoded
for the file it goes into: systemd's quoting (``%`` and ``$`` doubled) or the
freedesktop Exec grammar (reserved characters quoted, ``%`` doubled, then the
desktop-file string escaping of backslashes).
"""

from __future__ import annotations

import os
from pathlib import Path

from nap_vm.paths import bin_dir

# Characters that force double quotes in a desktop-entry Exec argument
# (freedesktop desktop-entry spec, "The Exec key").
_DESKTOP_RESERVED = set(" \t\n\"'\\><~|&;$*?#()`")


def nap_vm_exe() -> Path:
    """The installed ``nap-vm`` command: ``$NAP_VM_SELF`` (set by the wrapper install.sh
    writes) when absolute, else ``~/.local/bin/nap-vm``."""
    self_path = os.environ.get("NAP_VM_SELF", "")
    if self_path and os.path.isabs(self_path):
        return Path(self_path)
    return bin_dir() / "nap-vm"


def nap_vmd_exe() -> Path:
    return bin_dir() / "nap-vmd"


def _no_controls(value: str) -> str:
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError(f"control character in {value!r}: cannot be written into a launcher")
    return value


def systemd_arg(value: str) -> str:
    """One argument for ``ExecStart=`` (systemd.syntax quoting and specifier escaping)."""
    _no_controls(value)
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped.replace("%", "%%").replace("$", "$$") + '"'


def desktop_arg(value: str) -> str:
    """One argument for a desktop entry's ``Exec=`` value, file-encoded."""
    _no_controls(value)
    if any(c in _DESKTOP_RESERVED for c in value):
        inner = "".join("\\" + c if c in '"`$\\' else c for c in value)
        value = f'"{inner}"'
    value = value.replace("%", "%%")
    # The Exec value is a desktop-file "string": a backslash is written as \\.
    return value.replace("\\", "\\\\")


def desktop_exec(*args: str, field_code: str = "") -> str:
    """``Exec=`` value: the absolute nap-vm command, fixed ``args`` and an optional field code."""
    parts = [desktop_arg(str(nap_vm_exe())), *(desktop_arg(a) for a in args)]
    if field_code:
        parts.append(field_code)
    return " ".join(parts)


def render_desktop_template(text: str) -> str:
    """A bundled desktop template with every ``Exec=nap-vm ARGS [FIELD]`` line rewritten to
    the absolute, encoded command."""
    out = []
    for line in text.splitlines():
        if line.startswith("Exec=nap-vm "):
            words = line.removeprefix("Exec=nap-vm ").split()
            field = words.pop() if words and words[-1].startswith("%") else ""
            line = "Exec=" + desktop_exec(*words, field_code=field)
        out.append(line)
    return "\n".join(out) + "\n"


def render_unit(template: str) -> str:
    """A unit file template with ``@NAP_VM@``/``@NAP_VMD@`` replaced by quoted absolute paths."""
    return template.replace("@NAP_VM@", systemd_arg(str(nap_vm_exe()))).replace(
        "@NAP_VMD@", systemd_arg(str(nap_vmd_exe()))
    )
