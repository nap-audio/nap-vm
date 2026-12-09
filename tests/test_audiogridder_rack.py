# SPDX-License-Identifier: MIT
"""AudioGridder and the optional rack: pinned downloads, verified, never run on the host.

The server installer that reaches the VM is only ever the verified bytes just
fetched, staged in a new folder; an existing or refused file is an error."""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path

import pytest

from nap_vm import audiogridder, download, fx, owned, rack, transfer
from nap_vm.config import Config


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


class Resp(io.BytesIO):
    def __init__(self, data: bytes, url: str) -> None:
        super().__init__(data)
        self.url = url
        self.headers = {"Content-Length": str(len(data))}

    def geturl(self) -> str:
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None


SERVER = b"MZ fake server"


@pytest.fixture
def release(monkeypatch):
    """Fake upstream files behind a fake HTTPS opener, with the pins pointed at them."""
    win = _zip({audiogridder.SERVER_EXE: SERVER})
    lin = _zip({m: f"ELF {m}".encode() for m in audiogridder.LINUX_PLUGINS})
    files = {audiogridder.WINDOWS_ZIP: win, audiogridder.LINUX_ZIP: lin}
    monkeypatch.setattr(audiogridder, "WINDOWS_ZIP_SHA256", hashlib.sha256(win).hexdigest())
    monkeypatch.setattr(audiogridder, "LINUX_ZIP_SHA256", hashlib.sha256(lin).hexdigest())
    monkeypatch.setattr(audiogridder, "SERVER_EXE_SHA256", hashlib.sha256(SERVER).hexdigest())
    opened = []

    def opener(url, timeout):
        opened.append(url)
        return Resp(files[url.rsplit("/", 1)[1]], url)

    def fetcher(name, sha):
        return audiogridder.fetch(name, sha, opener=opener)

    fetcher.opened = opened
    return fetcher


def _cfg(tmp_path: Path) -> Config:
    cfg = Config()
    cfg.vm.downloads_share = str(tmp_path / "dl")
    (tmp_path / "dl").mkdir(exist_ok=True)
    return cfg


def test_install_delivers_exactly_the_verified_server_bytes(tmp_path: Path, release) -> None:
    cfg = _cfg(tmp_path)
    delivered = []

    def deliver(staged, share, cfg, run=False, run_args=None):
        # what reaches the VM: the staged copy, in a new folder, with the pinned digest
        delivered.append((staged.item.read_bytes(), dict(staged.files), run, run_args))
        assert staged.root.parent == (tmp_path / "dl" / transfer.STAGING).resolve()
        transfer.discard(staged)
        return ["sent"]

    lines = audiogridder.install(cfg, deliver=deliver, fetcher=release)
    sha = hashlib.sha256(SERVER).hexdigest()
    assert delivered == [
        (SERVER, {audiogridder.SERVER_EXE: sha}, True, audiogridder.SERVER_INSTALL_ARGS)
    ]
    for path in audiogridder.uninstall_paths():
        assert path.read_bytes().startswith(b"ELF") and path.stat().st_mode & 0o111
    assert any("127.0.0.1" in line for line in lines)
    assert not (tmp_path / "dl" / transfer.STAGING).exists()  # staging cleaned up


def test_a_file_already_at_the_old_location_is_never_used(tmp_path: Path, release) -> None:
    cfg = _cfg(tmp_path)
    old = tmp_path / "dl" / "nap-vm" / audiogridder.SERVER_EXE
    old.parent.mkdir()
    old.write_bytes(b"someone else's file")
    got = []
    audiogridder.install(
        cfg, deliver=lambda s, *a, **k: got.append(s.item.read_bytes()) or [], fetcher=release
    )
    assert got == [SERVER]
    assert old.read_bytes() == b"someone else's file"


def test_a_refused_staging_folder_is_an_error_not_a_fallback(
    tmp_path: Path, release, monkeypatch
) -> None:
    cfg = _cfg(tmp_path)
    taken = tmp_path / "dl" / transfer.STAGING / "feedfacefeedface"
    taken.mkdir(parents=True)
    (taken / audiogridder.SERVER_EXE).write_bytes(b"planted")
    monkeypatch.setattr(transfer.secrets, "token_hex", lambda n: "feedfacefeedface")
    with pytest.raises(transfer.TransferError, match="new folder"):
        audiogridder.install(cfg, deliver=lambda *a, **k: pytest.fail("sent"), fetcher=release)
    assert (taken / audiogridder.SERVER_EXE).read_bytes() == b"planted"


def test_a_wrong_checksum_is_refused(tmp_path: Path, release, monkeypatch) -> None:
    monkeypatch.setattr(audiogridder, "WINDOWS_ZIP_SHA256", "0" * 64)
    cfg = _cfg(tmp_path)
    with pytest.raises(download.DownloadError, match="does not match the pinned"):
        audiogridder.install(cfg, deliver=lambda *a, **k: pytest.fail("sent"), fetcher=release)
    assert not (tmp_path / "dl" / transfer.STAGING).exists()


def test_a_tampered_cache_is_downloaded_again(tmp_path: Path, release) -> None:
    from nap_vm.paths import cache_dir

    cfg = _cfg(tmp_path)
    audiogridder.install(cfg, deliver=lambda s, *a, **k: [], fetcher=release)
    (cache_dir() / audiogridder.WINDOWS_ZIP).write_bytes(b"tampered")
    release.opened.clear()
    got = []
    audiogridder.install(
        cfg, deliver=lambda s, *a, **k: got.append(s.item.read_bytes()) or [], fetcher=release
    )
    assert got == [SERVER]
    assert any(u.endswith(audiogridder.WINDOWS_ZIP) for u in release.opened)


@pytest.mark.parametrize("kind", ["foreign", "edited", "symlink"])
def test_linux_plugin_that_cannot_be_written_is_an_error(tmp_path: Path, release, kind) -> None:
    cfg = _cfg(tmp_path)
    dest = audiogridder.uninstall_paths()[0]
    dest.parent.mkdir(parents=True)
    if kind == "foreign":
        dest.write_bytes(b"my own build")
    elif kind == "symlink":
        dest.symlink_to(tmp_path / "elsewhere.so")
    else:
        audiogridder.install(cfg, deliver=lambda *a, **k: [], fetcher=release)
        dest.write_bytes(b"edited by hand")
    with pytest.raises(audiogridder.AudioGridderError, match="NOT installed"):
        audiogridder.install(cfg, deliver=lambda *a, **k: [], fetcher=release)
    if kind != "symlink":
        assert dest.read_bytes() in (b"my own build", b"edited by hand")


def test_dry_run_downloads_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(fx, "DRY_RUN", True)
    cfg = _cfg(tmp_path)
    audiogridder.install(
        cfg, deliver=lambda *a, **k: pytest.fail("sent"), fetcher=lambda *a: pytest.fail("download")
    )
    out = capsys.readouterr().out
    assert "check its SHA-256 there" in out
    assert not (tmp_path / "dl" / transfer.STAGING).exists()


def test_pins_are_real_sha256_values() -> None:
    for pin in (
        audiogridder.WINDOWS_ZIP_SHA256,
        audiogridder.LINUX_ZIP_SHA256,
        audiogridder.SERVER_EXE_SHA256,
    ):
        assert download.SHA256_RE.match(pin)
    assert audiogridder._BASE.startswith("https://")


def test_rack_is_off_and_unavailable_until_a_release_carries_it() -> None:
    cfg = Config()
    assert rack.install(cfg) == ["CLAP rack: off ([clap_rack] enabled = false)"]
    cfg.clap_rack.enabled = True
    assert rack.install(cfg)[0].startswith("CLAP rack skipped: not available yet")


def test_rack_refuses_urls_outside_the_releases_and_malformed_pins() -> None:
    assert "outside" in rack.available("https://example.com/x.clap", "a" * 64)
    assert "malformed" in rack.available(rack.RELEASES + "v1/x.clap", "z" * 64)
    assert "malformed" in rack.available(rack.RELEASES + "v1/x.clap", "A" * 64)
    assert rack.available(rack.RELEASES + "v1/x.clap", "a" * 64) is None


def test_rack_download_is_verified_and_never_overwrites_a_foreign_file(tmp_path: Path) -> None:
    data = b"CLAP bundle"
    url = rack.RELEASES + "v0.2.0/nap-vm-rack.clap"

    def opener(u, timeout):
        return Resp(data, u)

    cfg = Config()
    cfg.clap_rack.enabled = True
    with pytest.raises(download.DownloadError, match="does not match"):
        rack.install(cfg, url=url, sha256="0" * 64, opener=opener)
    assert not (rack.clap_dir() / rack.RACK_FILE).exists()
    sha = hashlib.sha256(data).hexdigest()
    assert "created" in rack.install(cfg, url=url, sha256=sha, opener=opener)[0]
    assert (rack.clap_dir() / rack.RACK_FILE).read_bytes() == data
    owned.remove(rack.clap_dir() / rack.RACK_FILE)
    (rack.clap_dir() / rack.RACK_FILE).write_bytes(b"mine")
    with pytest.raises(RuntimeError, match="NOT installed"):
        rack.install(cfg, url=url, sha256=sha, opener=opener)
    assert (rack.clap_dir() / rack.RACK_FILE).read_bytes() == b"mine"
    assert os.access(rack.clap_dir(), os.W_OK)
