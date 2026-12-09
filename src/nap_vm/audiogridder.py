# SPDX-License-Identifier: MIT
"""AudioGridder: the server runs in the VM, its plugin runs in your Linux DAW.

AudioGridder (https://github.com/apohl79/audiogridder, MIT) is not bundled.
``install`` downloads the pinned upstream release (HTTPS only, size-bounded,
``nap_vm.download``), checks the SHA-256 pinned here, then:

1. stages exactly those verified installer bytes in a new folder
   (``nap_vm.transfer.stage_bytes``), copies them into the VM, checks their
   SHA-256 again in Windows and only then runs the installer there (never on
   the host). There is no fallback: no existing file is ever used, and any
   refusal or mismatch is an error;
2. puts the plugin files of the upstream Linux build into
   ``~/.vst/nap-vm-audiogridder/`` for the DAW to scan; a file nap-vm may not
   write (yours, edited, a symlink) is an error, not a silent skip;
3. after app discovery, marks the server ``keep_awake`` so an idle VM is not
   paused while the DAW talks to it.

QEMU forwards host 127.0.0.1:55056 (server id 0) and 55088-55103 (one port per
plugin instance) into the VM (``nap_vm.vm.qemu.HOSTFWDS``). In the DAW the
AudioGridder plugin needs the server ``127.0.0.1`` added by hand: discovery
does not cross the VM's user-mode network.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

from nap_vm import download, fx, owned, transfer
from nap_vm.paths import home

VERSION = "1.2.0"
_BASE = "https://github.com/apohl79/audiogridder/releases/download/release_1_2_0/"
WINDOWS_ZIP = "AudioGridder_1.2.0-Windows-Installers.zip"
WINDOWS_ZIP_SHA256 = "0f2e8bb01ff4dd62f848e852dd94d39d817a18e89533b3b856fb2944cbc26339"
SERVER_EXE = "AudioGridderServer_1.2.0.exe"
SERVER_EXE_SHA256 = "58d0d64296f4b667e2e7ef81bbd7964f10e2b865255f138070434ab2fa015ee0"
LINUX_ZIP = "AudioGridder_1.2.0-Linux.zip"
LINUX_ZIP_SHA256 = "3b29d13d2a2bbb4e5ab8ac22832562f4410da17b64617844a18c038ca1253922"
# The plugin binaries of the Linux build (effect, instrument, MIDI).
LINUX_PLUGINS = (
    "build-linux-x86_64/lib/AudioGridder.so",
    "build-linux-x86_64/lib/AudioGridderInst.so",
    "build-linux-x86_64/lib/AudioGridderMidi.so",
)
# Inno Setup installer: progress window only, no questions, no reboot.
SERVER_INSTALL_ARGS = ["/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
SERVER_SLUG = "audiogridderserver"
SERVER_PORTS = "127.0.0.1:55056 (server id 0) and 55088-55103"
MAX_ZIP_BYTES = 512 << 20  # the 1.2.0 zips are far smaller; a bigger answer is refused


def plugin_dir() -> Path:
    return home() / ".vst" / "nap-vm-audiogridder"


class AudioGridderError(RuntimeError):
    pass


def fetch(name: str, sha256: str, url_base: str = _BASE, **kw) -> bytes:  # noqa: ANN003
    """The pinned release file ``name`` as verified bytes (cached, re-checked on use)."""
    return download.fetch(url_base + name, sha256, max_bytes=MAX_ZIP_BYTES, cache_name=name, **kw)


def _member(archive: bytes, member: str, sha256: str | None = None) -> bytes:
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        data = zf.read(member)
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        raise AudioGridderError(f"{member}: sha256 mismatch inside the verified archive")
    return data


def install_linux_plugin(fetcher=fetch) -> list[str]:  # noqa: ANN001
    """The AudioGridder plugin for the Linux DAW, into ``~/.vst/nap-vm-audiogridder/``.
    Raises when a file could not be written (it is never reported as installed)."""
    if fx.DRY_RUN:
        return [
            f"would write {plugin_dir() / Path(m).name} (from {LINUX_ZIP})" for m in LINUX_PLUGINS
        ]
    archive = fetcher(LINUX_ZIP, LINUX_ZIP_SHA256)
    lines, refused = [], []
    for member in LINUX_PLUGINS:
        dest = plugin_dir() / Path(member).name
        outcome = owned.write_bytes(dest, _member(archive, member), 0o755)
        if outcome.startswith("skipped"):
            refused.append(f"{dest} ({outcome})")
        else:
            lines.append(f"Linux plugin: {dest} ({outcome})")
    if refused:
        raise AudioGridderError(
            "AudioGridder plugin NOT installed, nap-vm may not write: " + "; ".join(refused)
        )
    return lines


def stage_server(share_dir: Path, fetcher=fetch) -> transfer.Staged:  # noqa: ANN001
    """The pinned server installer, from the verified archive, in a new staging folder."""
    if fx.DRY_RUN:
        fx.would(f"download {_BASE}{WINDOWS_ZIP}, check sha256 {WINDOWS_ZIP_SHA256}")
        fx.would(f"stage {SERVER_EXE} (sha256 {SERVER_EXE_SHA256}) in a new folder in {share_dir}")
        return transfer.Staged(share_dir / transfer.STAGING / "<new>", SERVER_EXE, {}, 0)
    archive = fetcher(WINDOWS_ZIP, WINDOWS_ZIP_SHA256)
    data = _member(archive, SERVER_EXE, SERVER_EXE_SHA256)
    return transfer.stage_bytes(data, SERVER_EXE, share_dir, sha256=SERVER_EXE_SHA256)


def install(cfg, deliver=None, fetcher=fetch) -> list[str]:  # noqa: ANN001 - Config
    """All AudioGridder steps; returns the lines to print. Every failure raises."""
    from nap_vm.desktop.send import send_staged
    from nap_vm.vm import qemu

    deliver = deliver or send_staged
    share = qemu.shares(cfg)[0]
    if not fx.DRY_RUN:
        from nap_vm.vm import launcher

        launcher.ensure_share(cfg)
    lines = []
    staged = stage_server(share.dir.resolve(), fetcher)
    if fx.DRY_RUN:
        fx.would(
            f"copy it into the VM, check its SHA-256 there, run {SERVER_EXE} {' '.join(SERVER_INSTALL_ARGS)}"
        )
    else:
        lines += deliver(staged, share, cfg, run=True, run_args=SERVER_INSTALL_ARGS)
    lines += install_linux_plugin(fetcher)
    lines.append(
        f"In your DAW: rescan plugins ({plugin_dir()}), add AudioGridder to a track and "
        "add the server 127.0.0.1 in its settings."
    )
    return lines


def keep_awake() -> str:
    """Mark the discovered server app keep_awake (after app discovery)."""
    from nap_vm.apps import set_app_profile

    if fx.DRY_RUN:
        return f"would set {SERVER_SLUG}: keep_awake=true"
    try:
        app = set_app_profile(SERVER_SLUG, {"keep_awake": "true"})
    except ValueError as exc:
        return f"AudioGridder server profile not set: {exc}"
    if app is None:
        return "AudioGridder server not discovered yet; run `nap-vm apps refresh` after its install finished"
    return f"{app.name}: keep_awake=true (the VM stays awake while the server runs)"


def uninstall_paths() -> list[Path]:
    return [plugin_dir() / Path(m).name for m in LINUX_PLUGINS]
