import subprocess
import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from roadie.engine.errors import StepFailed
from roadie.engine.process import (
    RunningProcess,
    interrupt_requested,
    note_interrupt,
)
from roadie.engine.step import Step
from roadie.system.terminal import TerminalInput

if TYPE_CHECKING:
    from roadie.engine.run import Run


class Deployment(Protocol):
    @property
    def process(self) -> subprocess.Popen[bytes]: ...

    @property
    def url(self) -> str: ...

    def stop(self) -> None: ...


# (spec) Step kinds
class Service(Step[Deployment]):
    """A step that starts a process; its value is a `Deployment`.

    Tearing the step down calls `stop()`. A service is never reused and is
    deferred; its output fingerprint is its own fingerprint, so its consumers
    can be reused without it running.

    As the requested result, a service prints `<name> is up: <url> (Ctrl-C to
    stop)` and watches each live service. Ctrl-C and SIGTERM end the wait. A
    process that exits with status 0 prints `<name> exited`; any other status
    fails the step with `exited with status <n>`. The run then tears down the
    other services. A deployment without a `process` is not watched.
    A service may be requested only once per run. Services read standard
    input from the null device unless requested with `keeps_stdin = True`.
    """

    reusable: ClassVar[bool] = False
    deferred: ClassVar[bool] = True
    once_per_run: ClassVar[bool] = True
    serves: ClassVar[bool] = True
    keeps_stdin: ClassVar[bool] = False

    def teardown(self, value: Deployment) -> None:
        value.stop()

    def restart(self, run: "Run", value: Deployment) -> Deployment:
        """Start a stopped deployment again without calling `build`."""
        if not isinstance(value, RunningProcess):
            raise StepFailed(self._label(), "no saved command to restart")
        return value.restart(self._label())

    def output_fingerprint(self, fingerprint: str, value: Deployment) -> str:
        return fingerprint

    def serve(self, run: "Run", value: Deployment) -> None:
        name = self._label()
        terminal = None if self.keeps_stdin else TerminalInput.open(sys.stdin)
        hint = "h for help, Ctrl-C to stop" if terminal is not None else "Ctrl-C to stop"
        print(f"{name} is up: {getattr(value, 'url', '')} ({hint})", flush=True)
        services = run._service_steps or (self,)
        watching = [
            (step._label(), process)
            for step in services
            if (process := getattr(value if step is self else run[step], "process", None)) is not None
        ]
        try:
            while watching and not interrupt_requested():
                if self._service_exited(watching):
                    return
                if terminal is not None:
                    try:
                        line = terminal.poll()
                    except OSError as error:
                        print(f"cannot read terminal commands: {error}", file=sys.stderr, flush=True)
                        terminal = None
                        continue
                    if line is not None and self._terminal_command(line, services, run, value):
                        note_interrupt()
                        return
        except KeyboardInterrupt:
            note_interrupt()

    @staticmethod
    def _service_exited(watching: list[tuple[str, subprocess.Popen[bytes]]]) -> bool:
        for name, process in watching:
            try:
                status = process.wait(timeout=0.1 / len(watching))
            except subprocess.TimeoutExpired:
                continue
            if interrupt_requested():
                note_interrupt()
            elif status == 0:
                print(f"{name} exited", flush=True)
            else:
                raise StepFailed(name, f"exited with status {status}")
            return True
        return False

    def _terminal_command(
        self, line: str, services: tuple[Step[Any], ...], run: "Run", value: Deployment,
    ) -> bool:
        command = line.strip()
        if command == "q":
            return True
        if command == "h":
            print("s  show service status\nq  stop the run\nh  show help", flush=True)
        elif command == "s":
            for step in services:
                deployment = value if step is self else run[step]
                process = getattr(deployment, "process", None)
                state = "up" if process is None or process.poll() is None else "down"
                print(f"{step._label()} {state}: {getattr(deployment, 'url', '')}", flush=True)
        else:
            print(f"unknown command: {line} (h for help)", flush=True)
        return False


# (spec) Step kinds
class HttpService(Service):
    """A service whose `_start_cmd` waits for `health_path` (default `/`) to
    answer 200, unless the call names another path."""

    health_path: ClassVar[str] = "/"

    def _start_cmd(
        self,
        *args: str,
        port: int,
        environment: Mapping[str, str] | None = None,
        timeout: float = 120,
        health_path: str | None = None,
    ) -> RunningProcess:
        return super()._start_cmd(
            *args,
            port=port,
            environment=environment,
            timeout=timeout,
            health_path=self.health_path if health_path is None else health_path,
        )
