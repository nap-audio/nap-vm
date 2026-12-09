# SPDX-License-Identifier: MIT
"""Pinned downloads: HTTPS on every hop, bounded size, SHA-256 checked, verified bytes only.

``fetch`` returns the bytes it checked, never a path to re-open later, so
what was verified is what gets used. A cached copy is used only when its
SHA-256 still matches; otherwise it is downloaded again. Temporary files are
unique (``mkstemp``) and private to this user; the cache file is written by
``nap_vm.owned`` so ``uninstall`` removes it, and only if unchanged.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from nap_vm import fx, owned
from nap_vm.paths import cache_dir

CHUNK = 1 << 20
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class DownloadError(RuntimeError):
    pass


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another https:// URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201, PLR0913
        if not newurl.lower().startswith("https://"):
            raise DownloadError(f"refusing a redirect away from https: {req.full_url} -> {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_HttpsOnlyRedirects())


def check_pin(url: str, sha256: str) -> None:
    if not url.lower().startswith("https://"):
        raise DownloadError(f"refusing a non-https download: {url}")
    if not SHA256_RE.match(sha256):
        raise DownloadError(f"the pinned sha256 for {url} is malformed: {sha256!r}")


def _stream(src: BinaryIO, dst: BinaryIO, max_bytes: int, url: str) -> str:
    digest = hashlib.sha256()
    total = 0
    while block := src.read(CHUNK):
        total += len(block)
        if total > max_bytes:
            raise DownloadError(f"{url}: larger than the {max_bytes} byte limit; stopped")
        digest.update(block)
        dst.write(block)
    return digest.hexdigest()


def _get(url: str, max_bytes: int, timeout: float, opener: Callable[..., BinaryIO] | None) -> bytes:
    open_url = opener or _opener().open
    fx.log(f"download {url}")
    fd, tmp = tempfile.mkstemp(dir=_tmp_dir(), prefix=".download-", suffix=".part")
    try:
        with open_url(url, timeout=timeout) as resp, os.fdopen(fd, "w+b") as out:
            final = getattr(resp, "geturl", lambda: url)()
            if not str(final).lower().startswith("https://"):
                raise DownloadError(f"{url} ended at a non-https URL: {final}")
            length = getattr(resp, "headers", {}).get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise DownloadError(f"{url}: {length} bytes is over the {max_bytes} byte limit")
            _stream(resp, out, max_bytes, url)
            out.seek(0)
            return out.read()
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(f"{url}: {exc}") from exc
    finally:
        Path(tmp).unlink(missing_ok=True)


def _tmp_dir() -> Path:
    path = cache_dir()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def fetch(
    url: str,
    sha256: str,
    *,
    max_bytes: int,
    cache_name: str | None = None,
    timeout: float = 120,
    opener: Callable[..., BinaryIO] | None = None,
) -> bytes:
    """The bytes at ``url`` whose SHA-256 equals ``sha256``; raises otherwise.

    ``cache_name``: keep a copy in the cache and use it next time (re-checked)."""
    check_pin(url, sha256)
    cached = cache_dir() / cache_name if cache_name else None
    if cached is not None and (data := _read_cache(cached, max_bytes)) is not None:
        if hashlib.sha256(data).hexdigest() == sha256:
            return data
        fx.say(f"{cached}: cached copy does not match the pin; downloading it again")
    data = _get(url, max_bytes, timeout, opener)
    got = hashlib.sha256(data).hexdigest()
    if got != sha256:
        raise DownloadError(f"{url}: sha256 {got} does not match the pinned {sha256}; not used")
    if cached is not None:
        owned.write_bytes(cached, data, 0o600)
    return data


def _read_cache(path: Path, max_bytes: int) -> bytes | None:
    """At most ``max_bytes`` of a cached regular file (never through a link); None when it is
    missing, not a regular file or too big (then it is ignored and downloaded again)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        data = handle.read(max_bytes + 1)
    return data if len(data) <= max_bytes else None


def fetch_to(
    url: str,
    sha256: str,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float = 600,
    opener: Callable[..., BinaryIO] | None = None,
) -> Path:
    """Large pinned files (driver ISO): streamed to ``dest`` via a private temp file, checked
    before the rename; an existing ``dest`` is used only when its SHA-256 matches."""
    check_pin(url, sha256)
    if dest.is_file() and not dest.is_symlink() and _file_sha(dest) == sha256:
        return dest
    if owned.status(dest) not in ("absent", "ours"):
        raise DownloadError(f"{dest}: exists and was not written by nap-vm; not replacing it")
    open_url = opener or _opener().open
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
    try:
        with open_url(url, timeout=timeout) as resp, os.fdopen(fd, "wb") as out:
            final = getattr(resp, "geturl", lambda: url)()
            if not str(final).lower().startswith("https://"):
                raise DownloadError(f"{url} ended at a non-https URL: {final}")
            got = _stream(resp, out, max_bytes, url)
        if got != sha256:
            raise DownloadError(f"{url}: sha256 {got} does not match the pinned {sha256}; not used")
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
        owned.record_file(dest, sha256)
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(f"{url}: {exc}") from exc
    finally:
        Path(tmp).unlink(missing_ok=True)
    return dest


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()
