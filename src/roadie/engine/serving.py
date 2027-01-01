"""Register live runs and pass restart requests within a project."""

import os
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from roadie.engine.errors import RoadieError
from roadie.engine.lock import SERVING_DIRECTORY, lock_path, parent_run_pid
from roadie.system import lock as lock_file

_REQUEST_LIMIT = 128


class _Registration(BaseModel):
    services: tuple[str, ...]


@dataclass(frozen=True)
class RestartRequests:
    directory: Path
    pid: int

    def take(self) -> list[str]:
        """Read and remove the requests queued for this run."""
        names: list[str] = []
        with _registry_lock(self.directory):
            for path in sorted(_request_paths(self.directory, self.pid)):
                names.append(path.read_text(encoding="utf-8"))
                path.unlink()
        return names


@contextmanager
def serving_requests(root: Path, services: Sequence[str]) -> Iterator[RestartRequests]:
    """Hold the PID file's lock for as long as the run is serving."""
    directory = lock_path(root).parent / SERVING_DIRECTORY
    pid = os.getpid()
    path = directory / f"{pid}.json"
    with ExitStack() as lifetime:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with _registry_lock(directory):
                _remove_run(directory, pid)
                handle = lifetime.enter_context(path.open("x+b"))
                lock_file(handle, blocking=True)
                handle.seek(0)
                handle.write(_Registration(services=tuple(services)).model_dump_json().encode())
                handle.flush()
        except OSError as error:
            raise RoadieError(f"cannot register serving run {pid}: {error}") from error
        try:
            yield RestartRequests(directory, pid)
        finally:
            failed = sys.exc_info()[0] is not None
            try:
                with _registry_lock(directory):
                    _remove_run(directory, pid)
            except OSError as error:
                message = f"cannot remove serving run {pid}: {error}"
                if not failed:
                    raise RoadieError(message) from error
                print(message, file=sys.stderr, flush=True)


def request_restart(root: Path, name: str, pid: int | None) -> int:
    """Queue one restart and return the selected serving run's PID."""
    directory = lock_path(root).parent / SERVING_DIRECTORY
    if not directory.exists():
        raise _no_serving_run(pid)
    try:
        with _registry_lock(directory):
            active = _active_runs(directory)
            selected = _select_run(active, pid)
            services = active[selected].services
            if name not in services:
                raise RoadieError(
                    f"run {selected} has no service {name!r}; available: {', '.join(services)}"
                )
            if sum(1 for _ in _request_paths(directory, selected)) >= _REQUEST_LIMIT:
                raise RoadieError(f"too many restart requests are waiting for run {selected}")
            _queue_request(directory, selected, name)
            return selected
    except OSError as error:
        raise RoadieError(f"cannot request a restart of {name}: {error}") from error


@contextmanager
def _registry_lock(directory: Path) -> Iterator[None]:
    # Make registration, stale removal and request publication indivisible.
    with (directory / ".registry.lock").open("a+b") as guard:
        lock_file(guard, blocking=True)
        yield


def _active_runs(directory: Path) -> dict[int, _Registration]:
    active: dict[int, _Registration] = {}
    for path in directory.iterdir():
        if path.suffix != ".json" or not path.stem.isdecimal():
            continue
        pid = int(path.stem)
        with path.open("r+b") as handle:
            if lock_file(handle, blocking=False):
                stale = True
            else:
                stale = False
                handle.seek(0)
                try:
                    active[pid] = _Registration.model_validate_json(handle.read())
                except ValidationError as error:
                    raise RoadieError(f"cannot read services for run {pid}: invalid {path}") from error
        if stale:
            _remove_run(directory, pid)
    return active


def _select_run(active: dict[int, _Registration], pid: int | None) -> int:
    if pid is not None:
        if pid not in active:
            raise _no_serving_run(pid)
        return pid
    parent = parent_run_pid()
    if parent is not None and parent in active:
        return parent
    if not active:
        raise _no_serving_run(None)
    if len(active) == 1:
        return next(iter(active))
    pids = ", ".join(str(pid) for pid in sorted(active))
    raise RoadieError(f"several Roadie runs are serving; choose --pid from {pids}")


def _no_serving_run(pid: int | None) -> RoadieError:
    return RoadieError(
        "no Roadie run is serving in this project" if pid is None else f"run {pid} is not serving"
    )


def _request_paths(directory: Path, pid: int) -> Iterator[Path]:
    for path in directory.iterdir():
        if path.name.startswith(f"{pid}.") and path.suffix == ".request":
            yield path


def _queue_request(directory: Path, pid: int, name: str) -> None:
    stamp = time.monotonic_ns()
    path = directory / f"{pid}.{stamp:020d}.{os.getpid()}.request"
    pending = directory / f".{path.name}.tmp"
    try:
        pending.write_text(name, encoding="utf-8")
        pending.replace(path)
    except OSError:
        try:
            pending.unlink(missing_ok=True)
        except OSError as cleanup:
            print(f"cannot remove {pending}: {cleanup}", file=sys.stderr, flush=True)
        raise


def _remove_run(directory: Path, pid: int) -> None:
    for path in _request_paths(directory, pid):
        path.unlink()
    for path in directory.iterdir():
        if path.name.startswith(f".{pid}.") and path.name.endswith(".request.tmp"):
            path.unlink()
    (directory / f"{pid}.json").unlink(missing_ok=True)
