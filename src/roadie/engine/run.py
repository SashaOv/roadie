import contextvars
import os
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from dotenv import dotenv_values

from roadie.engine.enforce import (
    built_files,
    declared_files,
    undeclared_reads,
)
from roadie.engine.errors import RoadieError, StepFailed
from roadie.engine.files import listed_files
from roadie.engine.fingerprint import fingerprint
from roadie.engine.inputs import run_scope
from roadie.engine.lock import HeldLock, acquire_run_lock
from roadie.engine.parameters import (
    ParameterValues,
    bind_parameters,
    current_step,
    reset_parameters,
)
from roadie.engine.prefix import parallel_output, reset_prefix, set_prefix
from roadie.engine.process import (
    OUTPUT_LINE_LIMIT,
    TraceCollector,
    collect_traces,
    command_context,
    interrupt_on_terminate,
    interrupt_requested,
    raise_unhandled_interrupt,
    request_stop,
    reset_interrupt,
    set_before_stop,
    wait_for_interrupt,
)
from roadie.engine.progress import DryProgress, Progress
from roadie.engine.records import (
    artifact_dir,
    load_records,
    save_records,
    sweep_stale_state,
)
from roadie.engine.reload import StackReload
from roadie.engine.report import Report
from roadie.engine.root import project_root, use_project_root
from roadie.engine.sources import LoadedSources
from roadie.engine.step import Composite, Step
from roadie.system import tracing_error

_records = threading.Lock()
_RETIRED_VALUE_LIMIT = 1024


class Run:
    _jobs: int
    _service_steps: tuple[Step[Any], ...]
    _rebuild: Callable[[Sequence[Step[Any]]], dict[int, str]] | None
    _service_fingerprints: dict[int, str]
    _sources: LoadedSources | None
    _stack_reload: StackReload | None
    _started_ns: int

    def __init__(
        self,
        *,
        locked: bool = False,
        env: Mapping[str, str] | None = None,
        jobs: int = 1,
    ) -> None:
        self._values: dict[int, object] = {}
        self._service_steps = ()
        self._rebuild = None
        self._service_fingerprints = {}
        self._sources = None
        self._stack_reload = None
        self._started_ns = time.time_ns()
        self._jobs = jobs
        # (spec) Step values
        self.env: Mapping[str, str] = MappingProxyType(dict(env or {}))
        self.reused: set[int] = set()
        self.locked = locked
        self._artifacts: dict[int, list[str]] = {}
        self._artifact_lock = threading.Lock()

    # (spec) Step values
    def __getitem__[T](self, step: Step[T]) -> T:
        if id(step) not in self._values:
            raise RoadieError(
                f"{step._label()} is not available in this run"
            )
        return cast(T, self._values[id(step)])

    # (spec) Artifacts
    def artifact(self, step: Step[Any], suffix: str) -> Path:
        root = project_root()
        stem = step.variable or step._label()
        destination = root / "target" / "roadie" / artifact_dir(step.build_dir, root) / f"{stem}{suffix}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._artifact_lock:
            names = self._artifacts.setdefault(id(step), [])
            if destination.name not in names:
                names.append(destination.name)
        return destination

    def _artifact_names(self, step: Step[Any]) -> list[str]:
        with self._artifact_lock:
            return list(self._artifacts.get(id(step), ()))


@dataclass(frozen=True)
class _Plan:
    steps: tuple[Step[Any], ...]
    requested: frozenset[int]
    served: frozenset[int]
    leading: int
    jobs: int
    dry: bool
    prerequisites: dict[int, set[int]]
    blockers: dict[int, set[int]]

    @classmethod
    def build(
        cls,
        steps: Sequence[Step[Any]],
        *,
        requested: set[int],
        leading: int,
        jobs: int,
        dry: bool,
    ) -> "_Plan":
        present = {id(step) for step in steps}
        prerequisites = {
            id(step): {id(item) for item in step.dependencies() if id(item) in present}
            for step in steps
        }
        return cls(
            steps=tuple(steps),
            requested=frozenset(requested),
            served=frozenset(id(step) for step in steps if id(step) in requested and step.serves),
            leading=leading,
            jobs=jobs,
            dry=dry,
            prerequisites=prerequisites,
            blockers=_blockers(steps, requested),
        )

    def next_ready(self, finished: set[int], running: set[int]) -> Step[Any] | None:
        if any(type(item).asks for item in self.steps if id(item) in running):
            return None
        prefix_done = all(id(step) in finished for step in self.steps[: self.leading])
        for index, step in enumerate(self.steps):
            if id(step) in finished or id(step) in running:
                continue
            if type(step).asks and running:
                continue
            if index < self.leading:
                if any(id(earlier) not in finished for earlier in self.steps[:index]):
                    continue
            elif not prefix_done:
                continue
            if (
                id(step) in self.requested
                and type(step).once_per_run
                and any(
                    id(other) not in finished
                    and other is not step
                    and not self._depends_on(id(other), id(step), set())
                    for other in self.steps
                )
            ):
                continue
            if self.prerequisites[id(step)].issubset(finished):
                return step
        return None

    def _depends_on(self, step_id: int, target: int, seen: set[int]) -> bool:
        if step_id in seen:
            return False
        seen.add(step_id)
        dependencies = self.prerequisites.get(step_id, set())
        if target in dependencies:
            return True
        return any(
            self._depends_on(dependency, target, seen) for dependency in dependencies
        )


class _Live:
    """The steps a run has built and not yet torn down, in start order."""

    _retired: dict[tuple[int, int], tuple[Step[Any], object]]

    def __init__(self, run: Run, blockers: dict[int, set[int]]) -> None:
        self._run = run
        self._blockers = blockers
        self._steps: list[Step[Any]] = []
        self._retired = {}

    def add(self, step: Step[Any], value: object) -> None:
        self._run._values[id(step)] = value
        self._steps.append(step)

    def replace(self, step: Step[Any], value: object) -> None:
        self._run._values[id(step)] = value

    def adopt(self, staged: "_Live") -> None:
        """Keep the rebuilt values and retain superseded resources until teardown."""
        retired = self._retired.copy()
        for step in staged._steps:
            value = staged._run[step]
            retired.pop((id(step), id(value)), None)
            if step in self and type(step).teardown is not Step.teardown:
                old = self._run[step]
                if old is not value:
                    retired[id(step), id(old)] = (step, old)
        if len(retired) > _RETIRED_VALUE_LIMIT:
            raise RoadieError("too many replaced build values to keep; stop and start Roadie again")

        first_service = next(
            (index for index, step in enumerate(self._steps) if step.serves), len(self._steps)
        )
        added: list[Step[Any]] = []
        for step in staged._steps:
            if step not in self:
                added.append(step)
            self.replace(step, staged._run._values.pop(id(step)))
        self._steps[first_service:first_service] = added
        self._retired = retired
        staged._steps.clear()

    def take_due(self, finished: set[int]) -> list[tuple[Step[Any], object]]:
        due = [step for step in self._steps if self._blockers[id(step)].issubset(finished)]
        for step in due:
            self._steps.remove(step)
        return [(step, self._run._values.pop(id(step))) for step in reversed(due)]

    def take_all(self) -> list[tuple[Step[Any], object]]:
        expired = [(step, self._run._values.pop(id(step))) for step in reversed(self._steps)]
        self._steps.clear()
        expired.extend(reversed(self._retired.values()))
        self._retired.clear()
        return expired

    def owns(self, step: Step[Any], value: object) -> bool:
        return (
            (step in self and self._run[step] is value)
            or (id(step), id(value)) in self._retired
        )

    def serving(self) -> list[Step[Any]]:
        return [step for step in self._steps if step.serves]

    def __contains__(self, step: Step[Any]) -> bool:
        return id(step) in self._run._values


class _Scheduler:
    def __init__(
        self,
        plan: _Plan,
        run: Run,
        live: _Live,
        *,
        run_lock: HeldLock | None,
        progress: Progress,
        enforce: bool = False,
        rebuild_from: "_Scheduler | None" = None,
        sources: LoadedSources | None = None,
        prepare: bool = False,
        stack_reload: StackReload | None = None,
    ) -> None:
        self.plan = plan
        self.run = run
        self.live = live
        self.enforce = enforce
        self._rebuild_from = rebuild_from
        self.sources = sources
        self.prepare = prepare
        self.stack_reload = stack_reload
        self.traces: dict[int, TraceCollector] = {}
        self.undeclared: dict[int, list[str]] = {}
        self._listed: set[Path] | None = None
        self.run_lock = run_lock
        self.condition = threading.Condition(threading.RLock())
        self.finished: set[int] = set()
        self.running: set[int] = set()
        self.failures: list[BaseException] = []
        self.interrupted = False
        self.outputs: dict[int, str] = {}
        self._fingerprints: dict[int, str] = {}
        self.started: set[int] = set()
        self.guards = {
            id(step): threading.Lock() for step in plan.steps if step.deferred
        }
        self.result: list[object] = []
        self.progress = progress
        self._announced = False
        self._announce_lock = threading.RLock()

    def _listed_files(self, step: Step[Any]) -> set[Path]:
        if self._listed is None:
            try:
                self._listed = set(listed_files(project_root()))
            except RoadieError as error:
                self.progress.failed(step)
                raise StepFailed(step._label(), str(error)) from error
        return self._listed

    def _check(self, step: Step[Any]) -> list[str]:
        if not self.enforce:
            return []
        collector = self.traces.get(id(step))
        if collector is None or not collector.reads:
            return []
        with self.condition:
            values = dict(self.run._values)
        return undeclared_reads(
            reads=collector.reads,
            written=collector.written,
            declared=declared_files(step),
            built=built_files(values, step),
            listed=self._listed_files(step),
            root=project_root(),
        )

    def _complete(self, step: Step[Any], missing: list[str], *, reused: bool = False) -> None:
        if missing:
            with self.condition:
                self.undeclared[id(step)] = missing
        self.progress.completed(step, missing=missing, reused=reused)

    def report_interrupt(self, activity: "_Scheduler | None" = None) -> None:
        activity = activity or self
        with self._announce_lock:
            if self._announced:
                return
            self._announced = True
            with activity.condition:
                running_now = set(activity.running)
                names = [
                    step._label() for step in activity.plan.steps if id(step) in running_now
                ]
                names.extend(
                    step._label()
                    for step in self.live.serving()
                    if id(step) not in running_now
                )
        self.progress.stopping(names)

    def schedule(self) -> object:
        jobs = self.plan.jobs
        with parallel_output(OUTPUT_LINE_LIMIT) if jobs > 1 else nullcontext():
            if jobs == 1:
                self._work(propagate=True)
                return self.result[-1] if self.result else None
            threads = [
                threading.Thread(
                    target=contextvars.copy_context().run,
                    args=(self._work,),
                    kwargs={"propagate": False},
                )
                for _ in range(jobs)
            ]
            try:
                for thread in threads:
                    thread.start()
                for thread in threads:
                    while thread.is_alive():
                        # Not held: a program that Ctrl-C also reached must not end first.
                        thread.join(0.1)
                        raise_unhandled_interrupt()
            except KeyboardInterrupt:
                request_stop()
                for thread in threads:
                    while thread.is_alive():
                        thread.join(0.1)
                raise
            if self.interrupted:
                raise KeyboardInterrupt
            return self.result[-1] if self.result else None

    def serve(self) -> object:
        if self.run_lock is not None:
            sweep_stale_state(project_root())
            self.run_lock.release()
        self.progress.finished()
        if self.sources is not None:
            self.sources = LoadedSources.capture(self.sources.digests)
        self.run._service_steps = tuple(self.live.serving())
        self.run._rebuild = self._rebuild_services
        self.run._service_fingerprints = {
            id(step): self._fingerprints.get(id(step), self.outputs[id(step)])
            for step in self.run._service_steps
        }
        self.run._sources = self.sources
        self.run._stack_reload = self.stack_reload
        try:
            for step in self.run._service_steps:
                if id(step) in self.plan.served:
                    value = self.run[step]
                    try:
                        step.serve(self.run, value)
                    except (KeyboardInterrupt, StepFailed):
                        raise
                    except BaseException as error:
                        raise StepFailed(step._label(), _reason(error)) from error
                    if self.result and self.result[-1] is value:
                        self.result[-1] = self.run[step]
            return self.result[-1] if self.result else None
        finally:
            self.run._rebuild = None
            self.run._service_fingerprints.clear()
            self.run._sources = None
            self.run._stack_reload = None
            self.run._service_steps = ()

    def _rebuild_services(self, services: Sequence[Step[Any]]) -> dict[int, str]:
        needed: set[int] = set()
        pending = list(services)
        while pending:
            step = pending.pop()
            if id(step) not in needed:
                needed.add(id(step))
                pending.extend(step.dependencies())
        steps = [step for step in self.plan.steps if id(step) in needed]
        plan = _Plan.build(steps, requested=set(), leading=0, jobs=self.plan.jobs, dry=False)
        run = Run(locked=self.run.locked, env=self.run.env, jobs=plan.jobs)
        live = _Live(run, plan.blockers)
        rebuild = _Scheduler(
            plan, run, live, run_lock=None, progress=self.progress,
            enforce=self.enforce, rebuild_from=self,
        )
        for step in steps:
            if step.serves and step in self.live:
                run._values[id(step)] = self.run[step]

        held = acquire_run_lock(project_root(), wait_for_interrupt=wait_for_interrupt)
        previous_before_stop = set_before_stop(lambda: self.report_interrupt(rebuild))
        try:
            with run_scope():
                if self.sources is not None:
                    self.sources.check(project_root())
                rebuild.schedule()
            if interrupt_requested():
                raise KeyboardInterrupt
            rebuild._check_build()
            self.live.adopt(live)
            self.outputs.update(rebuild.outputs)
            self._fingerprints.update(rebuild._fingerprints)
            return {id(step): rebuild.outputs[id(step)] for step in services}
        finally:
            try:
                _teardown([
                    (step, value) for step, value in live.take_all()
                    if not self.live.owns(step, value)
                ])
            finally:
                set_before_stop(previous_before_stop)
                held.release()

    def _check_build(self) -> None:
        if self.interrupted:
            raise KeyboardInterrupt
        if self.failures:
            raise self.failures[0]
        if self.undeclared:
            names = [step._label() for step in self.plan.steps if id(step) in self.undeclared]
            raise RoadieError(f"undeclared reads in {len(names)} steps: {', '.join(names)}")

    def _work(self, *, propagate: bool) -> None:
        token = None

        def end_prefix() -> None:
            nonlocal token
            if token is not None:
                sys.stdout.flush()
                reset_prefix(token)
                token = None

        while True:
            with self.condition:
                if self.failures:
                    return
                if self._rebuild_from is not None and interrupt_requested():
                    self.interrupted = True
                    self.condition.notify_all()
                    return
                step = self.plan.next_ready(self.finished, self.running)
                if step is None:
                    if self.running:
                        self.condition.wait()
                        continue
                    if any(id(item) not in self.finished for item in self.plan.steps):
                        raise RoadieError("cannot schedule the plan")
                    return
                self.running.add(id(step))
                self.condition.notify_all()
                # Claim the other ready steps before this one starts, so both
                # step-start times are written before either step runs.
                while (
                    not self.failures
                    and len(self.running) < self.plan.jobs
                    and self.plan.next_ready(self.finished, self.running) is not None
                ):
                    self.condition.wait()
                cancelled = self._rebuild_from is not None and interrupt_requested()
                if self.failures or cancelled:
                    self.running.discard(id(step))
                    self.interrupted = self.interrupted or cancelled
                    self.condition.notify_all()
                    return
            token = set_prefix(step._label()) if self.plan.jobs > 1 else None
            try:
                try:
                    self._execute_step(step)
                except KeyboardInterrupt:
                    self.progress.interrupted(step)
                    end_prefix()
                    request_stop()
                    with self.condition:
                        self.running.discard(id(step))
                        self.finished.add(id(step))
                        self.interrupted = True
                        self.condition.notify_all()
                    if propagate:
                        raise
                    return
                except BaseException as error:  # noqa: BLE001 — SystemExit is a step failure
                    self.progress.failed(step)
                    end_prefix()
                    failure = (
                        error
                        if isinstance(error, StepFailed)
                        else StepFailed(step._label(), _reason(error))
                    )
                    with self.condition:
                        names = [
                            item._label()
                            for item in self.plan.steps
                            if id(item) in self.running and item is not step
                        ]
                        self.running.discard(id(step))
                        self.finished.add(id(step))
                        if not self.failures:
                            if names:
                                print(f"waiting for {', '.join(names)}", flush=True)
                            self.failures.append(failure)
                        else:
                            print(failure, file=sys.stderr)
                        self.condition.notify_all()
                    if propagate:
                        raise failure
                    return
                else:
                    with self.condition:
                        self.running.discard(id(step))
                        self.finished.add(id(step))
                        if id(step) in self.plan.requested and step in self.live:
                            self.result.append(self.run[step])
                        expired = (
                            [] if self.failures or self._rebuild_from is not None
                            else self.live.take_due(self.finished - self.plan.served)
                        )
                        self.condition.notify_all()
                    _teardown(expired)
            finally:
                end_prefix()

    def _execute_step(self, step: Step[Any]) -> None:
        try:
            self._run_one(step)
        except KeyboardInterrupt:
            raise
        except StepFailed:
            if interrupt_requested():
                raise KeyboardInterrupt
            raise
        except BaseException as error:
            if interrupt_requested():
                raise KeyboardInterrupt from error
            raise StepFailed(step._label(), _reason(error)) from error

    def _invoke(self, step: Step[Any]) -> tuple[object, float | None]:
        began = self.progress.building(step)
        collector = TraceCollector() if self.enforce else None
        if collector is not None:
            self.traces[id(step)] = collector
        try:
            with (
                current_step(step),
                command_context(
                    inherit=_inherits_stdin(step, self.plan.requested),
                ),
                collect_traces(collector) if collector is not None else nullcontext(),
            ):
                value = step.build(self.run)
            if collector is not None and collector.failure is not None:
                reason, cause = collector.failure
                raise StepFailed(step._label(), reason) from cause
        except BaseException as error:
            # A program can fail because Ctrl-C stopped it; that step was interrupted.
            if isinstance(error, KeyboardInterrupt) or interrupt_requested():
                self.progress.interrupted(step)
            else:
                self.progress.failed(step)
            if isinstance(error, (KeyboardInterrupt, StepFailed)):
                raise
            raise StepFailed(step._label(), _reason(error)) from error
        return value, None if began is None else time.monotonic() - began

    def _run_one(self, step: Step[Any]) -> None:
        step_fingerprint = fingerprint(step, outputs=self.outputs, env=self.run.env)
        source = self._rebuild_from
        if (source is None and step.deferred and id(step) not in self.plan.requested) or (
            source is not None and step.serves
        ):
            # A deferred step's output fingerprint is its step fingerprint, so a
            # consumer can be reused without it. The consumer builds it.
            with self.condition:
                self.outputs[id(step)] = step_fingerprint
            return
        record = None if self.enforce or self.prepare else _matching(step, step_fingerprint)
        composite_reused = (
            isinstance(step, Composite)
            and bool(step.steps)
            and all(id(member) in self.run.reused for member in step.steps)
        )
        if self.plan.dry:
            if record is not None or composite_reused:
                self._record_reused(
                    step, lambda: str(record["output"]) if record is not None else step_fingerprint
                )
            else:
                self._start_deferred(step)
                self.progress.building(step)
                with self.condition:
                    if step.deferred:
                        self.started.add(id(step))
                    self.outputs[id(step)] = "dry"
        elif record is not None:
            borrow = (
                source is not None and step in source.live
                and source._fingerprints.get(id(step)) == step_fingerprint
            )
            value = source.run[step] if borrow and source is not None else step.decode(record["value"])
            self._record_reused(
                step, lambda: self._kept(
                    step, value, built=False, step_fingerprint=step_fingerprint, borrowed=borrow,
                )
            )
        else:
            self._start_deferred(step)
            if composite_reused:
                self.progress.reusing(step)
            value, elapsed = self._invoke(step)

            def keep() -> str:
                return self._kept(
                    step, value, built=True, composite_reused=composite_reused,
                    step_fingerprint=step_fingerprint, elapsed=elapsed,
                )

            if composite_reused:
                self._record_reused(step, keep)
            else:
                output = keep()
                with self.condition:
                    self.outputs[id(step)] = output
            if step.deferred:
                with self.condition:
                    self.started.add(id(step))

    def _record_reused(self, step: Step[Any], output: Callable[[], str]) -> None:
        with self.condition:
            self.run.reused.add(id(step))
        self.progress.reused(step)
        fingerprint = output()
        with self.condition:
            self.outputs[id(step)] = fingerprint

    def _kept(
        self, step: Step[Any], value: object, *, built: bool,
        step_fingerprint: str, elapsed: float | None = None, composite_reused: bool = False,
        borrowed: bool = False,
    ) -> str:
        with self.condition:
            if borrowed:
                self.run._values[id(step)] = value
            else:
                self.live.add(step, value)
        if built:
            value = step.publish(self.run, value)
            with self.condition:
                self.live.replace(step, value)
        step.report(self.run, value)
        missing = self._check(step) if built else []
        output = _output_fingerprint(step, value, step_fingerprint)
        if not missing:
            _remember(step, step_fingerprint, output, value, run=self.run, built=built)
        with self.condition:
            self._fingerprints[id(step)] = step_fingerprint
        self.progress.built(step, elapsed)
        self._complete(step, missing, reused=not built or composite_reused)
        if not self.prepare and not step.serves and self.plan.requested == {id(step)}:
            if self.run_lock is not None:
                sweep_stale_state(project_root())
                self.run_lock.release()
            step.serve(self.run, value)
        return output

    def _start_deferred(self, step: Step[Any]) -> None:
        """Build the deferred steps `step` takes, just before `step` builds.

        A deferred step starts once. A consumer that needs it while it starts waits.
        """
        if self._rebuild_from is not None:
            return
        for dependency in step.dependencies():
            if not dependency.deferred:
                continue
            self._start_one(dependency)

    def _start_one(self, dependency: Step[Any]) -> None:
        self._start_deferred(dependency)
        with self.guards[id(dependency)]:
            if id(dependency) in self.started:
                return
            if self.plan.dry:
                self.progress.building(dependency)
                with self.condition:
                    self.started.add(id(dependency))
                return
            value, elapsed = self._invoke(dependency)
            with self.condition:
                self.live.add(dependency, value)
                self.started.add(id(dependency))
            missing = self._check(dependency)
            self.progress.built(dependency, elapsed)
            self._complete(dependency, missing)


def execute(
    steps: Sequence[Step[Any]],
    *,
    root: Path,
    locked: bool = False,
    config_env: Sequence[Path] = (),
    env: Sequence[Path] = (),
    dry: bool = False,
    jobs: int = 1,
    targets: Sequence[Step[Any]] | None = None,
    parameters: ParameterValues | None = None,
    leading: int = 0,
    report: Path | None = None,
    enforce: bool = False,
    sources: LoadedSources | None = None,
    prepare: bool = False,
    stack_reload: StackReload | None = None,
) -> object:
    if jobs < 1:
        raise RoadieError("--jobs must be at least 1")
    # The CLI loads the build file before these refusals. Both precede the run lock.
    if enforce and dry:
        raise RoadieError("--enforce does not apply to --dry")
    if enforce:
        refusal = tracing_error()
        if refusal is not None:
            raise RoadieError(refusal)
    _one_requested(targets if targets is not None else steps[-1:])
    with use_project_root(root):
        writer = Report(report) if report is not None else None
        try:
            held = acquire_run_lock(root)
            try:
                values = _run_env((*config_env, *env))
                run = Run(locked=locked, env=values, jobs=jobs)
                with _run_environ(values):
                    if targets is None:
                        requested = {id(steps[-1])} if steps else set()
                        names = [steps[-1]._label()] if steps else []
                    else:
                        requested = {id(step) for step in targets}
                        names = [step._label() for step in targets]
                    parameter_steps = steps
                    if prepare:
                        steps, leading = _preparable(steps, leading)
                        requested.intersection_update(id(step) for step in steps)
                    plan = _Plan.build(
                        steps, requested=requested, leading=leading, jobs=jobs, dry=dry
                    )
                    live = _Live(run, plan.blockers)
                    progress = DryProgress() if dry else Progress(writer)
                    scheduler = _Scheduler(
                        plan, run, live, run_lock=held, progress=progress, enforce=enforce,
                        sources=sources, prepare=prepare, stack_reload=stack_reload,
                    )
                    return _run_steps(scheduler, parameters, names, parameter_steps)
            finally:
                held.release()
        finally:
            if writer is not None:
                writer.close()


def _run_steps(
    scheduler: "_Scheduler",
    parameters: ParameterValues | None,
    names: list[str],
    parameter_steps: Sequence[Step[Any]],
) -> object:
    plan = scheduler.plan
    steps = plan.steps
    live = scheduler.live
    progress = scheduler.progress
    dry = plan.dry
    requested = plan.requested
    reset_interrupt()
    succeeded = False
    outcome = "succeeded"
    previous_before_stop = set_before_stop(scheduler.report_interrupt)
    try:
        with run_scope(), interrupt_on_terminate():
            bound = None
            try:
                bound = bind_parameters(
                    parameter_steps,
                    parameters if parameters is not None else ParameterValues({}, {}),
                )
                progress.run_start(names, plan.jobs)
                value = scheduler.schedule()
                scheduler._check_build()
                for step in steps:
                    if step.deferred and id(step) not in requested and id(step) not in scheduler.started:
                        progress.not_started(step)
                if isinstance(progress, DryProgress):
                    progress.render_plan(steps)
                    return None
                if plan.served:
                    value = scheduler.serve()
                    if interrupt_requested():
                        outcome = "interrupted"
                succeeded = True
            except KeyboardInterrupt:
                outcome = "interrupted"
                scheduler.report_interrupt()
                raise
            except BaseException:
                if outcome == "succeeded":
                    outcome = "failed"
                raise
            finally:
                try:
                    if not dry:
                        with scheduler.condition:
                            expired = live.take_all()
                        _teardown(expired)
                except KeyboardInterrupt:
                    outcome = "interrupted"
                    raise
                except BaseException:
                    if outcome == "succeeded":
                        outcome = "failed"
                    raise
                finally:
                    progress.run_end(outcome)
                    if bound is not None:
                        reset_parameters(bound)
                    reset_interrupt()
    except KeyboardInterrupt:
        scheduler.report_interrupt()
        raise
    finally:
        set_before_stop(previous_before_stop)
    if succeeded:
        progress.finished()
    return value


def _preparable(steps: Sequence[Step[Any]], leading: int) -> tuple[list[Step[Any]], int]:
    ready: set[int] = set()
    selected: list[Step[Any]] = []
    setup = 0
    for index, step in enumerate(steps):
        if not step.serves and _reusable(step) and all(id(item) in ready for item in step.dependencies()):
            selected.append(step)
            ready.add(id(step))
            setup += index < leading
    return selected, setup


def _blockers(steps: Sequence[Step[Any]], requested: set[int]) -> dict[int, set[int]]:
    present = {id(step) for step in steps}
    blockers = {id(step): {id(step)} for step in steps}
    for step in steps:
        for dependency in step.dependencies():
            if id(dependency) in present:
                blockers[id(dependency)].add(id(step))

    def extend(step: Step[Any], holders: set[int], seen: set[int]) -> None:
        for dependency in step.dependencies():
            if id(dependency) not in present or id(dependency) in seen:
                continue
            seen.add(id(dependency))
            blockers[id(dependency)].update(holders)
            extend(dependency, holders, seen)

    for step in steps:
        if step.deferred and id(step) not in requested:
            extend(step, set(blockers[id(step)]), set())
    return blockers


# (spec) Deferred steps
def _inherits_stdin(step: Step[Any], requested: frozenset[int]) -> bool:
    """See docs/spec.md, "Step hooks"."""
    return not step.serves or (id(step) in requested and bool(getattr(step, "keeps_stdin", False)))


# (spec) Environment files
# (spec) Step values
def _run_env(paths: Sequence[Path]) -> dict[str, str]:
    """Read the run's env files in order; later files win.

    Return only the values the run adds: a key the process environment
    already holds is left to the process and is not hashed.
    """
    merged: dict[str, str] = {}
    for raw in paths:
        path = _resolve_env_path(raw)
        if not path.is_file():
            raise RoadieError(f"environment file does not exist: {path}")
        loaded = dotenv_values(path)
        merged.update(
            {key: value for key, value in loaded.items() if value is not None}
        )
    return {key: value for key, value in merged.items() if key not in os.environ}


# (spec) Environment files
@contextmanager
def _run_environ(values: Mapping[str, str]) -> Generator[None]:
    """Hold the run's added values in `os.environ` for the run's lifetime.

    Remove exactly the keys the run added, however the run ends. A value a
    step changed or deleted is not restored.
    """
    added: list[str] = []
    try:
        for key, value in values.items():
            added.append(key)
            os.environ[key] = value
        yield
    finally:
        for key in added:
            os.environ.pop(key, None)


def _resolve_env_path(path: Path) -> Path:
    if path.is_absolute():
        return path
    return (Path.cwd() / path).resolve()


def _reusable(step: Step[Any]) -> bool:
    return bool(step.variable) and type(step).reusable and type(step).recorded


# (spec) Reusing a step
def _matching(step: Step[Any], step_fingerprint: str) -> dict[str, Any] | None:
    if not _reusable(step):
        return None
    with _records:
        record = load_records(step.build_dir, project_root()).get(step.variable or "")
    if not isinstance(record, dict) or record.get("fingerprint") != step_fingerprint:
        return None
    if not step.matches(record.get("value")):
        return None
    return record


# (spec) Records
def _remember(
    step: Step[Any],
    step_fingerprint: str,
    output: str,
    value: object,
    *,
    run: Run,
    built: bool,
) -> None:
    if not _reusable(step):
        return
    root = project_root()
    with _records:
        records = load_records(step.build_dir, root)
        assert step.variable is not None
        previous = records.get(step.variable)
        if step.build_variables is not None:
            records = {key: item for key, item in records.items() if key in step.build_variables}
        if built:
            artifacts = run._artifact_names(step)
        else:
            stored = previous.get("artifacts") if isinstance(previous, dict) else None
            artifacts = (
                [name for name in stored if isinstance(name, str)]
                if isinstance(stored, list)
                else []
            )
        records[step.variable] = {
            "fingerprint": step_fingerprint,
            "output": output,
            "value": step.encode(value),
            "artifacts": artifacts,
        }
        save_records(step.build_dir, records, root)


# (spec) Step hooks
def _output_fingerprint(step: Step[Any], value: object, step_fingerprint: str) -> str:
    if not type(step).recorded:
        return step_fingerprint
    return step.output_fingerprint(step_fingerprint, value)


def _reason(error: BaseException) -> str:
    if isinstance(error, SystemExit) and isinstance(error.code, str):
        return error.code
    return str(error).strip() or type(error).__name__


# (spec) Teardown
def _teardown(expired: list[tuple[Step[Any], object]]) -> None:
    errors: list[StepFailed] = []
    for step, value in expired:
        try:
            step.teardown(value)
        except Exception as error:  # noqa: BLE001 — finish releasing the other steps
            errors.append(
                StepFailed(
                    step._label(), f"teardown: {_reason(error)}"
                )
            )
    if errors:
        if sys.exc_info()[1] is None:
            for failure in errors[1:]:
                print(failure, file=sys.stderr)
            raise errors[0]
        for failure in errors:
            print(failure, file=sys.stderr)


def _one_requested(targets: Sequence[Step[Any]]) -> None:
    limited: list[Step[Any]] = []
    for step in targets:
        if type(step).once_per_run and all(item is not step for item in limited):
            limited.append(step)
    if len(limited) < 2:
        return
    labels = [step._label() for step in limited]
    if len(labels) == 2:
        shown = f"{labels[0]} and {labels[1]}"
    else:
        shown = ", ".join(labels[:-1]) + f" and {labels[-1]}"
    raise RoadieError(f"{shown} can each be requested only once per run; request one of them")
