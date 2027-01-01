import io
import json
import os
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from support import (
    EMITTER,
    FakeDeployment,
    Stopped,
    Value,
    execute,
    is_posix,
    isolate_repo,
    run_cli,
    write_build,
)

from roadie import cli
from roadie.build import (
    Attribute,
    Binary,
    Command,
    File,
    Files,
    RoadieError,
    Service,
    Step,
)
from roadie.build import TestResults as Results
from roadie.build import Tests as Checks
from roadie.engine.errors import StepFailed
from roadie.engine.graph import Graph, load
from roadie.engine.lock import lock_path
from roadie.engine.root import use_project_root
from roadie.engine.run import Run
from roadie.system import lock as lock_file
from roadie.system import unlock as unlock_file


# (spec) Requested result
@pytest.mark.parametrize("bounded", [False, True])
def test_rebuild_refreshes_only_changed_inputs_and_owns_their_lifetime(
    bounded: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("old")
    seen: list[str] = []
    cleaned: list[str] = []
    deployment = FakeDeployment()
    if bounded:
        monkeypatch.setattr("roadie.engine.run._RETIRED_VALUE_LIMIT", 2)

    def lock_is_free() -> bool:
        with lock_path(tmp_path).open("r+b") as handle:
            if not lock_file(handle, blocking=False):
                return False
            unlock_file(handle)
            return True

    @dataclass(eq=False)
    class Source(Step[str]):
        files: Attribute[Files]

        def build(self, run: Run) -> str:
            assert not lock_is_free()
            text = source.read_text()
            if text == "broken":
                raise ValueError(text)
            seen.append(text)
            return text

        def teardown(self, value: str) -> None:
            cleaned.append(value)

    @dataclass(eq=False)
    class Consumer(Step[str]):
        source: Attribute[Source]

        def build(self, run: Run) -> str:
            return run[self.source].upper()

    @dataclass(eq=False)
    class Web(Service):
        code: Attribute[Consumer]
        other: Attribute[Step[str]]

        def build(self, run: Run) -> FakeDeployment:
            return deployment

        def serve(self, run: Run, value: FakeDeployment) -> None:
            rebuild = run._rebuild
            assert rebuild is not None
            rebuild([self])
            assert seen == ["independent", "old"]
            assert lock_is_free()
            source.write_text("new")
            rebuild([self])
            assert run[self.code] == "NEW"
            assert lock_is_free()
            assert cleaned == ["old"]
            source.write_text("latest")
            rebuild([self])
            if bounded:
                source.write_text("too many")
                with pytest.raises(RoadieError, match="too many replaced build values"):
                    rebuild([self])
                assert run[self.code] == "LATEST"
                assert cleaned == ["old", "too many"]
            else:
                assert cleaned == ["old"]
            source.write_text("broken")
            with pytest.raises(StepFailed, match="source failed: broken"):
                rebuild([self])
            assert lock_is_free()
            assert run[self.code] == "LATEST"
            assert not value.stopped
            source.write_text("latest")

    class Independent(Step[str]):
        def build(self, run: Run) -> str:
            seen.append("independent")
            return "value"

    reader = Source(Files(str(source)))
    consumer = Consumer(reader)
    independent = Independent()
    web = Web(consumer, independent)
    for name, step in (("source", reader), ("consumer", consumer), ("other", independent)):
        step.name = step.variable = name
    reader.base_dir = consumer.base_dir = independent.base_dir = web.base_dir = tmp_path
    execute([independent, reader, consumer, web], root=tmp_path)
    assert seen == ["independent", "old", "new", "latest", *(["too many"] if bounded else [])]
    assert cleaned[-3:] == ["latest", "new", "old"]
    assert deployment.stopped
    assert "reused other" in capsys.readouterr().out
    if not bounded:
        assert execute([reader, consumer], root=tmp_path) == "LATEST"
        assert "reused consumer" in capsys.readouterr().out


# (spec) Plan order
# (spec) Step values
def test_steps_build_in_plan_order_with_dependency_values(tmp_path: Path) -> None:
    events: list[object] = []

    @dataclass
    class Consumer(Step[str]):
        source: Attribute[Step[str]]

        def build(self, run: Run) -> str:
            events.append(run[self.source])
            return run[self.source] + "!"

    first = Value("first")
    second = Consumer(first)
    third = Consumer(second)
    graph = Graph(tmp_path / "build.py", {"last": third}, tmp_path)
    assert execute(graph.plan()) == "first!!"
    assert events == ["first", "first!"]


# (spec) Teardown
@pytest.mark.parametrize("ending", ["success", "failure", "ctrl-c", "sigterm"])
def test_teardown_after_last_consumer_and_on_failure_or_interrupt(ending: str) -> None:
    if ending == "sigterm" and not is_posix:
        pytest.skip("SIGTERM unwinding is POSIX-only")
    events: list[str] = []

    @dataclass(eq=False)
    class Resource(Step[str]):
        label: Attribute[str]

        def build(self, run: Run) -> str:
            events.append("build " + self.label)
            return self.label

        def teardown(self, value: str) -> None:
            events.append("stop " + value)

    @dataclass(eq=False)
    class Consumer(Step[str]):
        resource: Attribute[Step[str]]

        def build(self, run: Run) -> str:
            events.append("consume " + run[self.resource])
            if ending == "failure":
                raise RuntimeError("rejected")
            if ending == "ctrl-c":
                raise KeyboardInterrupt
            if ending == "sigterm":
                os.kill(os.getpid(), signal.SIGTERM)
            return "consumed"

    class Later(Step[None]):
        def build(self, run: Run) -> None:
            events.append("later")

    held = Resource("held")
    transient = Resource("service")
    consumer = Consumer(transient)
    consumer.name = "consumer"

    # The held resource also belongs to the final step's dependencies.
    @dataclass(eq=False)
    class Last(Step[None]):
        resource: Attribute[Step[str]]

        def build(self, run: Run) -> None:
            events.append("last")

    steps = [held, transient, consumer, Later(), Last(held)]
    if ending == "failure":
        with pytest.raises(StepFailed, match="consumer failed: rejected"):
            execute(steps)
    elif ending in ("ctrl-c", "sigterm"):
        with pytest.raises(KeyboardInterrupt):
            execute(steps)
    else:
        execute(steps)
    assert events[:3] == ["build held", "build service", "consume service"]
    assert events[3:] == (
        ["stop service", "later", "last", "stop held"]
        if ending == "success"
        else ["stop service", "stop held"]
    )


# (spec) Teardown
def test_teardown_failure_is_visible_and_does_not_skip_other_cleanup() -> None:
    stopped: list[str] = []

    @dataclass(eq=False)
    class Resource(Value):
        def teardown(self, value: str) -> None:
            stopped.append(value)
            if value == "broken":
                raise RuntimeError("cannot stop")

    @dataclass(eq=False)
    class Consumer(Step[None]):
        one: Attribute[Step[str]]
        two: Attribute[Step[str]]

        def build(self, run: Run) -> None:
            pass

    one, two = Resource("one"), Resource("broken")
    two.name = "broken"
    with pytest.raises(StepFailed, match="broken.*cannot stop"):
        execute([one, two, Consumer(one, two)])
    assert stopped == ["broken", "one"]


# (spec) Teardown
# (spec) Failures
def test_failure_keeps_its_name_when_teardown_also_fails() -> None:
    class Broken(Value):
        def teardown(self, value: str) -> None:
            raise RuntimeError("stop broke")

    @dataclass(eq=False)
    class Fails(Step[None]):
        resource: Attribute[Step[str]]

        def build(self, run: Run) -> None:
            raise RuntimeError("rejected")

    resource = Broken("resource")
    step = Fails(resource)
    step.name = "consumer"
    with pytest.raises(StepFailed, match="consumer failed: rejected"):
        execute([resource, step])


# (spec) Artifacts
def test_run_artifact_uses_the_build_directory_and_variable(tmp_path: Path) -> None:
    with use_project_root(tmp_path):
        services = tmp_path / "services"
        other = tmp_path / "other"
        first, second = Value("one"), Value("two")
        first.variable, first.build_dir = "api", services
        second.variable, second.build_dir = "api", other
        run = Run()

        assert run.artifact(first, ".yaml") == tmp_path / "target" / "roadie" / "services" / "api.yaml"
        assert run.artifact(second, ".yaml") == tmp_path / "target" / "roadie" / "other" / "api.yaml"
        # build_dir is outside the repository root the run was given.
        external = Value("ext")
        external.variable = "api"
        external.build_dir = Path("/tmp/roadie-outside-build")
        copied = run.artifact(external, ".yaml")
        assert copied.parent.parent == tmp_path / "target" / "roadie" / "_outside"
        assert len(copied.parent.name) == 12
        assert copied.name == "api.yaml"
        unnamed = Value("loose")
        assert run.artifact(unnamed, ".txt") == tmp_path / "target" / "roadie" / "Value.txt"


# (spec) Step values
def test_run_releases_values_at_end() -> None:
    runs: list[Run] = []

    class Capture(Value):
        def build(self, run: Run) -> str:
            runs.append(run)
            return super().build(run)

    step = Capture("value")
    execute([step])
    with pytest.raises(RoadieError, match="not available"):
        runs[0][step]


# (spec) Artifacts
def test_an_artifact_is_named_by_the_step_variable(tmp_path: Path) -> None:
    with use_project_root(tmp_path):
        first, second = Value("first"), Value("second")
        first.variable = "first"
        second.variable = "second"
        run = Run()
        one, two = run.artifact(first, ".txt"), run.artifact(second, ".txt")
        assert one.name == "first.txt"
        assert two.name == "second.txt"


# (spec) Reusing a step
# (spec) Step kinds
def test_second_run_reuses_a_step_and_replays_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    built: list[str] = []

    @dataclass(eq=False)
    class Note(File):
        def build(self, run: Run) -> Path:
            built.append("note")
            path = run.artifact(self, ".txt")
            path.write_text("body")
            return path

    @dataclass(eq=False)
    class Logged(Checks):
        def build(self, run: Run) -> Results:
            built.append("logged")
            return Results((), (f"log-{len(built)}",))

    class Always(Checks):
        reusable = False

        def build(self, run: Run) -> Results:
            built.append("always")
            return Results((), ("always",))

    class Server(Service):
        def build(self, run: Run) -> Stopped:
            built.append("server")
            return Stopped()

    note, logged, always, server = Note(), Logged(), Always(), Server()
    for step, name in ((note, "note"), (logged, "logged"), (always, "always"), (server, "server")):
        step.name = name
        step.variable = name
    execute([note, logged, always, server])
    assert built == ["note", "logged", "always", "server"]
    built.clear()
    execute([note, logged, always, server])
    output = capsys.readouterr().out
    assert built == ["always", "server"]
    assert "reused note" in output
    assert "reused logged" in output
    assert "log-2" in output


# (spec) Reusing a step
# (spec) Step hooks
# (spec) Files input
def test_changed_files_rerun_a_step_and_identical_output_reuses_consumers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    (root / "input.txt").write_text("one")
    built: list[str] = []

    @dataclass(eq=False)
    class Note(File):
        files: Attribute[Files]
        note: Attribute[str] = "a"

        def build(self, run: Run) -> Path:
            built.append("note")
            path = run.artifact(self, ".txt")
            path.write_text((self.base_dir / "input.txt").read_text())
            return path

    @dataclass(eq=False)
    class Downstream(File):
        source: Attribute[File]

        def build(self, run: Run) -> Path:
            built.append("down")
            path = run.artifact(self, ".out")
            path.write_text(run[self.source].read_text() + "!")
            return path

    note = Note(Files("input.txt"))
    down = Downstream(note)
    note.name = note.variable = "note"
    down.name = down.variable = "down"
    execute([note, down])
    built.clear()
    execute([note, down])
    assert built == []

    (root / "input.txt").write_text("two")
    execute([note, down])
    assert built == ["note", "down"]

    built.clear()
    note.note = "b"
    execute([note, down])
    assert built == ["note"]


# (spec) Records
# (spec) Reusing a step
def test_failed_step_writes_no_record_and_a_changed_output_is_rebuilt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    state = {"fail": True}

    @dataclass(eq=False)
    class Note(File):
        def build(self, run: Run) -> Path:
            if state["fail"]:
                raise RuntimeError("nope")
            path = run.artifact(self, ".txt")
            path.write_text("body")
            return path

    note = Note()
    note.name = note.variable = "note"
    note.build_variables = frozenset({"note"})
    with pytest.raises(StepFailed, match="nope"):
        execute([note])
    record = root / "target" / "roadie" / "build.record.json"
    assert not record.exists()

    state["fail"] = False
    execute([note])
    assert record.is_file()
    payload = json.loads(record.read_text())
    payload["entries"]["gone"] = {"fingerprint": "x", "output": "y", "value": "z"}
    record.write_text(json.dumps(payload))
    produced = execute([note])
    assert "gone" not in record.read_text()
    produced.unlink()
    again = execute([note])
    assert again.read_text() == "body"
    again.write_text("edited")
    rebuilt = execute([note])
    assert rebuilt.read_text() == "body"


def _counted(name: str, built: list[str]) -> Step[str]:
    class Note(Step[str]):
        def build(self, run: Run) -> str:
            built.append(name)
            return name

    note = Note()
    note.name = note.variable = name
    note.build_variables = frozenset({name})
    return note


# (spec) Records
def test_record_file_keeps_a_version_and_reuses_its_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    built: list[str] = []
    execute([_counted("note", built)])
    record = json.loads((root / "target" / "roadie" / "build.record.json").read_text())
    assert record["version"] == 2
    assert set(record["entries"]) == {"note"}
    execute([_counted("note", built)])
    assert built == ["note"]


# (spec) Records
def test_record_of_another_version_is_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    built: list[str] = []
    note = _counted("note", built)
    execute([note])
    record = root / "target" / "roadie" / "build.record.json"
    payload = json.loads(record.read_text())
    payload["version"] = 1
    record.write_text(json.dumps(payload))
    capsys.readouterr()
    execute([note])
    assert built == ["note", "note"]
    assert "ignoring unreadable record" not in capsys.readouterr().out


# (spec) Records
def test_unreadable_record_is_ignored_and_the_step_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    built: list[str] = []
    note = _counted("note", built)
    execute([note])
    record = root / "target" / "roadie" / "build.record.json"
    record.write_text("not json")
    capsys.readouterr()
    execute([note])
    assert built == ["note", "note"]
    message = (
        f"ignoring unreadable record {record}: invalid JSON"
    )
    assert message in capsys.readouterr().out


# (spec) Records
# (spec) Command line
def test_unreadable_record_does_not_fail_a_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    write_build(root, "from support import Note\nitem = Note()\n")
    cli.run(file=root)
    record = root / "target" / "roadie" / "build.record.json"
    record.write_text("not json")
    capsys.readouterr()
    cli.run(file=root, dry_run=True)
    output = capsys.readouterr().out
    assert f"ignoring unreadable record {record}:" in output
    assert "item = Note()  # run" in output


# (spec) Records
def test_build_files_keep_separate_records_and_include_reuses_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    write_build(root / "services", EMITTER)
    write_build(root / "other", EMITTER)
    execute(load(root / "services").plan())
    execute(load(root / "other").plan())
    assert (root / "target" / "roadie" / "services" / "api.txt").is_file()
    assert (root / "target" / "roadie" / "other" / "api.txt").is_file()
    assert (root / "target" / "roadie" / "services" / "build.record.json").is_file()
    assert (root / "target" / "roadie" / "other" / "build.record.json").is_file()

    write_build(root / "module", EMITTER)
    write_build(root, 'module = include("module")\nresult = module.api\n')
    execute(load(root).plan("result"))
    ran = root / "module" / "ran.txt"
    assert ran.is_file()
    ran.unlink()
    execute(load(root / "module").plan())
    assert not ran.exists()
    assert (root / "target" / "roadie" / "module" / "api.txt").read_text() == "v1"


# (spec) Step kinds
def test_service_starts_only_when_a_consumer_must_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    events: list[str] = []

    class Program(Binary):
        def build(self, run: Run) -> Path:
            events.append("binary")
            path = run.artifact(self, "")
            path.write_text("exe")
            return path

    @dataclass(eq=False)
    class Note(File):
        label: Attribute[str] = "a"

        def build(self, run: Run) -> Path:
            events.append("note")
            path = run.artifact(self, ".txt")
            path.write_text(self.label)
            return path

    @dataclass(eq=False)
    class Server(Service):
        binary: Attribute[Binary]

        def build(self, run: Run) -> Stopped:
            events.append("server")
            assert run[self.binary].read_text() == "exe"
            return Stopped()

        def teardown(self, value: Stopped) -> None:
            events.append("stop")

    @dataclass(eq=False)
    class Between(File):
        def build(self, run: Run) -> Path:
            events.append("between")
            path = run.artifact(self, ".txt")
            path.write_text("between")
            return path

    @dataclass(eq=False)
    class Consumer(File):
        source: Attribute[File]
        server: Attribute[Service]

        def build(self, run: Run) -> Path:
            events.append("consumer")
            assert run[self.server].url == "http://127.0.0.1:9"
            path = run.artifact(self, ".out")
            path.write_text(run[self.source].read_text())
            return path

    binary, note, between = Program(), Note(), Between()
    server = Server(binary)
    consumer = Consumer(note, server)
    for step, name in (
        (binary, "binary"),
        (note, "note"),
        (server, "server"),
        (between, "between"),
        (consumer, "consumer"),
    ):
        step.name = step.variable = name
    plan = [binary, note, server, between, consumer]

    execute(plan)
    assert events == ["binary", "note", "between", "server", "consumer", "stop"]
    events.clear()
    capsys.readouterr()

    execute(plan)
    output = capsys.readouterr().out
    assert events == []
    assert "not started server: no step that takes it runs" in output
    assert "reused consumer" in output

    events.clear()
    note.label = "b"
    execute(plan)
    output = capsys.readouterr().out
    assert events == ["note", "server", "consumer", "stop"]
    assert "reused between" in output
    assert "not started" not in output


# (spec) Environment files
# (spec) Step values
def test_a_commands_own_environment_wins_over_file_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    isolate_repo(monkeypatch, tmp_path)
    monkeypatch.setenv("PORT", "process")
    monkeypatch.setenv("EXTRA", "process")
    first = tmp_path / "a.env"
    second = tmp_path / "b.env"
    first.write_text("PORT=a\nNAME=from-a\n")
    second.write_text("PORT=b\n")
    seen: list[dict[str, str]] = []

    class FakeProcess:
        def __init__(self, *_args: object, **kwargs: object) -> None:
            self.returncode = 0
            self.pid = 1
            self.stdout = None
            self.stderr = io.StringIO()
            environment = kwargs["env"]
            assert isinstance(environment, dict)
            seen.append(environment)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            return None

    def fake_start(command: object, **_kwargs: object) -> Stopped:
        seen.append(command._environment())  # type: ignore[attr-defined]
        return Stopped()

    monkeypatch.setattr("roadie.engine.process.subprocess.Popen", FakeProcess)
    monkeypatch.setattr("roadie.engine.process.Command.start", fake_start)

    class Server(Service):
        def build(self, run: Run) -> Stopped:
            return self._start_cmd(
                "serve",
                port=9,
                environment={"PORT": "step", "NAME": "step", "ONLY": "step"},
            )

    @dataclass(eq=False)
    class After(Step[None]):
        server: Attribute[Service]

        def build(self, run: Run) -> None:
            self._cmd("tool", environment={"PORT": "step", "NAME": "step", "ONLY": "step"})

    server = Server()
    execute([server, After(server)], env=(first, second))
    assert [item["PORT"] for item in seen] == ["step", "step"]
    assert [item["NAME"] for item in seen] == ["step", "step"]
    assert [item["ONLY"] for item in seen] == ["step", "step"]
    assert [item["EXTRA"] for item in seen] == ["process", "process"]

    seen.clear()
    execute([server, After(server)])
    assert seen[0]["PORT"] == "step"
    assert seen[0]["EXTRA"] == "process"


# (spec) Environment files
# (spec) Step fingerprints
def test_changed_env_file_reruns_a_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    env_file = root / "dev.env"
    env_file.write_text("MODE=one\n")
    built: list[str] = []

    @dataclass(eq=False)
    class Note(File):
        def build(self, run: Run) -> Path:
            built.append(run.env["MODE"])
            path = run.artifact(self, ".txt")
            path.write_text(run.env["MODE"])
            return path

    note = Note()
    note.name = note.variable = "note"
    execute([note], env=(env_file,))
    execute([note], env=(env_file,))
    assert built == ["one"]
    env_file.write_text("MODE=two\n")
    execute([note], env=(env_file,))
    assert built == ["one", "two"]


# (spec) Environment files
def test_a_run_keeps_environment_values_off_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    env_file = root / "dev.env"
    env_file.write_text("MODE=one\n")

    class Note(Step[str]):
        def build(self, run: Run) -> str:
            return run.env["MODE"]

    note = Note()
    before = dict(vars(note))
    assert execute([note], root=root, env=(env_file,)) == "one"
    assert vars(note) == before


# (spec) Environment files
# (spec) Step helpers
def test_each_run_sees_its_own_environment_in_values_and_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    first = root / "first.env"
    second = root / "second.env"
    first.write_text("MODE=first\n")
    second.write_text("MODE=second\n")

    class Probe(Step[tuple[str, str]]):
        def build(self, run: Run) -> tuple[str, str]:
            completed = Command(
                (
                    sys.executable,
                    "-c",
                    "import os; print(os.environ.get('MODE', 'missing'))",
                ),
                cwd=root,
                label="probe",
            ).run(capture_output=True)
            return run.env["MODE"], (completed.stdout or "").strip()

    probe = Probe()
    assert execute([probe], root=root, env=(first,)) == ("first", "first")
    assert execute([probe], root=root, env=(second,)) == ("second", "second")


# (spec) Step hooks
# (spec) Reusing a step
def test_recorded_values_restore_their_declared_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    built: list[str] = []

    class Pair(Step[tuple[int, int]]):
        def build(self, run: Run) -> tuple[int, int]:
            built.append("pair")
            return (1, 2)

    class Child(Pair):
        pass

    class Codes(Step[dict[int, str]]):
        def build(self, run: Run) -> dict[int, str]:
            built.append("codes")
            return {1: "a"}

    class Plain(Step):  # no concrete value type: JSON stays as decoded
        def build(self, run: Run) -> tuple[str, str]:
            built.append("plain")
            return ("a", "b")

    pair = Child()
    pair.name = pair.variable = "pair"
    codes = Codes()
    codes.name = codes.variable = "codes"
    plain = Plain()
    plain.name = plain.variable = "plain"

    assert execute([pair]) == (1, 2)
    restored = execute([pair])
    assert built == ["pair"]
    assert restored == (1, 2)
    assert type(restored) is tuple

    assert execute([codes]) == {1: "a"}
    restored_codes = execute([codes])
    assert built == ["pair", "codes"]
    assert restored_codes == {1: "a"}
    assert type(next(iter(restored_codes))) is int

    assert execute([plain]) == ("a", "b")
    restored_plain = execute([plain])
    assert built == ["pair", "codes", "plain"]
    assert restored_plain == ["a", "b"]

    record = json.loads((root / "target" / "roadie" / "build.record.json").read_text())
    assert record["entries"]["pair"]["value"] == [1, 2]
    assert record["entries"]["codes"]["value"] == {"1": "a"}
    assert record["entries"]["plain"]["value"] == ["a", "b"]


# (spec) Step hooks
# (spec) Reusing a step
def test_recorded_value_of_the_wrong_type_fails_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)

    class Pair(Step[tuple[int, int]]):
        def build(self, run: Run) -> tuple[int, int]:
            return (1, 2)

    pair = Pair()
    pair.name = pair.variable = "pair"
    execute([pair])
    record = root / "target" / "roadie" / "build.record.json"
    payload = json.loads(record.read_text())
    payload["entries"]["pair"]["value"] = "nope"
    record.write_text(json.dumps(payload))
    with pytest.raises(StepFailed, match="pair failed"):
        execute([pair])


# (spec) Environment files
def test_missing_env_file_stops_before_any_step(tmp_path: Path) -> None:
    missing = tmp_path / "nope.env"

    class Note(Step[None]):
        def build(self, run: Run) -> None:
            raise AssertionError("ran")

    note = Note()
    with pytest.raises(RoadieError, match="environment file does not exist:.*nope.env"):
        execute([note], env=(missing,))


# (spec) Environment files
def test_execute_reads_config_env_before_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROADIE_TEST_MODE", raising=False)
    monkeypatch.delenv("ROADIE_TEST_CONFIG", raising=False)
    config_env = tmp_path / "config.env"
    config_env.write_text("ROADIE_TEST_MODE=config\nROADIE_TEST_CONFIG=kept\n")
    env = tmp_path / "cli.env"
    env.write_text("ROADIE_TEST_MODE=cli\n")

    class Probe(Step[tuple[str, str]]):
        def build(self, run: Run) -> tuple[str, str]:
            return run.env["ROADIE_TEST_MODE"], run.env["ROADIE_TEST_CONFIG"]

    assert execute([Probe()], root=tmp_path, config_env=(config_env,), env=(env,)) == ("cli", "kept")


# (spec) Environment files
def test_partial_environment_installation_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROADIE_TEST_FIRST", raising=False)
    monkeypatch.delenv("ROADIE_TEST_INVALID", raising=False)
    env = tmp_path / "invalid.env"
    env.write_text("ROADIE_TEST_FIRST=added\nROADIE_TEST_INVALID=bad\x00value\n")

    with pytest.raises(ValueError, match="embedded null"):
        execute([Value("unused")], root=tmp_path, env=(env,))

    assert os.environ.get("ROADIE_TEST_FIRST") is None


# (spec) Environment files
def test_config_env_applies_before_cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_repo(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    write_build(
        tmp_path,
        "from pathlib import Path\n"
        "class Probe(Step[None]):\n"
        "    def build(self, run):\n"
        "        Path('seen.txt').write_text(run.env['MODE'] + ' ' + run.env['TOKEN'])\n"
        'config(env=["from-config.env"])\n'
        "probe = Probe()\n",
    )
    (tmp_path / "from-config.env").write_text("MODE=config\nTOKEN=from-config\n")
    cli_env = tmp_path / "cli.env"
    cli_env.write_text("MODE=cli\n")
    run_cli(["--env", str(cli_env), "-f", str(tmp_path)])
    assert (tmp_path / "seen.txt").read_text() == "cli from-config"


# (spec) Settings
# (spec) Environment files
def test_config_env_in_an_included_file_fails_while_it_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    write_build(
        root / "module",
        'config(env=["module.env"])\n'
        "class Probe(Step[str]):\n"
        "    def build(self, run):\n"
        "        return 'x'\n"
        "item = Probe()\n",
    )
    write_build(root, 'lib = include("module")\nresult = lib.item\n')
    with pytest.raises(RoadieError, match="config env works only in the root build file:"):
        load(root)


# (spec) Settings
# (spec) Environment files
# (spec) Step values
def test_root_env_reaches_a_step_of_an_included_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    (root / "root.env").write_text("MODE=root\n")
    write_build(
        root / "module",
        "class Probe(Step[str]):\n"
        "    def build(self, run):\n"
        "        return run.env['MODE']\n"
        "item = Probe()\n",
    )
    write_build(root, 'config(env=["root.env"])\nlib = include("module")\nresult = lib.item\n')
    graph = load(root)
    assert execute(graph.plan("result"), root=root, config_env=graph.env_paths) == "root"


# (spec) Settings
# (spec) Environment files
def test_a_second_root_config_env_replaces_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    write_build(
        root,
        'config(env=["a.env"])\n'
        "first = Check('true')\n"
        'config(env=["b.env"])\n'
        "second = Check('true')\n",
    )
    graph = load(root)
    assert graph.env_paths == ((root / "b.env").resolve(),)


# (spec) Environment files
# (spec) Step values
def test_run_env_holds_the_file_values_for_every_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    env_file = root / "dev.env"
    env_file.write_text("MODE=shared\nTOKEN=kept\n")
    seen: list[tuple[str, str]] = []

    class First(Step[str]):
        def build(self, run: Run) -> str:
            seen.append(("first", run.env["MODE"]))
            return run.env["MODE"]

    @dataclass(eq=False)
    class Second(Step[str]):
        first: Attribute[Step[str]]

        def build(self, run: Run) -> str:
            seen.append(("second", run.env["TOKEN"]))
            return run[self.first] + ":" + run.env["TOKEN"]

    first = First()
    second = Second(first)
    assert execute([first, second], root=root, env=(env_file,)) == "shared:kept"
    assert seen == [("first", "shared"), ("second", "kept")]


# (spec) Environment files
# (spec) Step fingerprints
def test_a_changed_root_env_value_reruns_an_included_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    (root / "root.env").write_text("MODE=one\n")
    write_build(
        root / "module",
        "class Probe(Step[str]):\n"
        "    def build(self, run):\n"
        "        return run.env['MODE']\n"
        "item = Probe()\n",
    )
    write_build(root, 'config(env=["root.env"])\nlib = include("module")\nresult = lib.item\n')
    graph = load(root)
    assert execute(graph.plan("result"), root=root, config_env=graph.env_paths) == "one"
    graph = load(root)
    assert execute(graph.plan("result"), root=root, config_env=graph.env_paths) == "one"
    (root / "root.env").write_text("MODE=two\n")
    graph = load(root)
    assert execute(graph.plan("result"), root=root, config_env=graph.env_paths) == "two"


# (spec) Environment files
# (spec) Step values
def test_the_process_environment_wins_over_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    monkeypatch.setenv("MODE", "process")
    monkeypatch.delenv("TOKEN", raising=False)
    env_file = root / "dev.env"
    env_file.write_text("MODE=file\nTOKEN=file\n")
    seen: dict[str, object] = {}

    class Probe(Step[None]):
        def build(self, run: Run) -> None:
            seen["in_run_env"] = "MODE" in run.env
            seen["python"] = os.environ.get("MODE")
            seen["token"] = os.environ.get("TOKEN")
            seen["run_token"] = run.env.get("TOKEN")

    execute([Probe()], root=root, env=(env_file,))
    assert seen == {
        "in_run_env": False,
        "python": "process",
        "token": "file",
        "run_token": "file",
    }
    assert "TOKEN" not in os.environ


# (spec) Environment files
# (spec) Step helpers
def test_programs_run_from_publish_report_and_serve_see_a_file_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    monkeypatch.delenv("MODE", raising=False)
    env_file = root / "dev.env"
    env_file.write_text("MODE=from-file\n")
    seen: dict[str, str] = {}
    program = "import os; print(os.environ.get('MODE', 'missing'))"

    class Probe(Step[str]):
        def build(self, run: Run) -> str:
            return "value"

        def publish(self, run: Run, value: str) -> str:
            seen["publish"] = (
                self._cmd(sys.executable, "-c", program, capture_output=True).stdout or ""
            ).strip()
            return value

        def report(self, run: Run, value: str) -> None:
            seen["report"] = (
                self._cmd(sys.executable, "-c", program, capture_output=True).stdout or ""
            ).strip()

        def serve(self, run: Run, value: str) -> None:
            seen["serve"] = (
                self._cmd(sys.executable, "-c", program, capture_output=True).stdout or ""
            ).strip()

    probe = Probe()
    probe.name = "probe"
    execute([probe], root=root, env=(env_file,))
    assert seen == {"publish": "from-file", "report": "from-file", "serve": "from-file"}
    assert "MODE" not in os.environ


# (spec) Step hooks
# (spec) Step values
def test_report_and_serve_receive_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    monkeypatch.delenv("MODE", raising=False)
    env_file = root / "dev.env"
    env_file.write_text("MODE=from-file\n")
    seen: dict[str, tuple[str, str]] = {}

    @dataclass(eq=False)
    class Consumer(Step[str]):
        source: Attribute[Step[str]]

        def build(self, run: Run) -> str:
            return run[self.source]

        def report(self, run: Run, value: str) -> None:
            seen["report"] = (run.env["MODE"], run[self.source])

        def serve(self, run: Run, value: str) -> None:
            seen["serve"] = (run.env["MODE"], run[self.source])

    source = Value("dependency")
    consumer = Consumer(source)
    execute([source, consumer], root=root, env=(env_file,))
    assert seen == {
        "report": ("from-file", "dependency"),
        "serve": ("from-file", "dependency"),
    }


# (spec) Environment files
@pytest.mark.parametrize("ending", ["success", "failure", "interrupt", "dry", "early"])
def test_os_environ_is_restored_however_a_run_ends(
    ending: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    monkeypatch.delenv("MODE", raising=False)
    env_file = root / "dev.env"
    env_file.write_text("MODE=from-file\n")
    before = dict(os.environ)

    class Probe(Step[None]):
        def build(self, run: Run) -> None:
            assert os.environ["MODE"] == "from-file"
            if ending == "failure":
                raise RuntimeError("broke")
            if ending == "interrupt":
                raise KeyboardInterrupt

    class Bad(Step[None]):
        marker: Attribute[object]

        def __init__(self) -> None:
            self.marker = object()

        def build(self, run: Run) -> None:
            raise AssertionError("fingerprinted, not built")

    if ending == "early":
        with pytest.raises(StepFailed) as error:
            execute([Bad()], root=root, env=(env_file,))
        assert str(error.value) == "Bad failed: Bad attribute marker must be a plain value, an input, or a step"
    elif ending == "failure":
        with pytest.raises(StepFailed, match="broke"):
            execute([Probe()], root=root, env=(env_file,))
    elif ending == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            execute([Probe()], root=root, env=(env_file,))
    elif ending == "dry":
        execute([Probe()], root=root, env=(env_file,), dry=True)
    else:
        execute([Probe()], root=root, env=(env_file,))
    assert dict(os.environ) == before


# (spec) Environment files
def test_a_key_a_step_deletes_does_not_fail_the_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    monkeypatch.delenv("MODE", raising=False)
    env_file = root / "dev.env"
    env_file.write_text("MODE=from-file\n")
    before = dict(os.environ)

    class Probe(Step[str]):
        def build(self, run: Run) -> str:
            del os.environ["MODE"]
            return "done"

    assert execute([Probe()], root=root, env=(env_file,)) == "done"
    assert dict(os.environ) == before


# (spec) Command line
@pytest.mark.parametrize("jobs", [1, 2])
def test_engine_refuses_restricted_targets_before_setup(tmp_path: Path, jobs: int) -> None:
    marker = tmp_path / "setup"

    class Setup(Step[None]):
        def build(self, run: Run) -> None:
            marker.touch()

    class Limited(Step[None]):
        once_per_run = True

        def build(self, run: Run) -> None:
            pytest.fail("restricted targets must be refused before building")

    setup, api, web = Setup(), Limited(), Limited()
    api.name, web.name = "api", "web"
    with pytest.raises(RoadieError) as error:
        execute([setup, api, web], root=tmp_path, targets=[api, web], leading=1, jobs=jobs)
    assert str(error.value) == "api and web can each be requested only once per run; request one of them"
    assert not marker.exists()
    assert not (tmp_path / "target").exists()


# (spec) Command line
@pytest.mark.parametrize("duplicate", [False, True])
def test_engine_accepts_one_restricted_target(tmp_path: Path, duplicate: bool) -> None:
    class Limited(Step[str]):
        once_per_run = True

        def build(self, run: Run) -> str:
            return "limited"

    limited, ordinary = Limited(), Value("ordinary")
    targets = [limited, limited] if duplicate else [ordinary, limited]
    assert execute([ordinary, limited], root=tmp_path, targets=targets) == "limited"
