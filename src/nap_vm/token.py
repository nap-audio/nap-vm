# SPDX-License-Identifier: MIT
"""Host-side bearer token for the guest agent.

The same token is read by ``nap-vmd`` (``~/.config/nap-vm/agent_token.txt``)
and by the Rust guest agent inside Windows (``C:\\OEM\\agent_token.txt``,
staged onto the install media or copied into the guest at first logon).
"""

from __future__ import annotations

import os
import secrets
import tempfile
from pathlib import Path

from nap_vm.paths import config_dir

_TOKEN_FILENAME = "agent_token.txt"
_TOKEN_BYTES = 32


def token_path() -> Path:
    """Return the host-side token file path: ~/.config/nap-vm/agent_token.txt."""
    return config_dir() / _TOKEN_FILENAME


def _atomic_write_token(path: Path, token: str) -> None:
    """Write *token* to *path* atomically with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=".agent-token-", suffix=".tmp")
    fd_closed = False
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, token.encode("ascii"))
        os.fsync(fd)
        os.close(fd)
        fd_closed = True
        os.replace(tmp_path, str(path))
    except Exception:
        if not fd_closed:
            os.close(fd)
        Path(tmp_path).unlink(missing_ok=True)
        raise


def ensure_agent_token() -> str:
    """Generate or load the host-side agent token.

    Returns the token as a hex string. Creates the file with mode 0600 if
    missing. If the file exists with a wrong mode, re-applies 0600 in place.
    Idempotent: subsequent calls return the same token.
    """
    path = token_path()
    if path.exists():
        existing = path.read_text(encoding="ascii").strip()
        # Re-apply 0600 in case it was created with wrong perms previously; fail closed
        # when the file cannot be made private.
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _require_private(path)
        if existing:
            return existing
        # Empty file: regenerate.

    token = secrets.token_hex(_TOKEN_BYTES)
    _atomic_write_token(path, token)
    _require_private(path)
    return token


def _require_private(path: Path) -> None:
    st = os.stat(path)
    if st.st_mode & 0o077 or st.st_uid != os.getuid():
        raise RuntimeError(
            f"{path} must be private to you (mode 0600, owned by you), it is "
            f"{oct(st.st_mode & 0o777)}; nap-vm will not use a readable agent token"
        )
