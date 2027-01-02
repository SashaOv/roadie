import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import weakref
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from fixtures.http_service import HealthServer
from support import posix_only

from roadie.engine import process as processes
from roadie.system import process as system_process


def test_loopback_http_fixture_does_not_resolve_hostnames(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject_lookup(host: str) -> str:
        pytest.fail(f"loopback HTTP fixture tried to resolve {host}")

    monkeypatch.setattr(socket, "getfqdn", reject_lookup)
    with HealthServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
        assert server.server_name == "127.0.0.1"
        assert server.server_port == server.server_address[1]


# (spec) Teardown
@posix_only
def test_sigterm_takes_the_same_cleanup_path_as_ctrl_c() -> None:
    previous = signal.getsignal(signal.SIGTERM)

    with pytest.raises(KeyboardInterrupt), processes.interrupt_on_terminate():
        os.kill(os.getpid(), signal.SIGTERM)

    assert signal.getsignal(signal.SIGTERM) is previous


# (spec) Teardown
def test_an_interrupt_stops_a_console_program_at_once(tmp_path: Path) -> None:
    """A console program on Windows has no window to close, so a polite
    taskkill fails; the interrupt must not leave it running."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path)
    try:
        system_process.interrupt_process(process, session=False)
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


# (spec) Step helpers
def test_stopping_a_server_stops_its_tree_not_only_the_wrapper(tmp_path: Path) -> None:
    """`cargo run` and `pnpm dev` hold the port in a grandchild, so a stop that
    signals only the wrapper leaves the port held."""
    pid_file = tmp_path / "child.pid"
    process = system_process.spawn_in_own_group(
        (
            sys.executable,
            "-c",
            (
                "import subprocess, sys, time\n"
                "from pathlib import Path\n"
                f"pid_file = Path({str(pid_file)!r})\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                "pid_file.write_text(str(child.pid))\n"
                "time.sleep(120)\n"
            ),
        ),
        cwd=tmp_path,
    )
    child: int | None = None
    try:
        deadline = time.monotonic() + 10
        while not pid_file.is_file() or not pid_file.read_text().strip():
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail("child never reported its pid")
            time.sleep(0.05)
        child = int(pid_file.read_text().strip())
        begin = time.monotonic()
        processes.stop_process_tree(process)
        # A console program on Windows cannot be asked to close, only killed;
        # the stop must not wait out the grace period for it.
        assert time.monotonic() - begin < 5
        assert process.poll() is not None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except OSError:
                return
            time.sleep(0.05)
        pytest.fail(f"child {child} survived the stop")
    finally:
        if process.poll() is None:
            process.kill()
        if child is not None:
            try:
                os.kill(child, 9)
            except OSError:
                pass


# (spec) Step helpers
@posix_only
def test_stopping_a_server_stops_its_forked_grandchild(tmp_path: Path) -> None:
    """`cargo run` and `pnpm dev` hold the port in a grandchild, so a stop that
    signals only the wrapper leaves the port held."""
    if os.environ.get("RUNNER_ENVIRONMENT") == "self-hosted":
        pytest.skip(
            "self-hosted Actions runners leave start_new_session grandchildren "
            "unkillable from the job process after the wrapper exits"
        )
    pid_file = tmp_path / "grandchild.pid"
    process = system_process.spawn_in_own_group(
        (
            sys.executable,
            "-c",
            ("import os, time\n"
            f"from pathlib import Path\n"
            f"pid_file = Path({str(pid_file)!r})\n"
            "child = os.fork()\n"
            "if child == 0:\n"
            "    time.sleep(120)\n"
            "else:\n"
            "    pid_file.write_text(str(child))\n"
            "    os.waitpid(child, 0)\n"),
        ),
        cwd=tmp_path,
    )
    deadline = time.monotonic() + 10
    while not pid_file.read_text().strip() if pid_file.exists() else True:
        if time.monotonic() > deadline:
            process.kill()
            pytest.fail("grandchild never reported its pid")
        time.sleep(0.05)
    grandchild = int(pid_file.read_text().strip())

    processes.stop_process_tree(process)

    assert process.poll() is not None
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(grandchild, 9)
    pytest.fail(f"grandchild {grandchild} survived the stop")


# (spec) Step helpers
@posix_only
def test_stopping_reaches_a_descendant_outside_the_process_group(tmp_path: Path) -> None:
    """A grandchild can leave the wrapper's process group; stopping still finds it."""
    pid_file = tmp_path / "child.pid"
    process = system_process.spawn_in_own_group(
        (
            sys.executable,
            "-c",
            (
                "import subprocess, sys, time\n"
                "from pathlib import Path\n"
                f"pid_file = Path({str(pid_file)!r})\n"
                "child = subprocess.Popen(\n"
                "    [sys.executable, '-c', 'import time; time.sleep(120)'],\n"
                "    start_new_session=True,\n"
                ")\n"
                "pid_file.write_text(str(child.pid))\n"
                "time.sleep(120)\n"
            ),
        ),
        cwd=tmp_path,
    )
    child: int | None = None
    try:
        deadline = time.monotonic() + 10
        while not pid_file.is_file() or not pid_file.read_text().strip():
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail("child never reported its pid")
            time.sleep(0.05)
        child = int(pid_file.read_text().strip())
        processes.stop_process_tree(process)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        pytest.fail(f"child {child} survived the stop")
    finally:
        if process.poll() is None:
            process.kill()
        if child is not None:
            try:
                os.kill(child, 9)
            except ProcessLookupError:
                pass


# (spec) Step helpers
@posix_only
def test_ps_discovery_keeps_the_root_when_ps_cannot_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("no ps")

    monkeypatch.setattr(system_process.subprocess, "run", fail)
    assert system_process._ps_descendant_pids(os.getpid()) == (os.getpid(),)


# (spec) Step helpers
@posix_only
def test_ps_discovery_skips_lines_that_are_not_pids(monkeypatch: pytest.MonkeyPatch) -> None:
    class Completed:
        returncode = 0
        stdout = "nope\n"

    monkeypatch.setattr(system_process.subprocess, "run", lambda *_args, **_kwargs: Completed())
    assert system_process._ps_descendant_pids(4) == (4,)


# (spec) Step helpers
def test_running_process_waits_for_port_and_stops() -> None:
    port = processes.available_port()
    server = processes.Command(
        # Keep accepting: the readiness poll is itself a connection.
        (sys.executable, "-c", ("import socket; s = socket.socket(); "
         f"s.bind(('127.0.0.1', {port})); s.listen()\n"
         "while True: s.accept()[0].close()")),
        cwd=Path.cwd(),
    ).start(port=port, timeout=5)
    try:
        assert processes.port_is_busy(port)
        assert server.url == f"http://127.0.0.1:{port}"
    finally:
        server.stop()
    assert server.process.poll() is not None
    assert not processes.port_is_busy(port)


# (spec) Step helpers
@pytest.mark.parametrize("already_exited", [True, False])
def test_ready_listener_cannot_hide_an_exited_process(
    already_exited: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with subprocess.Popen(
            [sys.executable, "-c", "input(); raise SystemExit(7)"],
            cwd=tmp_path, stdin=subprocess.PIPE,
        ) as child:
            assert child.stdin is not None
            if already_exited:
                child.stdin.write(b"\n")
                child.stdin.flush()
                child.wait(timeout=5)
            is_busy = processes.port_is_busy

            def probe(port: int) -> bool:
                if not already_exited:
                    assert child.stdin is not None
                    child.stdin.write(b"\n")
                    child.stdin.flush()
                    child.wait(timeout=5)
                return is_busy(port)

            monkeypatch.setattr(processes, "port_is_busy", probe)
            with pytest.raises(
                processes.ServerExitedBeforeReady, match="exited with status 7 before becoming ready"
            ) as error:
                processes.wait_for_port(child, port=port)
            assert error.value.status == 7


# (spec) Step helpers
@pytest.mark.parametrize("ending", ["exit", "timeout"])
def test_running_process_cleans_up_failed_start(ending: str, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[subprocess.Popen[bytes]] = []
    original = processes.spawn_in_own_group

    def spawn(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        child = original(*args, **kwargs)
        started.append(child)
        return child

    monkeypatch.setattr(processes, "spawn_in_own_group", spawn)
    command = "raise SystemExit(7)" if ending == "exit" else "import threading; threading.Event().wait()"
    reason = (
        f"{re.escape(Path(sys.executable).name)} exited with status 7 before becoming ready"
        if ending == "exit"
        else f"{re.escape(Path(sys.executable).name)} did not start listening"
    )
    with pytest.raises(SystemExit, match=reason):
        processes.Command((sys.executable, "-c", command), cwd=Path.cwd()).start(port=processes.available_port(), timeout=0.5)
    assert len(started) == 1
    assert started[0].poll() is not None


# (spec) Step helpers
@pytest.mark.parametrize("ending", ["exit", "timeout"])
@pytest.mark.parametrize(
    ("command", "name"),
    [
        (("tool",), "tool"),
        (["tool", "serve"], "tool serve"),
        (("tool", "dev", "server"), "tool dev server"),
        (("tool", "dev", "server", "extra"), "tool dev server"),
        (("tool", "--config", "settings"), "tool"),
        (("tool", "serve", "--port", "43210"), "tool serve"),
        (("tool", "serve local"), "tool 'serve local'"),
        ((b"tool", b"serve"), "tool serve"),
        ("tool", "tool"),
        (b"tool", "tool"),
        (Path("tool"), "tool"),
    ],
)
def test_startup_errors_identify_the_command(
    command: object, name: str, ending: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "bin" / "tool"
    if isinstance(command, (tuple, list)):
        command = [executable, *command[1:]]
    elif isinstance(command, bytes):
        command = os.fsencode(executable)
    elif isinstance(command, Path):
        command = executable
    else:
        command = str(executable)

    class Process:
        args = command

        def poll(self) -> int | None:
            return 7 if ending == "exit" else None

    monkeypatch.setattr(processes, "port_is_busy", lambda port: False)
    with pytest.raises(SystemExit) as error:
        processes.wait_for_port(Process(), port=43210, timeout=0)
    reason = (
        "exited with status 7 before becoming ready"
        if ending == "exit"
        else "did not start listening on port 43210 within 0s"
    )
    assert str(error.value) == f"{name} {reason}"


# (spec) Step helpers
def test_http_start_waits_until_the_health_path_returns_200() -> None:
    port = processes.available_port()
    server = processes.Command(
        (sys.executable, str(Path(__file__).parents[1] / "fixtures/http_service.py"), str(port)),
        cwd=Path.cwd(),
    ).start(port=port, health_path="/health", timeout=5)
    try:
        with urllib.request.urlopen(f"{server.url}/health", timeout=1) as response:
            assert response.status == 200
    finally:
        server.stop()


# (spec) Step helpers
@pytest.mark.parametrize("ending", ["exit", "timeout"])
def test_http_start_fails_when_the_process_exits_or_never_returns_200(ending: str) -> None:
    port = processes.available_port()
    if ending == "exit":
        command = (
            "import socket, time; "
            f"s = socket.socket(); s.bind(('127.0.0.1', {port})); s.listen(); "
            "time.sleep(0.3); raise SystemExit(4)"
        )
        reason = "exited with status 4 before becoming ready"
        timeout = 2
    else:
        command = "import time; time.sleep(30)"
        reason = f"did not become ready at http://127.0.0.1:{port}/health within 0.4s"
        timeout = 0.4
    with pytest.raises(SystemExit, match=re.escape(reason)):
        processes.Command(
            (sys.executable, "-c", command), cwd=Path.cwd()
        ).start(port=port, health_path="/health", timeout=timeout)


# (spec) Step helpers
def test_command_start_requires_a_directory() -> None:
    with pytest.raises(TypeError):
        processes.Command((sys.executable, "-c", "pass"))  # type: ignore[call-arg]


class _InterruptedLock:
    """Deliver a signal just after `Popen` takes its lock, before its `try`."""

    def __init__(self, number: signal.Signals) -> None:
        self._lock = threading.Lock()
        self._number: signal.Signals | None = number

    def acquire(self, blocking: bool = True) -> bool:
        taken = self._lock.acquire(blocking)
        number, self._number = self._number, None
        if number is not None:
            signal.raise_signal(number)
        return taken

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()


# (spec) Teardown
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_an_interrupt_during_a_wait_leaves_the_process_waitable(
    number: signal.Signals, monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        monkeypatch.setattr(process, "_waitpid_lock", _InterruptedLock(number))
        with processes.interrupt_on_terminate():
            # `poll` takes the lock on every Python version; 3.15's timed `wait` may not.
            with pytest.raises(KeyboardInterrupt), processes.hold_interrupt():
                process.poll()
            process.kill()
            assert process.wait(timeout=10) != 0
    finally:
        process.kill()
        signal.signal(signal.SIGINT, previous)


# (spec) Teardown
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_an_interrupt_that_python_discards_still_ends_the_next_wait(number: signal.Signals) -> None:
    class Collected:
        pass

    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        with processes.interrupt_on_terminate():
            collected = Collected()
            # Python ignores an exception raised in a weak reference's callback.
            reference = weakref.ref(collected, lambda _: signal.raise_signal(number))
            del collected
            assert reference() is None
            with pytest.raises(KeyboardInterrupt):
                processes.wait_interruptibly(process)
            assert process.poll() is None
            # The interrupt is raised once, so the cleanup after it can wait.
            with processes.hold_interrupt():
                pass
    finally:
        process.kill()
        process.wait()
        signal.signal(signal.SIGINT, previous)
