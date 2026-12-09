# SPDX-License-Identifier: MIT
"""Pinned downloads: HTTPS through every redirect, bounded, unique temp files, verified bytes."""

from __future__ import annotations

import hashlib
import io
import urllib.request
from pathlib import Path

import pytest

from nap_vm import download, owned
from nap_vm.paths import cache_dir

DATA = b"pinned payload"
SHA = hashlib.sha256(DATA).hexdigest()


class Resp(io.BytesIO):
    def __init__(self, data: bytes, url: str, length: str | None = None) -> None:
        super().__init__(data)
        self.url = url
        self.headers = {"Content-Length": length if length is not None else str(len(data))}

    def geturl(self) -> str:
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None


def _opener(data=DATA, final=None, length=None):
    def open_(url, timeout):
        return Resp(data, final or url, length)

    return open_


def test_fetch_returns_the_verified_bytes() -> None:
    assert download.fetch("https://x.test/f", SHA, max_bytes=1024, opener=_opener()) == DATA


@pytest.mark.parametrize("url", ["http://x.test/f", "file:///etc/passwd", "ftp://x.test/f"])
def test_only_https_urls(url: str) -> None:
    with pytest.raises(download.DownloadError, match="non-https"):
        download.fetch(url, SHA, max_bytes=1024, opener=_opener())


@pytest.mark.parametrize("pin", ["", "0" * 63, "g" * 64, "A" * 64])
def test_malformed_pins_are_refused(pin: str) -> None:
    with pytest.raises(download.DownloadError, match="malformed"):
        download.fetch("https://x.test/f", pin, max_bytes=1024, opener=_opener())


def test_a_redirect_to_http_is_refused() -> None:
    handler = download._HttpsOnlyRedirects()
    req = urllib.request.Request("https://x.test/f")
    with pytest.raises(download.DownloadError, match="redirect away from https"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://x.test/f")
    ok = handler.redirect_request(req, None, 302, "Found", {}, "https://mirror.test/f")
    assert ok.full_url == "https://mirror.test/f"


def test_a_final_url_that_is_not_https_is_refused() -> None:
    with pytest.raises(download.DownloadError, match="non-https URL"):
        download.fetch(
            "https://x.test/f", SHA, max_bytes=1024, opener=_opener(final="http://x.test/f")
        )


def test_downloads_are_bounded() -> None:
    with pytest.raises(download.DownloadError, match="limit"):
        download.fetch("https://x.test/f", SHA, max_bytes=4, opener=_opener())
    # a server that lies about the length is still stopped by the byte count
    with pytest.raises(download.DownloadError, match="limit"):
        download.fetch("https://x.test/f", SHA, max_bytes=4, opener=_opener(length="1"))


def test_a_mismatch_is_refused_and_leaves_no_temp_files() -> None:
    with pytest.raises(download.DownloadError, match="does not match"):
        download.fetch(
            "https://x.test/f", "0" * 64, max_bytes=1024, opener=_opener(), cache_name="f"
        )
    assert not (cache_dir() / "f").exists()
    assert not list(cache_dir().glob(".download-*"))


def test_the_cache_is_used_only_when_it_still_matches() -> None:
    download.fetch("https://x.test/f", SHA, max_bytes=1024, opener=_opener(), cache_name="f")
    assert (cache_dir() / "f").read_bytes() == DATA
    assert (
        download.fetch(
            "https://x.test/f",
            SHA,
            max_bytes=1024,
            opener=lambda *a, **k: pytest.fail("downloaded"),
            cache_name="f",
        )
        == DATA
    )
    (cache_dir() / "f").write_bytes(b"tampered")
    assert (
        download.fetch("https://x.test/f", SHA, max_bytes=1024, opener=_opener(), cache_name="f")
        == DATA
    )


def test_fetch_to_streams_verifies_and_records_ownership(tmp_path: Path) -> None:
    dest = cache_dir() / "big.iso"
    download.fetch_to("https://x.test/big.iso", SHA, dest, max_bytes=1024, opener=_opener())
    assert dest.read_bytes() == DATA and owned.status(dest) == "ours"
    with pytest.raises(download.DownloadError, match="does not match"):
        download.fetch_to(
            "https://x.test/other.iso",
            "1" * 64,
            cache_dir() / "other.iso",
            max_bytes=1024,
            opener=_opener(),
        )
    assert not (cache_dir() / "other.iso").exists()
    assert not list(cache_dir().glob(".other.iso.*"))


def test_fetch_to_never_replaces_a_file_it_did_not_write() -> None:
    dest = cache_dir() / "mine.iso"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"my file")
    with pytest.raises(download.DownloadError, match="not written by nap-vm"):
        download.fetch_to("https://x.test/mine.iso", SHA, dest, max_bytes=1024, opener=_opener())
    assert dest.read_bytes() == b"my file"
