# SPDX-License-Identifier: MIT
"""Tests for the host-side agent bearer token helpers."""

from __future__ import annotations

import os

import pytest

from nap_vm.token import ensure_agent_token, token_path


class TestEnsureAgentToken:
    def test_creates_file_with_mode_0600(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        token = ensure_agent_token()
        path = token_path()

        assert path.exists()
        mode = path.stat().st_mode & 0o777
        assert mode == 0o600
        assert token

    def test_token_is_64_hex_chars(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        token = ensure_agent_token()

        assert len(token) == 64
        int(token, 16)  # raises ValueError if not hex

    def test_idempotent_returns_same_token(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        first = ensure_agent_token()
        second = ensure_agent_token()

        assert first == second

    def test_reapplies_0600_when_existing_file_has_wrong_mode(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        ensure_agent_token()
        path = token_path()
        os.chmod(path, 0o644)
        assert (path.stat().st_mode & 0o777) == 0o644

        ensure_agent_token()

        assert (path.stat().st_mode & 0o777) == 0o600

    def test_empty_existing_file_is_regenerated(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        path = token_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")

        token = ensure_agent_token()

        assert token
        assert len(token) == 64
        assert path.read_text(encoding="ascii").strip() == token

    def test_token_path_under_xdg_config_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        path = token_path()

        assert path == tmp_path / "nap-vm" / "agent_token.txt"


@pytest.fixture(autouse=True)
def _isolate_token_dir(tmp_path, monkeypatch):
    """Always isolate XDG_CONFIG_HOME so tests don't touch the real ~/.config."""
    if "XDG_CONFIG_HOME" not in os.environ:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "_default_isolation"))
