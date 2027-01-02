import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar, Protocol

from roadie.engine.errors import RoadieError, StepFailed
from roadie.engine.parameters import current_step
from roadie.engine.prefix import parallel_output, reset_prefix, set_prefix
from roadie.engine.process import (
    OUTPUT_LINE_LIMIT,
    RunningProcess,
    command_context,
    hold_interrupt,
    interrupt_requested,
    note_interrupt,
    request_stop,
    reset_interrupt,
    wait_for_interrupt,
)
from roadie.engine.root import project_root
from roadie.engine.serving import RestartRequests, serving_requests
from roadie.engine.sources import SourcesChanged
from roadie.engine.step import Step
from roadie.engine.watch import WATCH_INTERVAL, FileWatcher
from roadie.system.terminal import TerminalInput

if TYPE_CHECKING:
    from roadie.engine.run import Run


class Deployment(Protocol):
    @property
    def process(self) -> subprocess.Popen[bytes]: ...

    @property
    def url(self) -> str: ...

    def stop(self) -> None: ...


@dataclass
class _RestartMonitor:
    processes: dict[int, tuple["Service", subprocess.Popen[bytes]]]
    requested: "Service"
    down: set[int]
    exited: tuple[str, int] | None = None
    _done: threading.Event = field(default_factory=threading.Event)
    _guard: threading.Lock = field(default_factory=threading.Lock)

    def _poll(self) -> None:
        while not self._done.wait(0.1):
            if interrupt_requested():
                return
            with self._guard:
                for key, (step, process) in tuple(self.processes.items()):
                    status = process.poll()
                    if status is not None:
                        if interrupt_requested():
                            return
                        self.processes.pop(key)
                        if not _wait_on_exit(step, self.requested, status, self.down):
                            self.exited = (step._label(), status)
                            break
            if self.exited is not None:
                request_stop()
                return

    @contextmanager
    def watch(self) -> Iterator[None]:
        monitor = threading.Thread(target=self._poll)
        try:
            monitor.start()
            yield
        finally:
            self._done.set()
            if monitor.ident is not None:
                monitor.join()

    def remove(self, step: "Service") -> None:
        with self._guard:
            watched = self.processes.pop(id(step), None)
            if watched is not None:
                _, process = watched
                status = process.poll()
                if status is not None and not _wait_on_exit(step, self.requested, status, self.down):
                    self.exited = (step._label(), status)
                    raise KeyboardInterrupt

    def add(self, step: "Service", deployment: Deployment) -> None:
        process = getattr(deployment, "process", None)
        if process is not None:
            with self._guard:
                self.processes[id(step)] = (step, process)


# (spec) Step kinds
class Service(Step[Deployment]):
    """A step that starts a process; its value is a `Deployment`.

    Tearing the step down calls `stop()`. A service is never reused and is
    deferred; its output fingerprint is its own fingerprint, so its consumers
    can be reused without it running.

    As the requested result, a service prints `<name> is up: <url> (Ctrl-C to
    stop)` and watches each live service. Ctrl-C and SIGTERM end the wait. A
    service with `restart_on_save` can stay down and wait for another change
    or restart command. See docs/spec.md, "Requested result". A deployment
    without a `process` is not watched.
    A service may be requested only once per run. Services read standard
    input from the null device unless requested with `keeps_stdin = True`.
    """

    reusable: ClassVar[bool] = False
    deferred: ClassVar[bool] = True
    once_per_run: ClassVar[bool] = True
    serves: ClassVar[bool] = True
    keeps_stdin: ClassVar[bool] = False
    restart_on_save: ClassVar[bool] = False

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
        try:
            name = self._label()
            terminal = None if self.keeps_stdin else TerminalInput.open(sys.stdin)
            hint = "h for help, Ctrl-C to stop" if terminal is not None else "Ctrl-C to stop"
            services = tuple(step for step in run._service_steps if isinstance(step, Service)) or (self,)
            watched = tuple(step for step in services if step.restart_on_save)
            python_files = tuple(run._sources.digests) if run._sources is not None else ()
            watcher = (
                FileWatcher(watched, python_files, since_ns=run._started_ns) if watched else None
            )
            if watcher is not None:
                hint = "watching for changes, h for help, Ctrl-C to stop"
            down: set[int] = set()
            registration = (
                serving_requests(project_root(), [step._label() for step in services])
                if _watched(run, services, down, value) else nullcontext()
            )
            with registration as requests:
                print(f"{name} is up: {getattr(value, 'url', '')} ({hint})", flush=True)
                if run._stack_reload is not None:
                    run._stack_reload.started = True
                if requests is not None:
                    self._serve_loop(run, services, down, value, terminal, requests, watcher)
                if run._stack_reload is not None and run._stack_reload.ready:
                    run._stack_reload.retry_files = watcher.files() if watcher is not None else ()
        except KeyboardInterrupt:
            if run._stack_reload is not None:
                run._stack_reload.ready = False
            request_stop()

    def _serve_loop(
        self, run: "Run", services: tuple["Service", ...], down: set[int], value: Deployment,
        terminal: TerminalInput | None, requests: RestartRequests, watcher: FileWatcher | None,
    ) -> None:
        request_check = time.monotonic()
        file_check = request_check + WATCH_INTERVAL
        watch_error: str | None = None
        while not interrupt_requested():
            watching = _watched(run, services, down, value)
            if watching and _service_exited(list(watching.values()), self, down):
                return
            if not watching:
                wait_for_interrupt(0.1)
            if time.monotonic() >= request_check:
                request_check = time.monotonic() + 1
                if self._remote_commands(run, services, down, requests):
                    return
            if watcher is not None and time.monotonic() >= file_check:
                file_check = time.monotonic() + WATCH_INTERVAL
                try:
                    change = watcher.poll()
                except RoadieError as error:
                    if str(error) != watch_error:
                        watch_error = str(error)
                        print(error, file=sys.stderr, flush=True)
                        print("waiting for changes", flush=True)
                else:
                    watch_error = None
                    if change is not None:
                        print(change.describe(project_root()), flush=True)
                        selected = tuple(step for step in services if id(step) in change.services)
                        if self._restart_services(run, services, selected, down, on_save=True):
                            return
            if terminal is not None:
                try:
                    line = terminal.poll()
                except OSError as error:
                    print(f"cannot read terminal commands: {error}", file=sys.stderr, flush=True)
                    terminal = None
                    continue
                if line is not None:
                    command = line.strip()
                    if command == "q":
                        request_stop()
                        return
                    if self._terminal_command(line, services, run, down):
                        return

    def _remote_commands(
        self, run: "Run", services: tuple["Service", ...], down: set[int], requests: RestartRequests,
    ) -> bool:
        try:
            names = requests.take()
        except (OSError, UnicodeError) as error:
            raise StepFailed(self._label(), f"cannot read restart requests: {error}") from error
        for name in names:
            selected = self._find_service(services, name)
            if selected and self._restart_services(run, services, selected, down):
                return True
        return False

    @staticmethod
    def _find_service(services: tuple["Service", ...], name: str) -> tuple["Service", ...]:
        selected = tuple(step for step in services if step._label() == name)
        if not selected:
            names = ", ".join(step._label() for step in services)
            print(f"unknown service: {name} (available: {names})", flush=True)
        return selected

    def _terminal_command(
        self, line: str, services: tuple["Service", ...], run: "Run", down: set[int],
    ) -> bool:
        command = line.strip().split(maxsplit=1)
        if command == ["h"]:
            print(
                "r  restart services\nr <name>  restart one service\n"
                "s  show service status\nq  stop the run\nh  show help", flush=True,
            )
        elif command == ["s"]:
            for step in services:
                deployment = run[step]
                process = getattr(deployment, "process", None)
                state = "down" if id(step) in down or (
                    process is not None and process.poll() is not None
                ) else "up"
                print(f"{step._label()} {state}: {getattr(deployment, 'url', '')}", flush=True)
        elif command and command[0] == "r":
            selected = (
                self._find_service(services, command[1])
                if len(command) == 2 else
                tuple(step for step in services if step is not self or id(step) in down) or (self,)
            )
            if selected:
                return self._restart_services(run, services, selected, down)
        else:
            print(f"unknown command: {line} (h for help)", flush=True)
        return False

    def _restart_services(
        self, run: "Run", services: tuple["Service", ...], selected: tuple["Service", ...],
        down: set[int], *, on_save: bool = False,
    ) -> bool:
        monitor = _RestartMonitor(_watched(run, services, down, run[self]), self, down)
        swap = False
        try:
            with monitor.watch():
                try:
                    if run._sources is not None:
                        run._sources.check(project_root())
                    self._restart_selected(run, selected, down, monitor, on_save=on_save)
                except SourcesChanged as changed:
                    swap = self._prepare_replacement(run, changed)
        except KeyboardInterrupt:
            if monitor.exited is None:
                raise
        if monitor.exited is not None:
            reset_interrupt()
            _finish_service_exit(*monitor.exited)
            return True
        if swap:
            assert run._stack_reload is not None
            run._stack_reload.ready = True
        return swap

    @staticmethod
    def _prepare_replacement(run: "Run", changed: SourcesChanged) -> bool:
        reload = run._stack_reload
        if reload is None:
            print(f"{changed} changed; stop and start Roadie to load the change", flush=True)
            return False
        print(f"{changed} changed; restarting the stack", flush=True)
        try:
            reload.prepare()
        except Exception as error:
            if interrupt_requested():
                raise KeyboardInterrupt from error
            print(error, file=sys.stderr, flush=True)
            print("stack not restarted", flush=True)
            return False
        return True

    def _restart_selected(
        self, run: "Run", selected: tuple["Service", ...], down: set[int], monitor: _RestartMonitor,
        *, on_save: bool,
    ) -> None:
        selected = tuple(step for step in selected if _can_restart(step, run[step]))
        if not selected:
            return
        names = ", ".join(step._label() for step in selected)
        if not on_save:
            print(f"restarting {names}", flush=True)
        rebuild = run._rebuild
        assert rebuild is not None
        try:
            fingerprints = rebuild(selected)
        except SourcesChanged:
            raise
        except (Exception, SystemExit) as error:
            if interrupt_requested():
                raise KeyboardInterrupt from error
            print(error, file=sys.stderr, flush=True)
            print("waiting for changes" if on_save else f"{names} not restarted", flush=True)
        else:
            if on_save:
                selected = tuple(
                    step for step in selected
                    if id(step) in down
                    or run._service_fingerprints.get(id(step)) != fingerprints[id(step)]
                )
                if selected:
                    print(f"restarting {', '.join(step._label() for step in selected)}", flush=True)
            for step in selected:
                if interrupt_requested():
                    raise KeyboardInterrupt
                self._restart_one(step, run, down, monitor, fingerprints[id(step)])

    def _restart_one(
        self, step: "Service", run: "Run", down: set[int], monitor: _RestartMonitor,
        fingerprint: str,
    ) -> None:
        name = step._label()
        value = run[step]
        monitor.remove(step)
        try:
            if isinstance(value, RunningProcess):
                value.stop_process()
            elif id(step) not in down:
                value.stop()
            down.add(id(step))
            with (
                parallel_output(OUTPUT_LINE_LIMIT) if run._jobs > 1 else nullcontext(),
                current_step(step),
                command_context(inherit=step is self and step.keeps_stdin),
            ):
                token = set_prefix(name) if run._jobs > 1 else None
                try:
                    started = step.restart(run, value)
                finally:
                    if token is not None:
                        sys.stdout.flush()
                        reset_prefix(token)
        except (Exception, SystemExit) as error:
            if interrupt_requested():
                raise KeyboardInterrupt from error
            failure = str(error) if isinstance(error, StepFailed) else f"{name} failed: {error}"
            print(failure, file=sys.stderr, flush=True)
            process = getattr(value, "process", None)
            if process is not None and process.poll() is not None:
                down.add(id(step))
            if id(step) in down:
                print(f"{name} is down", flush=True)
            else:
                monitor.add(step, value)
            return
        run._values[id(step)] = started
        run._service_fingerprints[id(step)] = fingerprint
        down.remove(id(step))
        monitor.add(step, started)
        print(f"{name} is up: {started.url}", flush=True)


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


def _can_restart(step: Service, value: Deployment) -> bool:
    """Say so and return False, before anything stops, when `value` cannot start again."""
    if type(step).restart is not Service.restart or (
        isinstance(value, RunningProcess) and value.restartable
    ):
        return True
    print(f"{step._label()} not restarted: its deployment has no saved command", flush=True)
    return False


def _watched(
    run: "Run", services: tuple[Service, ...], down: set[int], value: Deployment,
) -> dict[int, tuple[Service, subprocess.Popen[bytes]]]:
    watching: dict[int, tuple[Service, subprocess.Popen[bytes]]] = {}
    for step in services:
        if id(step) in down:
            continue
        deployment = run[step] if run._service_steps else value
        process = getattr(deployment, "process", None)
        if process is not None:
            watching[id(step)] = (step, process)
    return watching


def _service_exited(
    watching: list[tuple[Service, subprocess.Popen[bytes]]], requested: Service, down: set[int],
) -> bool:
    for step, process in watching:
        try:
            with hold_interrupt():
                status = process.wait(timeout=0.1 / len(watching))
        except subprocess.TimeoutExpired:
            continue
        if interrupt_requested():
            note_interrupt()
        elif _wait_on_exit(step, requested, status, down):
            continue
        else:
            _finish_service_exit(step._label(), status)
        return True
    return False


def _wait_on_exit(step: Service, requested: Service, status: int, down: set[int]) -> bool:
    if not step.restart_on_save or (step is requested and status == 0):
        return False
    down.add(id(step))
    print(f"{step._label()} is down: exited with status {status}; waiting for changes", flush=True)
    return True


def _finish_service_exit(name: str, status: int) -> None:
    if status != 0:
        raise StepFailed(name, f"exited with status {status}")
    print(f"{name} exited", flush=True)
