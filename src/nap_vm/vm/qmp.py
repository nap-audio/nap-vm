# SPDX-License-Identifier: MIT
"""Minimal synchronous QMP client: JSON lines over a unix socket."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from types import TracebackType
from typing import Any


class QMPError(Exception):
    """QMP error reply (``{"error": {"class": …, "desc": …}}``)."""

    def __init__(self, cls: str, desc: str) -> None:
        super().__init__(f"{cls}: {desc}")
        self.cls = cls
        self.desc = desc


class QMP:
    def __init__(self, path: str | Path, timeout: float = 5.0) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(timeout)
        try:
            self._sock.connect(str(path))
            self._file = self._sock.makefile("rwb")
            if "QMP" not in self._read():  # greeting
                raise QMPError("ProtocolError", "no QMP greeting")
            self.command("qmp_capabilities")
        except BaseException:
            self._sock.close()
            raise

    def __enter__(self) -> QMP:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._file.close()
        finally:
            self._sock.close()

    def _read(self) -> dict[str, Any]:
        line = self._file.readline()
        if not line:
            raise ConnectionError("QMP socket closed")
        msg = json.loads(line)
        if not isinstance(msg, dict):
            raise QMPError("ProtocolError", f"unexpected message: {msg!r}")
        return msg

    def command(self, name: str, **arguments: Any) -> Any:
        """Run one command; asynchronous events in between are skipped."""
        request: dict[str, Any] = {"execute": name}
        if arguments:
            request["arguments"] = arguments
        self._file.write(json.dumps(request).encode() + b"\n")
        self._file.flush()
        while True:
            msg = self._read()
            if "event" in msg:
                continue
            if "error" in msg:
                err = msg["error"]
                raise QMPError(str(err.get("class", "")), str(err.get("desc", "")))
            return msg.get("return")

    def wait_closed(self, timeout: float) -> bool:
        """Drain events until QEMU closes the socket; False if ``timeout`` elapses first."""
        previous = self._sock.gettimeout()
        self._sock.settimeout(timeout)
        try:
            while self._sock.recv(4096):  # raw recv: a timed-out makefile() stays unusable
                pass
            return True
        except TimeoutError:
            return False
        finally:
            self._sock.settimeout(previous)
