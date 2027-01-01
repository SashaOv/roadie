import io
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from support import (
    FIXTURES,
    FakeDeployment,
    execute,
    fake_server,
    posix_only,
    write_build,
)

from roadie import cli
from roadie.build import (
    Attribute,
    HttpService,
    Service,
    Step,
)
from roadie.engine import step
from roadie.engine.errors import StepFailed
from roadie.engine.process import (
    RunningProcess,
    ServerExitedBeforeReady,
    available_port,
)
from roadie.engine.run import Run


# (spec) Step kinds
# (spec) Teardown
@pytest.mark.parametrize("ending", ["success", "failure", "interrupt"])
def test_service_process_is_stopped_after_run(ending: str) -> None:
    started: list[RunningProcess] = []

    class Server(Service):
        def build(self, run: Run) -> RunningProcess:
            port = available_port()
            server = self._start_cmd(
                sys.executable,
                "-c",
                # Keep accepting: the readiness poll is itself a connection.
                (
                    "import socket; s = socket.socket(); "
                    f"s.bind(('127.0.0.1', {port})); s.listen()\n"
                    "while True: s.accept()[0].close()"
                ),
                port=port,
                timeout=5,
            )
            started.append(server)
            return server

    @dataclass(eq=False)
    class Consumer(Step[None]):
        server: Attribute[Service]

        def build(self, run: Run) -> None:
            assert run[self.server].process.poll() is None
            if ending == "failure":
                raise RuntimeError("failed")
            if ending == "interrupt":
                raise KeyboardInterrupt

    server = Server()
    try:
        if ending == "success":
            execute([server, Consumer(server)])
        else:
            with pytest.raises(
                KeyboardInterrupt if ending == "interrupt" else StepFailed
            ):
                execute([server, Consumer(server)])
        assert started[0].process.poll() is not None
    finally:
        for child in started:
            child.stop()


# (spec) Step kinds
# (spec) Reusing a step
def test_service_steps_are_not_reusable() -> None:
    assert Step.reusable is True
    assert Service.reusable is False


# (spec) Step kinds
def test_http_service_waits_for_its_health_path_and_fails_when_the_process_exits(tmp_path: Path) -> None:
    port = available_port()
    ready = tmp_path / "ready"

    class Api(HttpService):
        health_path = "/health"

        def build(self, run: Run) -> RunningProcess:
            return self._start_cmd(
                sys.executable, str(FIXTURES / "http_service.py"), str(port), str(ready),
                port=port, timeout=5,
            )

    @dataclass(eq=False)
    class After(Step[None]):
        server: Attribute[Service]

        def build(self, run: Run) -> None:
            return None

    api = Api()
    api.name = "api"
    execute([api, After(api)])
    assert ready.read_text() == "ok"

    class Exits(HttpService):
        def build(self, run: Run) -> RunningProcess:
            listen = available_port()
            command = (
                "import socket, time; "
                f"s = socket.socket(); s.bind(('127.0.0.1', {listen})); s.listen(); "
                "time.sleep(0.3); raise SystemExit(4)"
            )
            return self._start_cmd(sys.executable, "-c", command, port=listen, timeout=2)

    dead = Exits()
    dead.name = "api"
    with pytest.raises(StepFailed, match="api failed:.*exited with status 4 before becoming ready"):
        execute([dead])


# (spec) Requested result
def test_requested_service_stays_up_until_ctrl_c(capsys: pytest.CaptureFixture[str]) -> None:
    deployment = FakeDeployment(interrupt=True)

    def release() -> None:
        assert deployment.waiting.wait(2)
        assert deployment.stopped is False
        deployment.release.set()

    threading.Thread(target=release).start()
    execute([fake_server(deployment)])
    assert deployment.stopped is True
    output = capsys.readouterr().out
    assert "server is up: http://127.0.0.1:9 (Ctrl-C to stop)" in output
    assert "server exited" not in output


# (spec) Requested result
@pytest.mark.parametrize("fail_start", [False, True])
def test_ctrl_c_stops_a_requested_service_that_outlives_it(
    fail_start: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[RunningProcess] = []
    ready = threading.Event()
    finished = threading.Event()

    class Stubborn(Service):
        def build(self, run: Run) -> RunningProcess:
            if fail_start:
                raise RuntimeError("startup failed")
            port = available_port()
            server = self._start_cmd(
                sys.executable,
                "-c",
                (
                    "import socket, time; s = socket.socket(); "
                    f"s.bind(('127.0.0.1', {port})); s.listen(); time.sleep(60)"
                ),
                port=port,
                timeout=5,
            )
            wait = server.process.wait

            def wait_until_interrupted(timeout: float | None = None) -> int:
                ready.set()
                return wait(timeout=timeout)

            monkeypatch.setattr(server.process, "wait", wait_until_interrupted)
            started.append(server)
            return server

    def interrupt() -> None:
        if ready.wait(10) and not finished.is_set():
            signal.raise_signal(signal.SIGINT)

    watcher = threading.Thread(target=interrupt)
    watcher.start()
    begin = time.monotonic()
    try:
        if fail_start:
            with pytest.raises(StepFailed, match="startup failed"):
                execute([Stubborn()])
        else:
            execute([Stubborn()])
            assert started[0].process.poll() is not None
        assert time.monotonic() - begin < 10
    finally:
        finished.set()
        ready.set()
        watcher.join(timeout=5)
        assert not watcher.is_alive()
        for server in started:
            server.stop()


# (spec) Requested result
@posix_only
def test_sigterm_between_ready_announcement_and_wait_exits_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = FakeDeployment()

    def terminate_at_handoff(*_args: object) -> None:
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(Service, "_serve_loop", terminate_at_handoff)
    try:
        execute([fake_server(deployment)])
    except KeyboardInterrupt:
        pytest.fail("SIGTERM escaped the serving handoff")
    assert deployment.stopped


# (spec) Requested result
@posix_only
def test_sigterm_while_a_requested_service_is_up_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    started = threading.Event()
    released = threading.Event()

    class Sleeper:
        url = "http://127.0.0.1:9"
        process = None
        stopped = False

        def wait(self, timeout: float | None = None) -> int:
            started.set()
            if not released.wait(timeout):
                raise subprocess.TimeoutExpired("service", timeout)
            return 0

        def stop(self) -> None:
            self.stopped = True
            released.set()

    sleeper = Sleeper()
    sleeper.process = sleeper

    def poke() -> None:
        assert started.wait(2)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=poke).start()
    execute([fake_server(sleeper)])
    assert sleeper.stopped is True
    output = capsys.readouterr().out
    assert "server is up: http://127.0.0.1:9 (Ctrl-C to stop)" in output
    assert "server exited" not in output


# (spec) Requested result
@posix_only
def test_sigterm_during_a_print_stops_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    deployment = FakeDeployment(interrupt=True)
    written: list[bytes] = []

    class Output(io.RawIOBase):
        def writable(self) -> bool:
            return True

        def write(self, data: Any) -> int:
            first = not any(b"is up" in chunk for chunk in written)
            written.append(bytes(data))
            if first and b"is up" in written[-1]:
                signal.raise_signal(signal.SIGTERM)
            return len(data)

    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BufferedWriter(Output()), encoding="utf-8"))
    execute([fake_server(deployment)])
    assert deployment.stopped is True
    assert b"interrupted: stopping server" in b"".join(written)


# (spec) Requested result
@pytest.mark.parametrize("status", [0, 3])
def test_requested_service_exit_status(status: int, capsys: pytest.CaptureFixture[str]) -> None:
    deployment = FakeDeployment(status=status)
    if status == 0:
        execute([fake_server(deployment)])
        output = capsys.readouterr().out
        assert "server is up: http://127.0.0.1:9 (Ctrl-C to stop)" in output
        assert "server exited" in output
    else:
        with pytest.raises(StepFailed, match="server failed: exited with status 3"):
            execute([fake_server(deployment)])
    assert deployment.stopped is True


# (spec) Requested result
@pytest.mark.parametrize("status", [0, 3])
@pytest.mark.parametrize("jobs", [1, 2])
def test_requested_service_watches_its_dependency(
    status: int, jobs: int, capsys: pytest.CaptureFixture[str],
) -> None:
    dependency = FakeDeployment(status=status)
    foreground = FakeDeployment(status=0)
    sibling = FakeDeployment(status=0)
    api = fake_server(dependency)
    api.name = "api"
    other = fake_server(sibling)
    other.name = "other"

    @dataclass(eq=False)
    class Web(Service):
        api: Attribute[Service]
        other: Attribute[Service]

        def build(self, run: Run) -> RunningProcess:
            assert not dependency.waiting.is_set()
            return foreground

    web = Web(api, other)
    web.name = "web"
    if status == 0:
        execute([api, other, web], jobs=jobs)
        assert "api exited" in capsys.readouterr().out
    else:
        with pytest.raises(StepFailed, match="api failed: exited with status 3"):
            execute([api, other, web], jobs=jobs)
    assert all(value.stopped for value in (dependency, foreground, sibling))


# (spec) Requested result
def test_requested_deployment_without_a_process_is_not_watched() -> None:
    class DeploymentWithoutProcess:
        url = "http://127.0.0.1:9"
        stopped: bool = False

        def stop(self) -> None:
            self.stopped = True

    deployment = DeploymentWithoutProcess()
    execute([fake_server(deployment)])
    assert deployment.stopped


# (spec) Requested result
def test_cli_ctrl_c_on_a_requested_service_exits_0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_build(
        tmp_path,
        "class Up(Service):\n"
        "    def build(self, run):\n"
        "        class Proc:\n"
        "            url = 'http://127.0.0.1:9'\n"
        "            def wait(self):\n"
        "                raise KeyboardInterrupt\n"
        "            def stop(self):\n"
        "                pass\n"
        "        return Proc()\n"
        "dev = Up()\n",
    )
    cli.run(file=tmp_path)
    assert "dev is up: http://127.0.0.1:9 (Ctrl-C to stop)" in capsys.readouterr().out


# (spec) Step kinds
def test_http_service_waits_on_root_unless_it_sets_health_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    def start(
        _command: object,
        *,
        port: int,
        timeout: float = 120,
        health_path: str | None = None,
    ) -> RunningProcess:
        seen.append(health_path)
        raise RuntimeError("stopped")

    monkeypatch.setattr("roadie.engine.process.Command.start", start)

    class Plain(HttpService):
        def build(self, run: Run) -> RunningProcess:
            return self._start_cmd("serve", port=1)

    class Checked(HttpService):
        health_path = "/health"

        def build(self, run: Run) -> RunningProcess:
            return self._start_cmd("serve", port=1)

    with pytest.raises(RuntimeError, match="stopped"):
        Plain().build(Run())
    with pytest.raises(RuntimeError, match="stopped"):
        Checked().build(Run())
    assert seen == ["/", "/health"]


# (spec) Step helpers
@pytest.mark.parametrize("preferred_busy", [False, True, "closed"])
def test_start_on_preferred_port(
    preferred_busy: bool | str, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        preferred = listener.getsockname()[1]
        if preferred_busy is True:
            listener.listen()
        elif preferred_busy == "closed":
            listener.listen()
            listener.close()
        else:
            listener.close()
        server = fake_server(None)
        alternate = available_port()
        candidates = iter((preferred, alternate))
        monkeypatch.setattr(step, "available_port", lambda: next(candidates))
        ports: list[int] = []

        def command(port: int) -> tuple[tuple[str, ...], dict[str, str]]:
            ports.append(port)
            script = (
                "import os, socket, sys; s = socket.socket(); "
                "assert os.environ['PORT'] == sys.argv[1]; "
                "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen()\n"
                "while True: s.accept()[0].close()"
            )
            return (sys.executable, "-c", script, str(port)), {"PORT": str(port)}

        launched = server._start_on_port(command, preferred=preferred, attempts=1, timeout=5)
        try:
            expected = alternate if preferred_busy is True else preferred
            assert launched.url == f"http://127.0.0.1:{expected}"
            assert ports == [expected]
            assert ("is in use; trying" in capsys.readouterr().out) is (preferred_busy is True)
        finally:
            launched.stop()


# (spec) Step helpers
@pytest.mark.parametrize(
    ("busy_status", "statuses", "result"),
    [(9, [9, None], "success"), (None, [9, None], "success"),
     (9, [7], "exit"), (9, [9, 9, 9], "cap"), (None, [None], "timeout")],
)
def test_port_retries_only_startup_collisions(
    busy_status: int | None, statuses: list[int | None], result: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    class Api(HttpService):
        health_path = "/health"

        def build(self, run: Run) -> RunningProcess:
            return self._start_on_port(
                lambda port: (("serve", str(port)), {"PORT": str(port)}),
                busy_status=busy_status,
            )

    class Process:
        args = ("serve",)

    server = Api()
    server.name = "api"
    candidates = iter((101, 101, 102, 103))
    seen: list[int] = []
    monkeypatch.setattr(step, "available_port", lambda: next(candidates))
    monkeypatch.setattr(step, "port_is_busy", lambda port: port == 101)

    def start(
        command: step.Command, *, port: int, timeout: float, health_path: str | None,
    ) -> RunningProcess:
        assert command.environment == {"PORT": str(port)}
        assert command.args == ("serve", str(port))
        assert health_path == "/health"
        status = statuses[len(seen)]
        seen.append(port)
        if status is not None:
            raise ServerExitedBeforeReady(Process(), status)
        if result == "timeout":
            raise SystemExit("serve did not start")
        return RunningProcess(Process(), f"http://127.0.0.1:{port}")

    monkeypatch.setattr(step.Command, "start", start)
    if result == "success":
        assert server.build(Run()).url == "http://127.0.0.1:102"
    elif result == "cap":
        with pytest.raises(StepFailed, match="api failed: no free port in 3 attempts: serve exited"):
            server.build(Run())
    elif result == "exit":
        with pytest.raises(ServerExitedBeforeReady, match="exited with status 7"):
            server.build(Run())
    else:
        with pytest.raises(SystemExit, match="serve did not start"):
            server.build(Run())
    assert seen == list(range(101, 101 + len(statuses)))
    assert capsys.readouterr().out.count("is in use; trying") == len(statuses) - 1


# (spec) Step kinds
@pytest.mark.parametrize("occupied", [False, True])
def test_restart_uses_the_original_launch_settings(
    occupied: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass(frozen=True, kw_only=True)
    class Deployment(RunningProcess):
        storage: Path

    server = fake_server(None)
    script = tmp_path / "serve.py"
    script.write_text(
        "import os, socket, sys\n"
        "from http.server import BaseHTTPRequestHandler\n"
        "from http_service import HealthServer\n"
        "def reject_lookup(host):\n"
        "    raise AssertionError(f'loopback fixture tried to resolve {host}')\n"
        "socket.getfqdn = reject_lookup\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200 if self.path == '/health' else 404)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(' '.join((sys.argv[2], os.environ['ORIGINAL'])).encode())\n"
        "HealthServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()\n"
    )
    port = available_port()
    monkeypatch.setenv("ORIGINAL", "before")
    launched = server._start_cmd(
        sys.executable, str(script), str(port), "argument",
        port=port, environment={"PYTHONPATH": str(FIXTURES)}, health_path="/health", timeout=5,
    )
    deployment = launched.extend(Deployment, storage=tmp_path / "storage")
    assert deployment.process is launched.process
    assert deployment.url == launched.url
    assert deployment.readers == launched.readers
    deployment.stop_process()
    monkeypatch.setenv("ORIGINAL", "after")
    if occupied:
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen()
            with pytest.raises(StepFailed, match=f"port {port} is in use"):
                server.restart(Run(), deployment)
        return
    restarted = server.restart(Run(), deployment)
    try:
        assert isinstance(restarted, Deployment)
        assert restarted.storage == deployment.storage
        assert restarted.process.pid != deployment.process.pid
        assert restarted.url == deployment.url
        with urllib.request.urlopen(f"{restarted.url}/health", timeout=2) as response:
            assert response.read() == b"argument before"
    finally:
        restarted.stop()
