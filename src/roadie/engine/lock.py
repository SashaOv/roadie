"""One run at a time for a project root."""

import json
import os
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, ValidationError

from roadie.engine.errors import RoadieError
from roadie.system import lock as lock_file
from roadie.system import unlock as unlock_file

RUN_PID_VARIABLE = "ROADIE_RUN_PID"
SERVING_DIRECTORY = "serving"


class _LockFile(BaseModel):
    pid: int
    started: str


class HeldLock:
    def __init__(self, path: Path, file: BinaryIO) -> None:
        self.path = path
        self._file = file
        self._held = True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        unlock_file(self._file)
        self._file.close()


def lock_path(root: Path) -> Path:
    return root / "target" / "roadie" / "run.lock"


# (spec) Command line
def clean_project(root: Path) -> None:
    """See docs/spec.md, "One run at a time"."""
    held = acquire_run_lock(root)
    try:
        state = root / "target" / "roadie"
        for child in list(state.iterdir()):
            if child.name in {"run.lock", SERVING_DIRECTORY}:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    finally:
        held.release()


# (spec) One run at a time
def acquire_run_lock(
    root: Path, *, wait_for_interrupt: Callable[[float], bool] | None = None,
) -> HeldLock:
    """Lock `run.lock`, waiting when another run holds it.

    The operating system releases the lock when the holder exits. The file
    stays, so the next run locks the same file.
    """
    path = lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    file = path.open("a+b")
    try:
        if not lock_file(file, blocking=False):
            _refuse_parent(path)
            _announce(path)
            if wait_for_interrupt is None:
                lock_file(file, blocking=True)
            else:
                while not lock_file(file, blocking=False):
                    if wait_for_interrupt(0.1):
                        raise KeyboardInterrupt
        _write_token(file)
    except BaseException:
        file.close()
        raise
    return HeldLock(path, file)


def _refuse_parent(path: Path) -> None:
    holder = _read(path)
    parent = parent_run_pid()
    if holder is None or parent is None or holder.pid != parent:
        return
    raise RoadieError(
        f"{path} is held by the roadie run that started this one (pid {holder.pid})"
    )


def parent_run_pid() -> int | None:
    raw = os.environ.get(RUN_PID_VARIABLE)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _announce(path: Path) -> None:
    holder = _read(path)
    if holder is None:
        print(f"waiting for another roadie run: {path}", flush=True)
        return
    print(
        f"waiting for another roadie run: {path} (pid {holder.pid}, started {holder.started})",
        flush=True,
    )


def _write_token(file: BinaryIO) -> None:
    started = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {"pid": os.getpid(), "started": started}
    file.seek(0)
    file.truncate()
    file.write(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    file.flush()


def _read(path: Path) -> _LockFile | None:
    try:
        return _LockFile.model_validate(json.loads(path.read_text()))
    except (OSError, UnicodeError, json.JSONDecodeError, ValidationError):
        return None
