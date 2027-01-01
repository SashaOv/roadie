"""Run results of a Roadie build file and the steps they depend on."""

import os
import sys
import traceback
from collections.abc import Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any

from roadie.engine.errors import RoadieError
from roadie.engine.graph import Graph, load
from roadie.engine.lock import clean_project
from roadie.engine.parameters import ParameterValues
from roadie.engine.reload import (
    PREPARE_OPTION,
    REPLACEMENT_VARIABLE,
    StackReload,
    fresh_imports,
)
from roadie.engine.report import Report, render_summary
from roadie.engine.root import find_project_root, use_project_root
from roadie.engine.run import execute
from roadie.engine.serving import request_restart
from roadie.engine.sources import LoadedSources
from roadie.engine.step import Step
from roadie.system.terminal import without_background_stdin

with without_background_stdin():
    from cyclopts import App, Parameter

app = App(help=__doc__, version_flags=())
_invocation: ContextVar[StackReload | None] = ContextVar("roadie_invocation", default=None)


# (spec) Command line
@app.default
def run(
    *results: str,
    file: Annotated[
        Path,
        Parameter(
            name=["--file", "-f"],
            help="Build file, or a directory containing build.py. The default is .",
        ),
    ] = Path("."),
    base_dir: Annotated[
        Path | None,
        Parameter(name="--base-dir", help="Resolve step paths and commands from this directory"),
    ] = None,
    locked: Annotated[bool, Parameter(negative=False, help="Fail when generated tracked files would change")] = False,
    env: Annotated[
        Sequence[Path] | None,
        Parameter(name="--env", help="KEY=VALUE environment file; may be repeated", negative=False),
    ] = None,
    dry_run: Annotated[
        bool,
        Parameter(
            name=["--dry-run", "--dry"],
            negative=False,
            help="Print how a run would report each step, and build nothing",
        ),
    ] = False,
    clean: Annotated[
        bool,
        Parameter(negative=False, help="Delete target/roadie and exit"),
    ] = False,
    jobs: Annotated[
        int | None,
        Parameter(
            name=["--jobs", "-j"],
            help="Run up to N independent steps at once. The default is the number of CPUs Roadie may use",
        ),
    ] = None,
    report: Annotated[
        Path | None,
        Parameter(name="--report", help="Append a JSON line per event to this file"),
    ] = None,
    summary: Annotated[
        Path | None,
        Parameter(name="--summary", help="Print the last run in this report as Markdown"),
    ] = None,
    restart: Annotated[
        str | None,
        Parameter(name="--restart", help="Ask a serving Roadie run to restart this service"),
    ] = None,
    pid: Annotated[
        int | None,
        Parameter(name="--pid", help="Select a serving run for --restart"),
    ] = None,
    enforce: Annotated[
        bool,
        Parameter(name="--enforce", negative=False, help="Build every step and fail on undeclared file reads"),
    ] = False,
    list_results: Annotated[
        bool,
        Parameter(name=["--list", "-l"], negative=False, help="List the build file's results, marking the default"),
    ] = False,
    prepare: Annotated[bool, Parameter(name=PREPARE_OPTION, show=False, negative=False)] = False,
) -> None:
    """Run the named results of a build file, by default its default result."""
    try:
        if restart is not None:
            if (
                results or base_dir is not None or locked or env or dry_run or clean
                or jobs is not None or report is not None or summary is not None or enforce
                or list_results
            ):
                raise RoadieError("--restart takes only --file and --pid")
            if pid is not None and pid < 1:
                raise RoadieError("--pid must be a positive process ID")
            directory = _build_directory(file)
            selected = request_restart(find_project_root(directory.resolve()), restart, pid)
            print(f"asked run {selected} to restart {restart}", flush=True)
            return
        if pid is not None:
            raise RoadieError("--pid requires --restart")
        if summary is not None and (
            bool(results)
            or file != Path(".")
            or base_dir is not None
            or locked
            or bool(env)
            or dry_run
            or clean
            or jobs is not None
            or report is not None
            or enforce
        ):
            raise RoadieError("--summary takes only a report path")
        if summary is not None:
            print(render_summary(summary), end="")
            return
        if list_results and (
            bool(results)
            or locked
            or bool(env)
            or dry_run
            or clean
            or jobs is not None
            or report is not None
            or enforce
        ):
            raise RoadieError("--list takes only --file and --base-dir")
        if report is not None and dry_run:
            raise RoadieError("--report does not apply to --dry")
        if report is not None and clean:
            raise RoadieError("--report does not apply to --clean")
        # A clean exits here before reaching execute.
        if enforce and clean:
            raise RoadieError("--enforce does not apply to --clean")
        if jobs is None:
            jobs = os.process_cpu_count() or 1
        if jobs < 1:
            raise RoadieError("--jobs must be at least 1")
        directory = _build_directory(file)
        if clean:
            clean_project(find_project_root(directory.resolve()))
            return
        run_wide, ordered = _assignments(results)
        names = tuple(name for name, _own in ordered)
        invocation = _invocation.get() or StackReload.capture()
        try:
            graph = load(directory, base_dir=base_dir)
        except (Exception, SystemExit):
            if (prepare or invocation.replacing) and report is not None:
                _report_load_failure(report, directory, names, jobs)
            raise
        if list_results:
            default = graph.result()
            for name, step in graph.results.items():
                print(f"{name}  # default" if step is default else name)
            return
        targets = _targets(graph, names)
        serving = not prepare and not dry_run and any(step.serves for step in targets)
        sources = LoadedSources.capture(graph.build_files) if serving else None
        if invocation.retry_watch is not None and sources is not None:
            invocation.retry_watch.add_fixed_files(tuple(sources.digests))
        steps, leading = graph.scheduled(names)
        own = (
            {id(step): params for step, (_name, params) in zip(targets, ordered, strict=True)}
            if names
            else {}
        )
    except RoadieError as error:
        raise SystemExit(str(error)) from error
    try:
        execute(
            steps,
            root=graph.root,
            locked=locked,
            config_env=graph.env_paths,
            env=env or (),
            dry=dry_run,
            jobs=jobs,
            targets=targets,
            parameters=ParameterValues(run_wide, own),
            leading=leading,
            report=report,
            enforce=enforce,
            sources=sources,
            prepare=prepare,
            stack_reload=invocation if serving else None,
        )
        if invocation.ready:
            invocation.replace()
    except RoadieError as error:
        raise SystemExit(str(error)) from error


def _build_directory(file: Path) -> Path:
    if not file.exists():
        raise RoadieError(f"build file does not exist: {file}")
    return file.parent if file.is_file() else file


def _report_load_failure(report: Path, directory: Path, names: tuple[str, ...], jobs: int) -> None:
    with use_project_root(find_project_root(directory.resolve())):
        writer = Report(report)
        try:
            writer.run_start(list(names), jobs)
            writer.run_end("failed", 0)
        finally:
            writer.close()


def _assignments(
    words: tuple[str, ...],
) -> tuple[dict[str, str], list[tuple[str, dict[str, str]]]]:
    """Split words into a run-wide map and `(result, its parameters)` pairs."""
    run_wide: dict[str, str] = {}
    ordered: list[tuple[str, dict[str, str]]] = []
    current: dict[str, str] | None = None
    for word in words:
        if "=" in word:
            name, value = word.split("=", 1)
            if not name.isidentifier():
                raise RoadieError(f"parameter name must be an identifier: {word}")
            place = run_wide if current is None else current
            if name in place:
                raise RoadieError(f"parameter {name} is given twice")
            place[name] = value
            continue
        current = {}
        ordered.append((word, current))
    return run_wide, ordered


def _targets(graph: Graph, results: tuple[str, ...]) -> list[Step[Any]]:
    if not results:
        return [graph.result()]
    chosen: list[Step[Any]] = []
    for word in results:
        if word not in graph.results and Path(word).is_dir():
            raise RoadieError(
                f"{graph.path} has no result named {word!r}; "
                f"to use the build file in {word}, pass -f {word}"
            )
        chosen.append(graph.result(word))
    return chosen


def main() -> None:
    replacement = os.environ.pop(REPLACEMENT_VARIABLE, None)
    replacing = replacement is not None
    use_fresh_imports = replacing or PREPARE_OPTION in sys.argv[1:]
    invocation = StackReload.capture(replacement=replacement)
    token = _invocation.set(invocation)
    try:
        with fresh_imports() if use_fresh_imports else nullcontext():
            app()
    except (Exception, SystemExit) as error:
        if not (invocation.ready or (replacing and not invocation.started)):
            raise
        if isinstance(error, SystemExit):
            if not error.code:
                raise
            if isinstance(error.code, str):
                print(error.code, file=sys.stderr, flush=True)
        else:
            traceback.print_exception(error)
        invocation.wait_for_retry()
    finally:
        _invocation.reset(token)
