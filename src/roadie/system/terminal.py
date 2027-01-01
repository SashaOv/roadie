"""Read complete lines without taking input from a foreground job."""

import os
import select
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TextIO

_READ_SIZE = 4096
_LINE_LIMIT = 65_536


class TerminalInput:
    _fd: int | None
    _encoding: str
    _pending: bytes

    def __init__(self, stream: TextIO, fd: int) -> None:
        self._fd = fd
        self._encoding = stream.encoding or "utf-8"
        self._pending = b""

    @classmethod
    def open(cls, stream: TextIO) -> "TerminalInput | None":
        if not hasattr(os, "tcgetpgrp") or not stream.isatty():
            return None
        fd = stream.fileno()
        if not _foreground(fd):
            return None
        return cls(stream, fd)

    def poll(self) -> str | None:
        """Return one available line, and disable input permanently at EOF."""
        fd = self._fd
        if fd is None or not _foreground(fd):
            return None
        if b"\n" not in self._pending:
            readable, _, _ = select.select([fd], [], [], 0)
            if not readable:
                return None
            # A job can lose the foreground between the check and the read.
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTIN})
            try:
                if not _foreground(fd):
                    return None
                chunk = os.read(fd, _READ_SIZE)
            except OSError:
                if not _foreground(fd):
                    return None
                raise
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if not chunk:
                self._fd = None
                self._pending = b""
                return None
            self._pending += chunk
        line, separator, tail = self._pending.partition(b"\n")
        if len(line) > _LINE_LIMIT:
            raise OSError("terminal command is too long")
        if not separator:
            return None
        self._pending = tail
        return line.decode(self._encoding, errors="replace").rstrip("\r")


@contextmanager
def without_background_stdin() -> Iterator[None]:
    """Hide the terminal from startup code that configures readline on import."""
    stream = sys.stdin
    if not hasattr(os, "tcgetpgrp") or not stream.isatty() or _foreground(stream.fileno()):
        yield
        return
    fd = stream.fileno()
    inheritable = os.get_inheritable(fd)
    with open(os.devnull, "rb") as null:
        saved = os.dup(fd)
        try:
            os.dup2(null.fileno(), fd, inheritable=inheritable)
            yield
        finally:
            try:
                os.dup2(saved, fd, inheritable=inheritable)
            finally:
                os.close(saved)


def _foreground(fd: int) -> bool:
    try:
        return os.tcgetpgrp(fd) == os.getpgrp()
    except OSError:
        return False
