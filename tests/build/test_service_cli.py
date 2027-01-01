import errno
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from support import force_kill_pid, fork_pty, needs_pty, roadie_executable, write_build

from roadie.engine.lock import acquire_run_lock
from roadie.engine.process import port_is_busy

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

_STACK = """\
import sys
from dataclasses import dataclass

@dataclass(eq=False)
class Bundle(File):
    mode: Attribute[Files]

    def build(self, run):
        mode = self.resolve("mode.txt").read_text()
        if mode == "broken":
            raise ValueError("broken edit")
        if mode == "blocking":
            self._cmd(sys.executable, "-c",
                      "import threading; print('waiting in bundle', flush=True); threading.Event().wait()")
        artifact = run.artifact(self, ".txt")
        artifact.write_text(mode)
        return artifact

@dataclass(eq=False)
class Api(Service):
    bundle: Attribute[Bundle]

    def build(self, run):
        return self._start_on_port(
            lambda port: ((sys.executable, "stack.py", "api", str(port), str(run[self.bundle])), None),
            timeout=5,
        )

@dataclass(eq=False)
class Web(Service):
    api: Attribute[Api]

    def build(self, run):
        return self._start_on_port(
            lambda port: ((sys.executable, "stack.py", "web", str(port)), None), timeout=5,
        )

bundle = Bundle(Files("mode.txt"))
api = Api(bundle)
web = default_step(Web(api))
"""

_STACK_SERVER = """\
import os
import socket
import sys
from pathlib import Path

name, port, *bundle = sys.argv[1:]
if bundle and Path(bundle[0]).read_text() == "down":
    raise SystemExit(4)
with socket.socket() as server:
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", int(port)))
    Path(f"{name}.pid").write_text(str(os.getpid()))
    server.listen()
    while True:
        client, _ = server.accept()
        client.close()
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

    def expect_no_output(self, pattern: bytes, duration: float) -> None:
        deadline = time.monotonic() + duration
        while True:
            assert re.search(pattern, self.output[self._cursor:]) is None
            if time.monotonic() >= deadline or not self._read(deadline):
                return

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
    with _roadie_process(pid, master) as roadie:
        yield roadie


@contextmanager
def _headless_roadie(root: Path, *options: str) -> Iterator[_PtyRoadie]:
    args = [str(roadie_executable()), "-f", str(root), *options]
    reader, writer = os.pipe()
    try:
        with open(os.devnull, "rb") as stdin:
            pid = os.posix_spawn(args[0], args, os.environ, file_actions=[
                (os.POSIX_SPAWN_DUP2, stdin.fileno(), 0),
                (os.POSIX_SPAWN_DUP2, writer, 1),
                (os.POSIX_SPAWN_DUP2, writer, 2),
            ])
    except BaseException:
        os.close(reader)
        raise
    finally:
        os.close(writer)
    with _roadie_process(pid, reader) as roadie:
        yield roadie


@contextmanager
def _roadie_process(pid: int, master: int) -> Iterator[_PtyRoadie]:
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


def _write_stack(root: Path) -> None:
    (root / "mode.txt").write_text("good")
    (root / "stack.py").write_text(_STACK_SERVER)
    write_build(root, _STACK)


def _watch_stack(root: Path, *names: str) -> Path:
    _write_stack(root)
    build = root / "build.py"
    source = build.read_text()
    for name in names:
        declaration = f"class {name}(Service):\n"
        source = source.replace(declaration, declaration + "    restart_on_save = True\n")
    build.write_text(source)
    return build


def _exit_stack_service_on_signal(root: Path, status: int) -> None:
    script = root / "stack.py"
    script.write_text(script.read_text().replace(
        "name, port, *bundle = sys.argv[1:]",
        "import signal\n"
        f"signal.signal(signal.SIGUSR1, lambda *_: sys.exit({status}))\n"
        "name, port, *bundle = sys.argv[1:]",
    ))


def _gate_bundle(build: Path, port: int) -> None:
    blocker = (
        "import socket; "
        f"s = socket.create_connection(('127.0.0.1', {port}), timeout=15); "
        "s.recv(1); s.close()"
    )
    build.write_text(build.read_text().replace(
        '"import threading; print(\'waiting in bundle\', flush=True); threading.Event().wait()"',
        repr(blocker),
    ))


def _stack_pids(root: Path) -> tuple[int, int]:
    return int((root / "api.pid").read_text()), int((root / "web.pid").read_text())


def _wait_for_stack(roadie: _PtyRoadie) -> tuple[int, int]:
    web = int(roadie.expect(rb"web is up: http://127.0.0.1:(\d+)")[1])
    # The initial API command is printed before the web service becomes ready.
    api = re.findall(rb"stack\.py api (\d+)", roadie.output)
    assert api
    return int(api[-1]), web


def _cli(root: Path, *args: str, parent: int | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("ROADIE_RUN_PID", None)
    if parent is not None:
        env["ROADIE_RUN_PID"] = str(parent)
    return subprocess.run(
        [roadie_executable(), *args], cwd=root, env=env, capture_output=True, text=True,
        timeout=10, check=False,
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


# (spec) Requested result
@pytest.mark.parametrize("jobs", [1, 2])
def test_terminal_restart_handles_build_and_start_failures(
    tmp_path: Path, jobs: int,
) -> None:
    _write_stack(tmp_path)
    mode = tmp_path / "mode.txt"
    with _pty_roadie(tmp_path, "--jobs", str(jobs), "--report", "run.jsonl") as roadie:
        api_port, web_port = _wait_for_stack(roadie)
        original_api, original_web = _stack_pids(tmp_path)
        roadie.send(b"r missing\n")
        roadie.expect(rb"unknown service: missing \(available: api, web\)")
        mode.write_text("broken")
        roadie.send(b"r\n")
        roadie.expect(rb"bundle failed: broken edit")
        roadie.expect(rb"api not restarted")
        assert _stack_pids(tmp_path) == (original_api, original_web)

        mode.write_text("down")
        roadie.send(b"r\ns\n")
        roadie.expect(rb"api failed: .*exited with status 4 before becoming ready")
        roadie.expect(rb"api is down")
        roadie.expect(rb"api down: http://127.0.0.1:" + str(api_port).encode())
        roadie.expect(rb"web up: http://127.0.0.1:" + str(web_port).encode())
        assert not port_is_busy(api_port)

        mode.write_text("good again")
        roadie.send(b"r\n")
        roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
        new_api, web = _stack_pids(tmp_path)
        assert new_api != original_api and web == original_web
        roadie.send(b"r api\n")
        roadie.expect(rb"reused bundle")
        roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
        newest_api, web = _stack_pids(tmp_path)
        assert newest_api != new_api and web == original_web
        roadie.send(b"r web\n")
        roadie.expect(rb"web is up: http://127.0.0.1:" + str(web_port).encode())
        api, web = _stack_pids(tmp_path)
        assert api == newest_api and web != original_web
        roadie.send(b"q\n")
        assert roadie.finish() == 0
    assert not port_is_busy(api_port) and not port_is_busy(web_port)
    events = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    assert sum(event["event"] == "run-start" for event in events) == 1
    assert sum(event["event"] == "run-end" for event in events) == 1
    assert {event["outcome"] for event in events
            if event["event"] == "step-end" and event["step"] == "bundle"} == {"built", "failed", "reused"}


# (spec) Requested result
@pytest.mark.parametrize("jobs", [1, 2])
@pytest.mark.parametrize("cause", ["keyboard", "crash"])
def test_stack_stops_during_a_rebuild(tmp_path: Path, jobs: int, cause: str) -> None:
    _write_stack(tmp_path)
    with _pty_roadie(tmp_path, "--jobs", str(jobs), "--report", "run.jsonl") as roadie:
        api_port, web_port = _wait_for_stack(roadie)
        (tmp_path / "mode.txt").write_text("blocking")
        roadie.send(b"r\n")
        roadie.expect(rb"waiting in bundle\r?\n")
        if cause == "keyboard":
            roadie.send(b"\x03")
            roadie.expect(rb"interrupted: stopping bundle, api, web")
            assert roadie.finish() == 0, roadie.output.decode(errors="replace")
        else:
            api, _ = _stack_pids(tmp_path)
            os.kill(api, signal.SIGTERM)
            roadie.expect(rb"api failed: exited with status -15")
            assert roadie.finish() == 1
    assert not port_is_busy(api_port) and not port_is_busy(web_port)


# (spec) Command line
@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--restart", "api"), "no Roadie run is serving in this project"),
        (("--restart", "api", "--pid", "123"), "run 123 is not serving"),
        (("--restart", "api", "--pid", "0"), "--pid must be a positive process ID"),
        (("--pid", "123"), "--pid requires --restart"),
        (("--restart", "api", "--clean"), "--restart takes only --file and --pid"),
    ],
)
def test_remote_restart_refusals(tmp_path: Path, args: tuple[str, ...], message: str) -> None:
    result = _cli(tmp_path, *args)
    assert result.returncode == 1
    assert message in result.stderr


# (spec) Command line
def test_other_process_restarts_without_a_build_file_or_run_lock(tmp_path: Path) -> None:
    _write_stack(tmp_path)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        api_port, _ = _wait_for_stack(roadie)
        api, web = _stack_pids(tmp_path)
        registry = tmp_path / "target/roadie/serving" / f"{roadie.pid}.json"
        assert json.loads(registry.read_text())["services"] == ["api", "web"]
        missing = _cli(tmp_path, "--restart", "missing")
        assert missing.returncode == 1
        assert "has no service 'missing'; available: api, web" in missing.stderr
        cleaned = _cli(tmp_path, "--clean")
        assert cleaned.returncode == 0, cleaned.stderr
        assert registry.is_file()
        assert not (tmp_path / "target/roadie/build.record.json").exists()

        loaded = (tmp_path / "build.py").read_text()
        write_build(tmp_path, "raise AssertionError('the other process loaded the build file')\n")
        held = acquire_run_lock(tmp_path)
        try:
            result = _cli(tmp_path, "--restart", "api")
            assert result.returncode == 0, result.stderr
            assert result.stdout == f"asked run {roadie.pid} to restart api\n"
            (tmp_path / "build.py").write_text(loaded)
            roadie.expect(rb"waiting for another roadie run")
            assert _stack_pids(tmp_path) == (api, web)
        finally:
            held.release()
        roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
        assert _stack_pids(tmp_path)[0] != api
        assert _stack_pids(tmp_path)[1] == web
        roadie.send(b"q\n")
        assert roadie.finish() == 0
        assert not registry.exists()


# (spec) Command line
def test_remote_restart_selects_one_of_two_serving_runs(tmp_path: Path) -> None:
    _write_stack(tmp_path)
    with (
        _pty_roadie(tmp_path, "--jobs", "1") as first,
        _pty_roadie(tmp_path, "--jobs", "1") as second,
    ):
        first_port, _ = _wait_for_stack(first)
        second_port, _ = _wait_for_stack(second)
        assert first_port != second_port
        ambiguous = _cli(tmp_path, "--restart", "api", parent=999_999_999)
        assert ambiguous.returncode == 1
        assert "--pid" in ambiguous.stderr
        assert str(first.pid) in ambiguous.stderr and str(second.pid) in ambiguous.stderr

        explicit = _cli(tmp_path, "--restart", "api", "--pid", str(first.pid), parent=second.pid)
        assert explicit.returncode == 0, explicit.stderr
        assert f"asked run {first.pid}" in explicit.stdout
        first.expect(rb"api is up: http://127.0.0.1:" + str(first_port).encode())

        inherited = _cli(tmp_path, "--restart", "api", parent=second.pid)
        assert inherited.returncode == 0, inherited.stderr
        assert f"asked run {second.pid}" in inherited.stdout
        second.expect(rb"api is up: http://127.0.0.1:" + str(second_port).encode())
        for roadie in (first, second):
            roadie.send(b"q\n")
            assert roadie.finish() == 0


# (spec) Command line
def test_remote_restart_removes_registration_of_a_killed_run(tmp_path: Path) -> None:
    _write_stack(tmp_path)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        _wait_for_stack(roadie)
        api, web = _stack_pids(tmp_path)
        registry = tmp_path / "target/roadie/serving" / f"{roadie.pid}.json"
        try:
            force_kill_pid(roadie.pid)
            assert roadie.finish() < 0
            assert registry.is_file()
            result = _cli(tmp_path, "--restart", "api")
            assert result.returncode == 1
            assert "no Roadie run is serving in this project" in result.stderr
            assert not registry.exists()
        finally:
            for pid in (api, web):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass


# (spec) Requested result
def test_restart_leaves_a_service_without_a_saved_command_up(tmp_path: Path) -> None:
    _write_stack(tmp_path)
    build = tmp_path / "build.py"
    returned = "return self._start_on_port(\n            lambda port: ((sys.executable, \"stack.py\", \"api\""
    assert _STACK.count(returned) == 1
    build.write_text(
        build.read_text()
        .replace(returned, returned.replace("return", "server =", 1))
        .replace(
            "timeout=5,\n        )\n",
            "timeout=5,\n        )\n"
            "        return RunningProcess(server.process, server.url, server.readers)\n",
            1,
        )
    )
    with _pty_roadie(tmp_path) as roadie:
        api, _ = _wait_for_stack(roadie)
        pids = _stack_pids(tmp_path)
        for command in (b"r\n", b"r api\n"):
            roadie.send(command)
            roadie.expect(rb"api not restarted: its deployment has no saved command")
        roadie.send(b"s\n")
        roadie.expect(rb"api up: ")
        assert port_is_busy(api)
        assert _stack_pids(tmp_path) == pids
        roadie.send(b"q\n")
        assert roadie.finish() == 0


# (spec) Requested result
@pytest.mark.parametrize("failed_launch", [False, True])
def test_restart_keeps_deployment_fields_and_cleans_up_once(
    tmp_path: Path, failed_launch: bool,
) -> None:
    _write_stack(tmp_path)
    build = tmp_path / "build.py"
    start_api = 'return self._start_on_port(\n            lambda port: ((sys.executable, "stack.py", "api"'
    build.write_text(
        build.read_text().replace(
            "@dataclass(eq=False)\nclass Api",
            "from pathlib import Path\n\n"
            "@dataclass(frozen=True, kw_only=True)\n"
            "class ApiProcess(RunningProcess):\n"
            "    cleanup: Path\n\n"
            "    def stop(self):\n"
            "        super().stop()\n"
            "        with self.cleanup.open('a') as stream:\n"
            "            stream.write('cleaned\\n')\n\n"
            "@dataclass(eq=False)\nclass Api",
        ).replace(start_api, start_api.replace("return", "server ="), 1).replace(
            "timeout=5,\n        )\n", "timeout=5,\n        )\n"
            "        return server.extend(ApiProcess, cleanup=self.resolve('cleanup.log'))\n", 1,
        )
    )
    cleanup = tmp_path / "cleanup.log"
    with _pty_roadie(tmp_path) as roadie:
        api_port, _ = _wait_for_stack(roadie)
        original = _stack_pids(tmp_path)
        if failed_launch:
            (tmp_path / "mode.txt").write_text("down")
        roadie.send(b"r api\n")
        if failed_launch:
            roadie.expect(rb"api is down")
            assert not port_is_busy(api_port)
        else:
            roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
            api, web = _stack_pids(tmp_path)
            assert api != original[0] and web == original[1]
        assert not cleanup.exists()
        roadie.send(b"q\n")
        assert roadie.finish() == 0
    assert cleanup.read_text() == "cleaned\n"


# (spec) Requested result
# (spec) Reusing a step
@pytest.mark.parametrize("edited", ["code", "setting", "helper.py", "sub/build.py"])
def test_restart_loads_edits_and_reuses_prepared_steps(tmp_path: Path, edited: str) -> None:
    _write_stack(tmp_path)
    helper = tmp_path / "helper.py"
    helper.write_text("VALUE = 'old helper'\n")
    write_build(
        tmp_path / "sub",
        "class Label(Step[str]):\n    def build(self, run):\n        return 'old sub'\n\nlabel = Label()\n",
    )
    build = tmp_path / "build.py"
    build.write_text(
        "import sys\nfrom pathlib import Path\nfrom roadie.build import Check, include\n"
        "sys.path.insert(0, str(Path(__file__).parent))\nimport helper\n"
        "included = include('sub')\n"
        "before = Check(sys.executable, '-c', \"from pathlib import Path; "
        "Path('setting.txt').write_text('old setting')\")\n"
        + build.read_text().replace(
            "mode: Attribute[Files]", "mode: Attribute[Files]\n    label: Attribute[Step[str]]",
        ).replace(
            "artifact.write_text(mode)",
            "artifact.write_text(f'old code: {helper.VALUE}: {run[self.label]}: {mode}')",
        ).replace(
            'Bundle(Files("mode.txt"))', 'Bundle(Files("mode.txt"), included.label)',
        ).replace("web = default_step(Web(api))", "web = default_step(Web(api, before))").replace(
            "api: Attribute[Api]", "api: Attribute[Api]\n    before: Attribute[Check]",
        )
    )
    with _pty_roadie(tmp_path, "--jobs", "2", "--report", "run.jsonl") as roadie:
        ports = _wait_for_stack(roadie)
        pids = _stack_pids(tmp_path)
        path = build if edited in ("code", "setting") else tmp_path / edited
        label = {"helper.py": "helper", "sub/build.py": "sub"}.get(edited, edited)
        old_timestamp = path.stat()
        path.write_text(path.read_text().replace(f"old {label}", f"new {label}"))
        if edited == "helper.py":
            # Even a same-size save with the old timestamp must ignore cached bytecode.
            os.utime(path, ns=(old_timestamp.st_atime_ns, old_timestamp.st_mtime_ns))
            remote = _cli(tmp_path, "--restart", "api")
            assert remote.returncode == 0, remote.stderr
        else:
            roadie.send(b"r api\n")
        roadie.expect(re.escape(str(path.relative_to(tmp_path)).encode()) + rb" changed; restarting the stack")
        roadie.expect(rb"built bundle")
        roadie.expect(rb"reused bundle")
        new_ports = _wait_for_stack(roadie)
        assert all(port_is_busy(port) for port in new_ports)
        assert all(old != new for old, new in zip(pids, _stack_pids(tmp_path), strict=True))
        if edited == "setting":
            assert (tmp_path / "setting.txt").read_text() == "new setting"
        else:
            assert f"new {label}" in (tmp_path / "target/roadie/bundle.txt").read_text()
        roadie.send(b"q\n")
        assert roadie.finish() == 0
    assert all(not port_is_busy(port) for port in {*ports, *new_ports})
    events = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    assert sum(event["event"] == "run-start" for event in events) == 3
    assert sum(event["event"] == "run-end" for event in events) == 3


# (spec) Requested result
@pytest.mark.parametrize("failure", ["syntax", "step"])
def test_failed_preparation_keeps_both_running_services(tmp_path: Path, failure: str) -> None:
    _write_stack(tmp_path)
    build = tmp_path / "build.py"
    with _pty_roadie(tmp_path, "--report", "run.jsonl") as roadie:
        ports = _wait_for_stack(roadie)
        pids = _stack_pids(tmp_path)
        build.write_text(build.read_text() + ("def invalid(\n" if failure == "syntax" else "# edit\n"))
        (tmp_path / "mode.txt").write_text("broken")
        roadie.send(b"r\n")
        roadie.expect(rb"build.py changed; restarting the stack")
        roadie.expect(rb"SyntaxError" if failure == "syntax" else rb"bundle failed: broken edit")
        roadie.expect(rb"stack not restarted")
        assert _stack_pids(tmp_path) == pids
        assert all(port_is_busy(port) for port in ports)
        roadie.send(b"q\n")
        assert roadie.finish() == 0
    events = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    assert [event["outcome"] for event in events if event["event"] == "run-end"] == [
        "failed", "interrupted",
    ]


# (spec) Requested result
def test_replacement_builds_service_consumers_after_swapping_the_stack(tmp_path: Path) -> None:
    _write_stack(tmp_path)
    build = tmp_path / "build.py"
    original = build.read_text().replace(
        "web = default_step(Web(api))",
        "@dataclass(eq=False)\n"
        "class BackendReady(Step[str]):\n"
        "    api: Attribute[Api]\n"
        "    def build(self, run):\n"
        "        pid = run[self.api].process.pid\n"
        "        self.resolve('ready.pid').write_text(str(pid))\n"
        "        return str(pid)\n\n"
        "ready = BackendReady(api)\n"
        "web = default_step(Web(ready))",
    ).replace("api: Attribute[Api]\n\n    def build", "api: Attribute[Step[str]]\n\n    def build")
    # The requested service changes its backend's name as a result of the edit.
    with _pty_roadie(tmp_path) as roadie:
        _wait_for_stack(roadie)
        original_api, original_web = _stack_pids(tmp_path)
        build.write_text(original.replace('"stack.py", "api"', '"stack.py", "new_api"').replace(
            "api = Api(bundle)\n", "new_api = Api(bundle)\n",
        ).replace("BackendReady(api)", "BackendReady(new_api)"))
        roadie.send(b"r\n")
        roadie.expect(rb"build.py changed; restarting the stack")
        roadie.expect(rb"built bundle")
        roadie.expect(rb"reused bundle")
        roadie.expect(rb"build new_api")
        roadie.expect(rb"build ready")
        roadie.expect(rb"web is up:")
        new_api = int((tmp_path / "new_api.pid").read_text())
        assert new_api != original_api
        assert int((tmp_path / "ready.pid").read_text()) == new_api
        assert _stack_pids(tmp_path)[1] != original_web
        with pytest.raises(ProcessLookupError):
            os.kill(original_api, 0)
        roadie.send(b"q\n")
        assert roadie.finish() == 0


# (spec) Requested result
@pytest.mark.parametrize("stop", ["keyboard", "sigterm"])
def test_interrupt_stops_stack_and_preparation(tmp_path: Path, stop: str) -> None:
    _write_stack(tmp_path)
    build = tmp_path / "build.py"
    with _pty_roadie(tmp_path) as roadie:
        ports = _wait_for_stack(roadie)
        build.write_text(build.read_text().replace(
            "print('waiting in bundle', flush=True)",
            "print('waiting in bundle', __import__('os').getpid(), flush=True)",
        ))
        (tmp_path / "mode.txt").write_text("blocking")
        roadie.send(b"r\n")
        program = roadie.expect(rb"waiting in bundle (\d+)\r?\n")
        if stop == "keyboard":
            roadie.send(b"\x03")
        else:
            os.kill(roadie.pid, signal.SIGTERM)
        assert roadie.finish() == 0
        with pytest.raises(ProcessLookupError):
            os.kill(int(program.group(1)), 0)
    assert all(not port_is_busy(port) for port in ports)


# (spec) Requested result
@pytest.mark.parametrize("action", ["r", "q", "keyboard", "sigterm"])
def test_failed_replacement_waits_for_a_terminal_command(tmp_path: Path, action: str) -> None:
    _write_stack(tmp_path)
    build = tmp_path / "build.py"
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        ports = _wait_for_stack(roadie)
        build.write_text(build.read_text() + "\n# edited\n")
        (tmp_path / "mode.txt").write_text("down")
        roadie.send(b"r\n")
        roadie.expect(rb"api failed: .*exited with status 4 before becoming ready")
        roadie.expect(rb"stack is down \(r to try again, q to stop\)")
        assert all(not port_is_busy(port) for port in ports)
        match action:
            case "r":
                (tmp_path / "mode.txt").write_text("good again")
                roadie.send(b"r\n")
                new_ports = _wait_for_stack(roadie)
                assert all(port_is_busy(port) for port in new_ports)
                roadie.send(b"q\n")
            case "q":
                roadie.send(b"q\n")
            case "keyboard":
                roadie.send(b"\x03")
            case "sigterm":
                os.kill(roadie.pid, signal.SIGTERM)
        assert roadie.finish() == 0


# (spec) Requested result
def test_failed_replacement_without_a_terminal_exits(tmp_path: Path) -> None:
    _write_stack(tmp_path)
    build = tmp_path / "build.py"
    with _headless_roadie(tmp_path, "--jobs", "1") as roadie:
        ports = _wait_for_stack(roadie)
        build.write_text(build.read_text() + "\n# edited\n")
        (tmp_path / "mode.txt").write_text("down")
        remote = _cli(tmp_path, "--restart", "api")
        assert remote.returncode == 0, remote.stderr
        roadie.expect(rb"api failed: .*exited with status 4 before becoming ready")
        assert roadie.finish() == 1
    assert all(not port_is_busy(port) for port in ports)


# (spec) Requested result
def test_failed_first_start_exits_even_with_a_terminal(tmp_path: Path) -> None:
    _write_stack(tmp_path)
    (tmp_path / "mode.txt").write_text("down")
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        roadie.expect(rb"api failed: .*exited with status 4 before becoming ready")
        assert roadie.finish() == 1
        assert b"stack is down" not in roadie.output


# (spec) Requested result
@pytest.mark.parametrize("jobs", [1, 2])
def test_saved_files_restart_only_affected_services(tmp_path: Path, jobs: int) -> None:
    build = _watch_stack(tmp_path, "Api", "Web")
    build.write_text(build.read_text().replace(
        "api: Attribute[Api]", "api: Attribute[Api]\n    files: Attribute[Files]",
    ).replace("Web(api)", "Web(api, Files('web.txt'))"))
    web_source = tmp_path / "web.txt"
    web_source.write_text("first")
    mode = tmp_path / "mode.txt"
    with _pty_roadie(tmp_path, "--jobs", str(jobs)) as roadie:
        api_port, web_port = _wait_for_stack(roadie)
        roadie.expect(rb"watching for changes, h for help, Ctrl-C to stop")
        first_api, first_web = _stack_pids(tmp_path)

        mode.write_text(mode.read_text())
        roadie.expect(rb"changed: mode.txt")
        roadie.expect(rb"reused bundle")
        roadie.send(b"s\n")
        roadie.expect(rb"web up:")
        assert _stack_pids(tmp_path) == (first_api, first_web)

        mode.write_text("broken")
        roadie.expect(rb"bundle failed: broken edit")
        roadie.expect(rb"waiting for changes")
        assert _stack_pids(tmp_path) == (first_api, first_web)
        roadie.expect_no_output(rb"bundle failed: broken edit", 1.2)

        mode.write_text("fixed")
        roadie.expect(rb"changed: mode.txt")
        roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
        fixed_api, same_web = _stack_pids(tmp_path)
        assert fixed_api != first_api and same_web == first_web

        web_source.write_text("second")
        roadie.expect(rb"changed: web.txt")
        roadie.expect(rb"web is up: http://127.0.0.1:" + str(web_port).encode())
        api, web = _stack_pids(tmp_path)
        assert api == fixed_api and web != first_web
        roadie.send(b"r api\n")
        roadie.expect(rb"reused bundle")
        roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
        assert _stack_pids(tmp_path)[0] != fixed_api
        roadie.send(b"q\n")
        assert roadie.finish() == 0


# (spec) Requested result
def test_watcher_observes_an_edit_made_during_a_rebuild(tmp_path: Path) -> None:
    build = _watch_stack(tmp_path, "Api")
    mode = tmp_path / "mode.txt"
    with socket.create_server(("127.0.0.1", 0)) as gate:
        gate.settimeout(15)
        _gate_bundle(build, gate.getsockname()[1])
        with _pty_roadie(tmp_path, "--jobs", "2") as roadie:
            api_port, _ = _wait_for_stack(roadie)
            old_api, web = _stack_pids(tmp_path)
            mode.write_text("blocking")
            client, _ = gate.accept()
            with client:
                assert _stack_pids(tmp_path) == (old_api, web)
                mode.write_text("saved during rebuild")
                client.sendall(b"x")
            ready = rb"api is up: http://127.0.0.1:" + str(api_port).encode()
            roadie.expect(ready)
            roadie.expect(rb"changed: mode.txt")
            roadie.expect(ready)
            assert (tmp_path / "target/roadie/bundle.txt").read_text() == "saved during rebuild"
            assert _stack_pids(tmp_path)[1] == web
            roadie.send(b"q\n")
            assert roadie.finish() == 0


# (spec) Requested result
def test_watcher_observes_an_edit_made_while_the_stack_starts(tmp_path: Path) -> None:
    build = _watch_stack(tmp_path, "Api")
    mode = tmp_path / "mode.txt"
    mode.write_text("blocking")
    with socket.create_server(("127.0.0.1", 0)) as gate:
        gate.settimeout(15)
        _gate_bundle(build, gate.getsockname()[1])
        with _headless_roadie(tmp_path, "--jobs", "1") as roadie:
            client, _ = gate.accept()
            with client:
                mode.write_text("saved during start")
                client.sendall(b"x")
            api_port, _ = _wait_for_stack(roadie)
            roadie.expect(rb"changed: mode.txt")
            roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
            assert (tmp_path / "target/roadie/bundle.txt").read_text() == "saved during start"
            os.kill(roadie.pid, signal.SIGTERM)
            assert roadie.finish() == 0


# (spec) Requested result
@pytest.mark.parametrize("cause", ["failed start", "crash"])
def test_a_save_brings_back_a_down_service_at_the_content_it_last_ran(
    tmp_path: Path, cause: str,
) -> None:
    _watch_stack(tmp_path, "Api")
    _exit_stack_service_on_signal(tmp_path, 3)
    mode = tmp_path / "mode.txt"
    with _headless_roadie(tmp_path, "--jobs", "1") as roadie:
        api_port, _ = _wait_for_stack(roadie)
        api, web = _stack_pids(tmp_path)
        if cause == "crash":
            os.kill(api, signal.SIGUSR1)
        else:
            mode.write_text("down")
        roadie.expect(rb"api is down")
        mode.write_text("good")
        roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
        new_api, same_web = _stack_pids(tmp_path)
        assert new_api != api and same_web == web
        os.kill(roadie.pid, signal.SIGTERM)
        assert roadie.finish() == 0


# (spec) Requested result
def test_headless_watched_stack_reloads_and_recovers_on_save(tmp_path: Path) -> None:
    build = _watch_stack(tmp_path, "Api")
    with _headless_roadie(tmp_path, "--jobs", "1") as roadie:
        ports = _wait_for_stack(roadie)
        original = _stack_pids(tmp_path)
        build.write_text(build.read_text() + "\n# edited\n")
        roadie.expect(rb"changed: build.py")
        roadie.expect(rb"build.py changed; restarting the stack")
        _wait_for_stack(roadie)
        assert all(old != new for old, new in zip(original, _stack_pids(tmp_path), strict=True))

        build.write_text(build.read_text() + "# next edit\n")
        (tmp_path / "mode.txt").write_text("down")
        roadie.expect(rb"api failed: .*exited with status 4 before becoming ready")
        roadie.expect(rb"stack is down \(r to try again, q to stop\)")
        (tmp_path / "mode.txt").write_text("good again")
        roadie.expect(rb"changed: .*mode.txt")
        restarted_ports = _wait_for_stack(roadie)
        assert all(port_is_busy(port) for port in restarted_ports)
        os.kill(roadie.pid, signal.SIGTERM)
        assert roadie.finish() == 0
    assert all(not port_is_busy(port) for port in {*ports, *restarted_ports})


# (spec) Requested result
@pytest.mark.parametrize(("status", "trigger"), [(0, "save"), (3, "terminal"), (3, "remote")])
def test_watched_service_waits_for_an_explicit_recovery_trigger(
    tmp_path: Path, status: int, trigger: str,
) -> None:
    _watch_stack(tmp_path, "Api")
    _exit_stack_service_on_signal(tmp_path, status)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        api_port, web_port = _wait_for_stack(roadie)
        api, web = _stack_pids(tmp_path)
        os.kill(api, signal.SIGUSR1)
        roadie.expect(f"api is down: exited with status {status}; waiting for changes".encode())
        roadie.expect_no_output(rb"api is up:", 1.2)
        assert _stack_pids(tmp_path) == (api, web)
        assert not port_is_busy(api_port) and port_is_busy(web_port)
        match trigger:
            case "save":
                (tmp_path / "mode.txt").write_text("fixed")
            case "terminal":
                roadie.send(b"r\n")
            case "remote":
                remote = _cli(tmp_path, "--restart", "api")
                assert remote.returncode == 0, remote.stderr
        roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
        new_api, same_web = _stack_pids(tmp_path)
        assert new_api != api and same_web == web
        roadie.send(b"q\n")
        assert roadie.finish() == 0


# (spec) Requested result
@pytest.mark.parametrize(("watched", "status"), [(False, 3), (True, 0)])
def test_unwatched_exit_and_requested_clean_exit_stop_the_stack(
    tmp_path: Path, watched: bool, status: int,
) -> None:
    _watch_stack(tmp_path, *("Api", "Web") if watched else ("Api",))
    _exit_stack_service_on_signal(tmp_path, status)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        ports = _wait_for_stack(roadie)
        os.kill(_stack_pids(tmp_path)[1], signal.SIGUSR1)
        roadie.expect(rb"web exited" if status == 0 else rb"web failed: exited with status 3")
        assert roadie.finish() == (1 if status else 0)
    assert all(not port_is_busy(port) for port in ports)


# (spec) Requested result
def test_restart_without_a_name_includes_a_down_requested_service(tmp_path: Path) -> None:
    _watch_stack(tmp_path, "Web")
    _exit_stack_service_on_signal(tmp_path, 3)
    with _pty_roadie(tmp_path, "--jobs", "1") as roadie:
        _, web_port = _wait_for_stack(roadie)
        web = _stack_pids(tmp_path)[1]
        os.kill(web, signal.SIGUSR1)
        roadie.expect(rb"web is down: exited with status 3; waiting for changes")
        roadie.send(b"r\n")
        roadie.expect(rb"web is up: http://127.0.0.1:" + str(web_port).encode())
        assert _stack_pids(tmp_path)[1] != web
        roadie.send(b"q\n")
        assert roadie.finish() == 0


# (spec) Requested result
def test_watched_service_can_crash_during_its_rebuild(tmp_path: Path) -> None:
    build = _watch_stack(tmp_path, "Api")
    _exit_stack_service_on_signal(tmp_path, 3)
    with socket.create_server(("127.0.0.1", 0)) as gate:
        gate.settimeout(15)
        _gate_bundle(build, gate.getsockname()[1])
        with _pty_roadie(tmp_path, "--jobs", "2") as roadie:
            api_port, web_port = _wait_for_stack(roadie)
            api, web = _stack_pids(tmp_path)
            (tmp_path / "mode.txt").write_text("blocking")
            client, _ = gate.accept()
            with client:
                os.kill(api, signal.SIGUSR1)
                roadie.expect(rb"api is down: exited with status 3; waiting for changes")
                assert port_is_busy(web_port)
                client.sendall(b"x")
            roadie.expect(rb"api is up: http://127.0.0.1:" + str(api_port).encode())
            new_api, same_web = _stack_pids(tmp_path)
            assert new_api != api and same_web == web
            roadie.send(b"q\n")
            assert roadie.finish() == 0


def _write_http_stack(
    root: Path, api_port: int, web_port: int | None = None, *, watch: bool = False,
) -> Path:
    server = (
        "import os, sys\n"
        "from http.server import BaseHTTPRequestHandler\n"
        "from socketserver import TCPServer\n"
        "class Server(TCPServer):\n"
        "    allow_reuse_address = True\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(f'{os.getpid()} {message}'.encode())\n"
        "with Server(('127.0.0.1', int(sys.argv[1])), Handler) as server:\n"
        "    server.serve_forever()\n"
    )
    source = root / "api.py"
    source.write_text("message = 'old'\n" + server)
    (root / "web.py").write_text("message = ' '.join(__import__('sys').argv[2:]).strip()\n" + server)
    write_build(
        root,
        "import sys\n"
        "from dataclasses import dataclass\n"
        "@dataclass(eq=False)\n"
        "class Program(File):\n"
        "    inputs: Attribute[Files]\n"
        "    def build(self, run):\n"
        "        source = self.resolve('api.py')\n"
        "        contents = source.read_text()\n"
        "        compile(contents, str(source), 'exec')\n"
        "        result = run.artifact(self, '.py')\n"
        "        result.write_text(contents)\n"
        "        return result\n"
        "@dataclass(eq=False)\n"
        "class Api(HttpService):\n"
        f"    restart_on_save = {watch!r}\n"
        "    program: Attribute[Program]\n"
        "    preferred: Attribute[int]\n"
        "    def build(self, run):\n"
        "        return self._start_on_port(\n"
        "            lambda port: ((sys.executable, str(run[self.program]), str(port)), None),\n"
        "            preferred=self.preferred, timeout=5,\n"
        "        )\n"
        "@dataclass(eq=False)\n"
        "class Web(HttpService):\n"
        "    api: Attribute[Api]\n"
        "    preferred: Attribute[int | None]\n"
        f"    setting: Attribute[str] = {'old web' if watch else ''!r}\n"
        "    def build(self, run):\n"
        "        return self._start_on_port(\n"
        "            lambda port: ((sys.executable, 'web.py', str(port), run[self.api].url, self.setting), None),\n"
        "            preferred=self.preferred, timeout=5,\n"
        "        )\n"
        "program = Program(Files('api.py'))\n"
        f"api = Api(program, {api_port})\n"
        f"web = Web(api, {web_port})\n",
    )
    return source


def _sample(url: str) -> tuple[int, str]:
    with urllib.request.urlopen(url, timeout=3) as response:
        pid, message = response.read().decode().split(" ", 1)
    return int(pid), message


# (spec) Requested result
def test_two_service_stack_rebuilds_and_restarts_through_the_cli(tmp_path: Path) -> None:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        preferred = held.getsockname()[1]
        held.settimeout(3)
        source = _write_http_stack(tmp_path, preferred)
        original = source.read_text()
        with _pty_roadie(tmp_path, "--jobs", "2", "web") as roadie:
            fallback = int(roadie.expect(
                rb"port " + str(preferred).encode() + rb" is in use; trying (\d+)"
            )[1])
            assert fallback != preferred
            web_url = roadie.expect(rb"web is up: (http://127.0.0.1:\d+)")[1].decode()
            api_url = f"http://127.0.0.1:{fallback}"
            api_pid, message = _sample(api_url)
            web_pid, upstream = _sample(web_url)
            assert message == "old" and upstream == api_url
            # Drain Roadie's completed probe, then show the original listener still accepts.
            probe, _ = held.accept()
            with probe:
                probe.settimeout(3)
                assert probe.recv(1) == b""
            with socket.create_connection(("127.0.0.1", preferred), timeout=3) as test_client:
                connection, _ = held.accept()
                with connection:
                    connection.sendall(b"x")
                    assert test_client.recv(1) == b"x"

            source.write_text("def broken(\n")
            roadie.send(b"r\n")
            roadie.expect(rb"api not restarted")
            assert _sample(api_url) == (api_pid, "old")
            assert _sample(web_url) == (web_pid, api_url)

            source.write_text(original.replace("message = 'old'", "message = 'new'"))
            roadie.send(b"r\n")
            roadie.expect(rb"api is up: " + re.escape(api_url.encode()))
            next_pid, message = _sample(api_url)
            assert next_pid != api_pid and message == "new"
            assert _sample(web_url) == (web_pid, api_url)

            answer = _cli(tmp_path, "--restart", "api")
            assert answer.returncode == 0, answer.stderr
            assert answer.stdout == f"asked run {roadie.pid} to restart api\n"
            roadie.expect(rb"api is up: " + re.escape(api_url.encode()))
            newest_pid, message = _sample(api_url)
            assert newest_pid != next_pid and message == "new"
            assert _sample(web_url) == (web_pid, api_url)

            force_kill_pid(newest_pid)
            roadie.expect(rb"api failed: exited with status -9")
            assert roadie.finish() == 1
            assert not port_is_busy(fallback)
            assert not port_is_busy(int(web_url.rsplit(":", 1)[1]))


# (spec) Requested result
def test_saving_and_recovering_a_running_stack_through_the_cli(tmp_path: Path) -> None:
    with (
        socket.create_server(("127.0.0.1", 0)) as api_socket,
        socket.create_server(("127.0.0.1", 0)) as web_socket,
    ):
        api_port = api_socket.getsockname()[1]
        web_port = web_socket.getsockname()[1]
        source = _write_http_stack(tmp_path, api_port, web_port, watch=True)
    api_url = f"http://127.0.0.1:{api_port}"
    web_url = f"http://127.0.0.1:{web_port}"
    build = tmp_path / "build.py"
    original_source = source.read_text()
    original_build = build.read_text()

    with _headless_roadie(tmp_path, "--jobs", "2", "web") as roadie:
        ready = rb"web is up: " + re.escape(web_url.encode())
        api_ready = rb"api is up: " + re.escape(api_url.encode())
        roadie.expect(ready + rb" \(watching for changes, h for help, Ctrl-C to stop\)")
        api, initial = _sample(api_url)
        web, setting = _sample(web_url)
        assert initial == "old" and setting == f"{api_url} old web"

        source.write_text("def broken(\n")
        roadie.expect(rb"changed: api.py")
        roadie.expect(rb"waiting for changes")
        assert _sample(api_url) == (api, "old")
        assert _sample(web_url) == (web, setting)

        source.write_text(original_source.replace("message = 'old'", "message = 'new'"))
        roadie.expect(api_ready)
        updated_api, content = _sample(api_url)
        assert updated_api != api and content == "new"
        assert _sample(web_url) == (web, setting)

        force_kill_pid(updated_api)
        roadie.expect(rb"api is down: exited with status -9; waiting for changes")
        assert _sample(web_url) == (web, setting)
        source.write_text(original_source.replace("message = 'old'", "message = 'recovered'"))
        roadie.expect(api_ready)
        recovered_api, content = _sample(api_url)
        assert recovered_api != updated_api and content == "recovered"

        build.write_text(original_build + "\ndef broken(\n")
        roadie.expect(rb"build.py changed; restarting the stack")
        roadie.expect(rb"stack not restarted")
        assert _sample(api_url) == (recovered_api, "recovered")
        assert _sample(web_url) == (web, setting)

        build.write_text(original_build.replace("old web", "new web"))
        roadie.expect(ready)
        swapped_api, content = _sample(api_url)
        swapped_web, updated_setting = _sample(web_url)
        assert swapped_api != recovered_api and content == "recovered"
        assert swapped_web != web and updated_setting == f"{api_url} new web"
        registry = tmp_path / "target/roadie/serving" / f"{roadie.pid}.json"
        assert registry.is_file()

        os.kill(roadie.pid, signal.SIGTERM)
        assert roadie.finish() == 0
        assert not registry.exists()
    assert not port_is_busy(api_port) and not port_is_busy(web_port)
