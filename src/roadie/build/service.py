import subprocess
from collections.abc import Mapping
from typing import TYPE_CHECKING, ClassVar, Protocol

from roadie.engine.errors import StepFailed
from roadie.engine.process import (
    RunningProcess,
    interrupt_requested,
    note_interrupt,
)
from roadie.engine.step import Step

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
    A service may be requested only once per run. A service that is
    not a requested result starts with standard input from the null device.
    """

    reusable: ClassVar[bool] = False
    deferred: ClassVar[bool] = True
    once_per_run: ClassVar[bool] = True
    serves: ClassVar[bool] = True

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
        print(f"{name} is up: {getattr(value, 'url', '')} (Ctrl-C to stop)", flush=True)
        try:
            watching = [
                (step._label(), process)
                for step in run._service_steps or (self,)
                if (process := getattr(value if step is self else run[step], "process", None))
                is not None
            ]
            while watching and not interrupt_requested():
                for service, process in watching:
                    try:
                        status = process.wait(timeout=0.1 / len(watching))
                    except subprocess.TimeoutExpired:
                        continue
                    if interrupt_requested():
                        note_interrupt()
                    elif status == 0:
                        print(f"{service} exited", flush=True)
                    else:
                        raise StepFailed(service, f"exited with status {status}")
                    return
        except KeyboardInterrupt:
            note_interrupt()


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
