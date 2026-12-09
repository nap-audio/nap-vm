# SPDX-License-Identifier: MIT
"""Optional: a CLAP rack for Bitwig that talks to the AudioGridder server.

The rack is a prebuilt file attached to nap-vm's own GitHub releases. nap-vm
never contains its source. With ``[clap_rack] enabled = true`` this downloads
the asset pinned below, checks its SHA-256 and puts it in ``~/.clap/``.

Until the first nap-vm release carries the asset, ``RACK_URL`` and
``RACK_SHA256`` are empty and the option reports "not available yet".
"""

from __future__ import annotations

from pathlib import Path

from nap_vm import download, fx, owned
from nap_vm.paths import home

# Filled in when a nap-vm release carries the rack (tools/release.sh check lists them).
RACK_URL = ""  # https://github.com/nap-audio/nap-vm/releases/download/<tag>/<file>.clap
RACK_SHA256 = ""
RACK_FILE = "nap-vm-rack.clap"
RELEASES = "https://github.com/nap-audio/nap-vm/releases/download/"
MAX_BYTES = 256 << 20


def clap_dir() -> Path:
    return home() / ".clap"


def available(url: str = RACK_URL, sha256: str = RACK_SHA256) -> str | None:
    """Why the rack cannot be installed; None when it can."""
    if not url or not sha256:
        return "not available yet (no nap-vm release carries it so far)"
    if not url.startswith(RELEASES):
        return f"refusing a rack URL outside nap-vm's releases: {url}"
    if not download.SHA256_RE.match(sha256):
        return "the pinned sha256 is malformed (want 64 lowercase hex digits)"
    return None


def install(cfg, *, url: str = RACK_URL, sha256: str = RACK_SHA256, opener=None) -> list[str]:  # noqa: ANN001
    """Download, verify and install the rack when ``[clap_rack] enabled``; a file nap-vm may
    not write is an error, never reported as installed."""
    if not cfg.clap_rack.enabled:
        return ["CLAP rack: off ([clap_rack] enabled = false)"]
    if reason := available(url, sha256):
        return [f"CLAP rack skipped: {reason}"]
    dest = clap_dir() / RACK_FILE
    if fx.DRY_RUN:
        fx.say(f"would download {url}, check sha256 {sha256}, install it as {dest}")
        return []
    data = download.fetch(url, sha256, max_bytes=MAX_BYTES, cache_name=RACK_FILE, opener=opener)
    outcome = owned.write_bytes(dest, data, 0o755)
    if outcome.startswith("skipped"):
        raise RuntimeError(f"CLAP rack NOT installed: {dest} ({outcome})")
    return [f"CLAP rack: {dest} ({outcome}; rescan plugins in Bitwig)"]
