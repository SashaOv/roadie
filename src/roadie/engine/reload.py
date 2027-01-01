"""Prepare a replacement with fresh Python code, then swap the serving run."""

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from roadie.engine.errors import RoadieError
from roadie.engine.process import (
    interrupt_on_terminate,
    track_process,
    untrack_process,
    wait_for_interrupt,
    wait_interruptibly,
)
from roadie.engine.watch import WATCH_INTERVAL, FileWatcher
from roadie.system import process_group_session, spawn_in_own_group, stop_process_tree
from roadie.system.terminal import TerminalInput

PREPARE_OPTION = "--_roadie-prepare"
REPLACEMENT_VARIABLE = "_ROADIE_STACK_REPLACEMENT"


@dataclass
class StackReload:
    argv: tuple[str, ...]
    first_option: int
    cwd: Path
    environment: dict[str, str]
    replacing: bool = False
    ready: bool = False
    started: bool = False
    retry_files: tuple[Path, ...] = ()
    retry_watch: FileWatcher | None = None

    @classmethod
    def capture(cls, *, replacement: str | None = None) -> "StackReload":
        argv = (sys.executable, *sys.orig_argv[1:])
        invocation = cls(
            argv, len(argv) - len(sys.argv) + 1, Path.cwd(), dict(os.environ),
            replacing=replacement is not None,
        )
        if replacement not in (None, "1"):
            assert replacement is not None
            with os.fdopen(int(replacement), encoding="utf-8") as state:
                invocation.retry_files = tuple(Path(path) for path in json.load(state))
            invocation.retry_watch = FileWatcher((), invocation.retry_files)
        return invocation

    def prepare(self) -> None:
        arguments = (*self.argv[:self.first_option], PREPARE_OPTION, *self.argv[self.first_option:])
        try:
            child = spawn_in_own_group(
                arguments, cwd=self.cwd, environment=self.environment, stdin=subprocess.DEVNULL,
            )
        except OSError as error:
            raise RoadieError(f"cannot prepare the stack: {error.strerror or error}") from error
        track_process(child, session=process_group_session())
        try:
            status = wait_interruptibly(child)
        except BaseException:
            try:
                stop_process_tree(child)
            except OSError as error:
                print(f"cannot stop stack preparation: {error}", file=sys.stderr, flush=True)
            raise
        finally:
            untrack_process(child)
        if status:
            raise RoadieError(f"stack preparation exited with status {status}")

    def replace(self) -> None:
        try:
            with _replacement_marker(self.retry_files) as marker:
                os.environ[REPLACEMENT_VARIABLE] = marker
                os.chdir(self.cwd)
                os.execv(self.argv[0], self.argv)
        except OSError as error:
            raise RoadieError(f"cannot start a fresh Roadie process: {error.strerror or error}") from error
        finally:
            os.environ.pop(REPLACEMENT_VARIABLE, None)

    def wait_for_retry(self) -> None:
        terminal = TerminalInput.open(sys.stdin)
        watcher = self.retry_watch
        if terminal is None and watcher is None:
            raise SystemExit(1)
        try:
            with interrupt_on_terminate():
                print("stack is down (r to try again, q to stop)", flush=True)
                file_check = time.monotonic() + WATCH_INTERVAL
                while True:
                    line = terminal.poll() if terminal is not None else None
                    command = line.strip() if line is not None else ""
                    if command == "q":
                        return
                    try:
                        if command == "r":
                            if watcher is not None:
                                self.retry_files = watcher.files()
                            self.replace()
                        if watcher is not None and time.monotonic() >= file_check:
                            file_check = time.monotonic() + WATCH_INTERVAL
                            change = watcher.poll()
                            if change is not None:
                                print(change.describe(self.cwd), flush=True)
                                self.retry_files = watcher.files()
                                self.replace()
                    except RoadieError as error:
                        print(error, file=sys.stderr, flush=True)
                    wait_for_interrupt(0.1)
        except KeyboardInterrupt:
            return
        except OSError as error:
            raise SystemExit(str(error)) from error


@contextmanager
def _replacement_marker(files: tuple[Path, ...]) -> Iterator[str]:
    if not files:
        yield "1"
        return
    # An unlinked file survives exec through its descriptor and is reclaimed on exit.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as state:
        json.dump([os.fspath(path) for path in files], state)
        state.seek(0)
        os.set_inheritable(state.fileno(), True)
        yield str(state.fileno())


@contextmanager
def fresh_imports() -> Iterator[None]:
    """Load edited modules even when a save kept their bytecode timestamp and size."""
    previous_prefix, previous_write = sys.pycache_prefix, sys.dont_write_bytecode
    sys.pycache_prefix = str(Path(tempfile.gettempdir()) / f"roadie-pycache-{uuid4().hex}")
    sys.dont_write_bytecode = True
    try:
        yield
    finally:
        sys.pycache_prefix, sys.dont_write_bytecode = previous_prefix, previous_write
