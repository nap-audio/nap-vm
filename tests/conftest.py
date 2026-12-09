# SPDX-License-Identifier: MIT
"""Shared pytest configuration: every test runs in its own HOME/XDG tree with
fakes for the host pieces (OVMF, virtiofsd) and nap-vm's dry-run switch reset.

Unix sockets (``XDG_RUNTIME_DIR``) live under a short private directory in /tmp:
a socket path may be at most 107 bytes, and pytest's own temp paths below a deep
TMPDIR are longer. The desktop bus points nowhere, so no test can reach a real
notification daemon. The host counts as x86_64 unless a test says otherwise
(``deps.platform_problem``), so the suite runs the same on ARM machines."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest


def short_sock(name: str) -> Path:
    """A Unix socket path under the test's short private runtime dir (see module doc)."""
    return Path(os.environ["XDG_RUNTIME_DIR"]) / name


def _short_tmp() -> Path:
    base = "/tmp" if os.access("/tmp", os.W_OK) else None
    return Path(tempfile.mkdtemp(prefix="nv-", dir=base))


@pytest.fixture(autouse=True)
def _isolate_xdg_and_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
):
    """Redirect XDG_* and HOME to an isolated per-test directory."""
    root = tmp_path_factory.mktemp("nap_vm_xdg")
    dirs = {}
    for name in ("home", "xdg_config", "xdg_data", "xdg_cache", "xdg_state", "xdg_runtime"):
        dirs[name] = root / name
        dirs[name].mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(dirs["home"]))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(dirs["xdg_config"]))
    monkeypatch.setenv("XDG_DATA_HOME", str(dirs["xdg_data"]))
    monkeypatch.setenv("XDG_CACHE_HOME", str(dirs["xdg_cache"]))
    monkeypatch.setenv("XDG_STATE_HOME", str(dirs["xdg_state"]))
    runtime = _short_tmp()
    os.chmod(runtime, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/nap-vm-test-bus")
    monkeypatch.delenv("NAP_VM_SELF", raising=False)
    monkeypatch.delenv("NAP_VM_BUNDLE_DIR", raising=False)
    monkeypatch.delenv("NAP_VM_TOKEN_FILE", raising=False)
    yield
    shutil.rmtree(runtime, ignore_errors=True)


@pytest.fixture(autouse=True)
def _host_fakes(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No real virtiofsd (it would outlive the test) and a fake OVMF pair."""
    from nap_vm import fx
    from nap_vm.vm import qemu

    fw = tmp_path_factory.mktemp("ovmf")
    code, vars_ = fw / "OVMF_CODE.fd", fw / "OVMF_VARS.fd"
    code.write_bytes(b"code")
    vars_.write_bytes(b"vars")
    monkeypatch.setattr(qemu, "find_virtiofsd", lambda: "/nonexistent/virtiofsd")
    monkeypatch.setattr(qemu, "find_ovmf", lambda: (Path(code), Path(vars_)))
    monkeypatch.setattr(fx, "DRY_RUN", False)
    monkeypatch.setattr(fx, "LOGGING", True)
    from nap_vm import deps

    monkeypatch.setattr(deps, "platform_problem", lambda: None)
