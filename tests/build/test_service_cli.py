import errno
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from support import force_kill_pid, fork_pty, needs_pty, roadie_executable, write_build

pytestmark = needs_pty

_SERVER = """\
import socket, sys

with socket.socket() as server:
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", int(sys.argv[1])))
    server.listen()
    while True:
        client, _ = server.accept()
        client.close()
"""

_TTY_READER = """\
import threading

def read_keyboard():
    line = sys.stdin.readline()
    print(f"child read {line.strip() or 'EOF'}", flush=True)

if sys.stdin.isatty():
    threading.Thread(target=read_keyboard, daemon=True).start()
else:
    read_keyboard()
"""

_BACKGROUND = """\
import os, signal, subprocess, sys

with subprocess.Popen(sys.argv[1:], process_group=0) as process:
    print(f"background Roadie {process.pid}", flush=True)
    _, status = os.waitpid(process.pid, os.WUNTRACED)
    if os.WIFSTOPPED(status):
        print(f"background Roadie stopped by {signal.Signals(os.WSTOPSIG(status)).name}", flush=True)
        os.kill(process.pid, signal.SIGCONT)
        process.terminate()
        sys.exit(1)
    process.returncode = os.waitstatus_to_exitcode(status)
    sys.exit(process.returncode)
"""


class _PtyRoadie:
    pid: int
    master: int
    output: bytes
    _cursor: int
    _status: int | None

    def __init__(self, pid: int, master: int) -> None:
        self.pid = pid
        self.master = master
        self.output = b""
        self._cursor = 0
        self._status = None

    def send(self, keys: bytes) -> None:
        os.write(self.master, keys)

    def expect(self, pattern: bytes) -> re.Match[bytes]:
        deadline = time.monotonic() + 15
        while True:
            match = re.search(pattern, self.output[self._cursor:])
            if match is not None:
                self._cursor += match.end()
                return match
            if time.monotonic() >= deadline or not self._read(deadline):
                pytest.fail(f"missing {pattern!r} in {self.output.decode(errors='replace')}")

    def _read(self, deadline: float) -> bool:
        pending, _, _ = select.select([self.master], [], [], max(0, deadline - time.monotonic()))
        if not pending:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError as error:
            if error.errno == errno.EIO:
                return False
            raise
        self.output += chunk
        return bool(chunk)

    def finish(self) -> int:
        if self._status is not None:
            return self._status
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid == self.pid:
                while self._read(time.monotonic()):
                    pass
                self._status = os.waitstatus_to_exitcode(status)
                return self._status
            self._read(min(deadline, time.monotonic() + 0.1))
        raise TimeoutError(self.output.decode(errors="replace"))


@contextmanager
def _pty_roadie(root: Path, *options: str, background: bool = False) -> Iterator[_PtyRoadie]:
    args = [str(roadie_executable()), *options]
    if background:
        args = [sys.executable, "-c", _BACKGROUND, *args]
    pid, master = fork_pty()
    if pid == 0:
        os.chdir(root)
        os.execv(args[0], args)
    roadie = _PtyRoadie(pid, master)
    try:
        yield roadie
    finally:
        try:
            if roadie._status is None:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    roadie.finish()
                except TimeoutError:
                    force_kill_pid(pid)
                    os.waitpid(pid, 0)
        finally:
            os.close(master)


def _write_terminal_build(root: Path, *, keeps_stdin: bool = False) -> None:
    (root / "server.py").write_text(_SERVER.replace("with socket.socket()", _TTY_READER + "\nwith socket.socket()"))
    write_build(
        root,
        "import sys\n"
        "class Reader(Service):\n"
        f"    keeps_stdin = {keeps_stdin}\n"
        "    def build(self, run):\n"
        "        return self._start_on_port(\n"
        "            lambda port: ((sys.executable, 'server.py', str(port)), None), timeout=5\n"
        "        )\n"
        "dev = Reader()\n",
    )


# (spec) Requested result
def test_foreground_terminal_commands(tmp_path: Path) -> None:
    _write_terminal_build(tmp_path)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        roadie.expect(rb"child read EOF")
        roadie.expect(rb"dev is up: http://127.0.0.1:\d+ \(h for help, Ctrl-C to stop\)")
        roadie.send(b"s\nh\nwhat\nq\n")
        roadie.expect(rb"dev up: http://127.0.0.1:\d+")
        roadie.expect(rb"h  show help")
        roadie.expect(rb"unknown command: what \(h for help\)")
        roadie.expect(rb"interrupted: stopping dev")
        assert roadie.finish() == 0


# (spec) Requested result
def test_terminal_end_of_input_leaves_the_stack_up(tmp_path: Path) -> None:
    _write_terminal_build(tmp_path)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        roadie.expect(rb"dev is up: .*h for help")
        roadie.send(b"\x04h\n")
        deadline = time.monotonic() + 0.4
        while roadie._read(deadline) and time.monotonic() < deadline:
            assert b"h  show help" not in roadie.output
        os.kill(roadie.pid, signal.SIGTERM)
        assert roadie.finish() == 0
        assert b"h  show help" not in roadie.output
        assert b"interrupted: stopping dev" in roadie.output


# (spec) Requested result
def test_requested_service_can_keep_the_terminal(tmp_path: Path) -> None:
    _write_terminal_build(tmp_path, keeps_stdin=True)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        roadie.expect(rb"dev is up: .* \(Ctrl-C to stop\)")
        roadie.send(b"s\n")
        roadie.expect(rb"child read s")
        roadie.send(b"\x03")
        assert roadie.finish() == 0
        assert b"dev up:" not in roadie.output


# (spec) Requested result
def test_background_roadie_does_not_read_its_terminal(tmp_path: Path) -> None:
    _write_terminal_build(tmp_path)
    with _pty_roadie(tmp_path, "--jobs", "1", background=True) as roadie:
        running = int(roadie.expect(rb"background Roadie (\d+)")[1])
        roadie.expect(rb"dev is up: .* \(Ctrl-C to stop\)")
        roadie.send(b"h\n")
        os.kill(running, signal.SIGTERM)
        assert roadie.finish() == 0
        assert b"background Roadie stopped" not in roadie.output
        assert b"h  show help" not in roadie.output


# (spec) Requested result
def test_piped_input_is_not_a_command_terminal(tmp_path: Path) -> None:
    _write_terminal_build(tmp_path)
    with subprocess.Popen(
        [roadie_executable(), "--jobs", "1"], cwd=tmp_path,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as process:
        assert process.stdout is not None and process.stdin is not None
        reader = _PtyRoadie(process.pid, process.stdout.fileno())
        try:
            reader.expect(rb"dev is up: .* \(Ctrl-C to stop\)")
            process.stdin.write(b"q\n")
            process.stdin.flush()
            process.terminate()
            output, _ = process.communicate(timeout=10)
            assert process.returncode == 0
            assert b"h for help" not in reader.output + output
        finally:
            if process.poll() is None:
                process.kill()
