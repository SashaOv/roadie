"""Helpers shared by Roadie's tests."""

import os
import signal
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from roadie import cli
from roadie.build import Attribute, File, Service, Step, available_port
from roadie.engine.graph import load
from roadie.engine.run import Run
from roadie.engine.run import execute as _execute

FIXTURES = Path(__file__).parent / "fixtures"
_forced_root: Path | None = None
_sandbox_root: Path | None = None

is_posix = os.name == "posix"
posix_only = pytest.mark.skipif(not is_posix, reason="POSIX-only")
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows-only")
needs_pty = pytest.mark.skipif(
    sys.platform == "win32", reason="pseudo-terminals are unavailable on Windows"
)


def _can_symlink() -> bool:
    """Windows creates symlinks only in Developer Mode or with admin rights."""
    with tempfile.TemporaryDirectory() as scratch:
        try:
            (Path(scratch) / "link").symlink_to(Path(scratch) / "target")
        except OSError:
            return False
    return True


needs_symlinks = pytest.mark.skipif(
    not _can_symlink(), reason="symlinks need Windows Developer Mode or admin rights"
)

tracing_only = pytest.mark.tracing_only


def open_pty() -> tuple[int, int]:
    import pty

    return pty.openpty()


def fork_pty() -> tuple[int, int]:
    import pty

    return pty.fork()


def force_kill_pid(pid: int) -> None:
    os.kill(pid, signal.SIGKILL)



def execute(steps, **kwargs):
    """Run `steps`.

    Without `root`, records go to a sandbox outside this checkout. The suite
    runs under `roadie`, which already holds the checkout's lock.
    """
    root = kwargs.pop("root", None)
    if root is None:
        root = _forced_root if _forced_root is not None else _sandbox()
    return _execute(steps, root=root, **kwargs)


def _sandbox() -> Path:
    global _sandbox_root
    if _sandbox_root is None:
        _sandbox_root = Path(tempfile.mkdtemp(prefix="roadie-test-root-"))
    return _sandbox_root


def isolate_repo(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Run `execute` with `root` as the project root."""
    monkeypatch.setattr(f"{__name__}._forced_root", root)


def roadie_executable() -> Path:
    """The `roadie` command installed beside the interpreter running the tests."""
    parent = Path(sys.executable).parent
    for name in ("roadie", "roadie.exe"):
        candidate = parent / name
        if candidate.is_file():
            return candidate
    raise AssertionError(f"roadie is not installed next to {sys.executable}")


def run_roadie(
    root: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run `roadie -f <root> <args>` in `root`, capturing its output."""
    return subprocess.run(
        [str(roadie_executable()), "-f", str(root), *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def start_one_server(root: Path) -> None:
    """Load what Python imports for the first server, so a probe does not count it."""

    class Warm(Step[None]):
        def build(self, run: Run) -> None:
            port = available_port()
            self._start_cmd(
                sys.executable, "-c",
                f"import socket; s = socket.create_server(('127.0.0.1', {port})); s.accept()",
                port=port,
            ).stop()

    step = Warm()
    step.name = "warm"
    execute([step], root=root, jobs=2)


def run_output_memory_probe(source: Path, probe: str, root: Path, *numbers: int) -> None:
    # tracemalloc includes interpreter-wide allocations. Earlier tests can fill
    # CPython's intern table until a path lookup resizes it during the probe.
    script = (
        "import runpy, sys\n"
        "from pathlib import Path\n"
        "import support\n"
        "source, probe, root, *numbers = sys.argv[1:]\n"
        "support.start_one_server(Path(root))\n"
        "runpy.run_path(source)[probe](Path(root), *map(int, numbers))\n"
    )
    with tempfile.TemporaryFile() as errors:
        result = subprocess.run(
            [sys.executable, "-c", script, str(source), probe, str(root), *map(str, numbers)],
            cwd=Path(__file__).resolve().parent,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            check=False,
            timeout=60,
        )
        if result.returncode:
            errors.seek(max(0, errors.tell() - 8000))
            raise AssertionError(errors.read().decode(errors="replace"))


def write_build(directory: Path, source: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "build.py").write_text(f"from roadie.build import *\n\n{source}")
    return directory


def plan_names(directory: Path, result: str | None = None) -> list[str | None]:
    return [step.name for step in load(directory).plan(result)]


def run_cli(arguments: list[str]) -> None:
    command, bound, _ = cli.app.parse_args(arguments)
    command(*bound.args, **bound.kwargs)


def git_init(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=directory, check=True)


class Note(Step[str]):
    def build(self, run: Run) -> str:
        return "v"


class Boom(Step[None]):
    def build(self, run: Run) -> None:
        raise RuntimeError("nope")


@dataclass(eq=False)
class Value(Step[str]):
    value: Attribute[str]

    def build(self, run: Run) -> str:
        return self.value


@dataclass(eq=False)
class TextFile(File):
    text: Attribute[str]

    def build(self, run: Run) -> Path:
        artifact = run.artifact(self, ".txt")
        with artifact.open("w", newline="\n") as handle:
            handle.write(self.text)
        return artifact


def passing_check(*extra: str) -> str:
    """Build-file `Check(...)` source that exits 0 on every platform."""
    args = ", ".join([repr(sys.executable), repr("-c"), repr("pass"), *(repr(a) for a in extra)])
    return f"Check({args})"


def failing_check() -> str:
    """Build-file `Check(...)` source that exits 1 on every platform."""
    return f"Check({sys.executable!r}, '-c', 'raise SystemExit(1)')"


EMITTER = """
from dataclasses import dataclass
from pathlib import Path
from roadie.engine.run import Run

@dataclass(eq=False)
class Emitter(File):
    text: Attribute[str] = "v1"
    def build(self, run: Run) -> Path:
        path = run.artifact(self, ".txt")
        path.write_text(self.text)
        (self.build_dir / "ran.txt").write_text("ran")
        return path

api = Emitter()
"""


class _Exited:
    def wait(self, timeout: float | None = None) -> int:
        return 0

    def poll(self) -> int:
        return 0


class Stopped:
    """A deployment whose process has already exited."""

    def __init__(self) -> None:
        self.url = "http://127.0.0.1:9"
        self.process = _Exited()

    def stop(self) -> None:
        return None


class FakeDeployment:
    """A deployment whose process exits with `status`, or waits to be interrupted."""

    def __init__(self, status: int | None = 0, interrupt: bool = False) -> None:
        self.url = "http://127.0.0.1:9"
        self.process = self
        self.status = status
        self.interrupt = interrupt
        self.waiting = threading.Event()
        self.release = threading.Event()
        self.stopped = False

    def wait(self, timeout: float | None = None) -> int:
        if self.interrupt:
            self.waiting.set()
            if not self.release.wait(5):
                raise AssertionError("the service was not interrupted")
            raise KeyboardInterrupt
        self.waiting.set()
        assert self.status is not None
        return self.status

    def stop(self) -> None:
        self.stopped = True


def fake_server(deployment: object) -> Service:
    class Server(Service):
        def build(self, run: Run) -> object:
            return deployment

    server = Server()
    server.name = "server"
    return server
