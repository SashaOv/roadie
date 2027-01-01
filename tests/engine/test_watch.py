from dataclasses import dataclass
from os import stat_result
from pathlib import Path
from typing import Any, ClassVar

import pytest
from support import git_init

from roadie.build import Attribute, Env, Files, Step
from roadie.engine.errors import RoadieError
from roadie.engine.inputs import Input
from roadie.engine.run import Run
from roadie.engine.watch import FileChange, FileWatcher


class _CountedFiles(Files):
    listings: int = 0

    def declared_files(self, base_dir: Path) -> set[Path]:
        self.listings += 1
        return super().declared_files(base_dir)


@dataclass(eq=False)
class _Build(Step[None]):
    source: Attribute[Input]

    def build(self, run: Run) -> None:
        pass


@dataclass(eq=False)
class _Service(Step[None]):
    source: Attribute[Input]
    needs: Attribute[Step[None] | None] = None
    serves: ClassVar[bool] = True

    def build(self, run: Run) -> None:
        pass


@pytest.mark.parametrize("action", ["edit", "add", "delete", "directory", "replace"])
def test_file_watcher_reports_settled_changes(tmp_path: Path, action: str) -> None:
    git_init(tmp_path)
    source = tmp_path / "src"
    source.mkdir()
    changed = source / "first.txt"
    changed.write_text("initial")
    files = _CountedFiles("src")
    service = _Service(files)
    service.base_dir = tmp_path
    watch = FileWatcher([service])
    assert watch.poll() is None
    assert files.listings == 1

    match action:
        case "edit":
            changed.write_text("edit")
        case "add":
            changed = source / "new.txt"
            changed.write_text("new")
        case "delete":
            changed.unlink()
        case "directory":
            changed = source / "nested" / "new.txt"
            changed.parent.mkdir()
            changed.write_text("new")
        case "replace":
            staged = tmp_path / "staged"
            staged.write_text("initial")
            staged.replace(changed)
    assert watch.poll() is None
    assert files.listings == 2
    assert watch.poll() == FileChange((changed,), frozenset({id(service)}))
    assert watch.poll() is None
    assert files.listings == 2
    if action == "delete":
        changed.write_text("restored")
        assert watch.poll() is None
        assert watch.poll() == FileChange((changed,), frozenset({id(service)}))


def test_file_watcher_debounces_edits_and_filters_ignored_files(tmp_path: Path) -> None:
    git_init(tmp_path)
    (tmp_path / ".gitignore").write_text("*.ignore\n")
    watched = tmp_path / "source.txt"
    watched.write_text("start")
    service = _Service(Files("."))
    service.base_dir = tmp_path
    watch = FileWatcher([service])
    (tmp_path / "build.ignore").write_text("ignored")
    assert watch.poll() is None
    assert watch.poll() is None
    for length in (2, 4, 6):
        watched.write_text("x" * length)
        assert watch.poll() is None
    assert watch.poll() == FileChange((watched,), frozenset({id(service)}))
    assert watch.poll() is None


def test_file_watcher_stops_at_services_and_watches_loaded_python(tmp_path: Path) -> None:
    source, python_file = tmp_path / "source.txt", tmp_path / "build.py"
    source.write_text("old")
    python_file.write_text("old")
    build = _Build(Files("source.txt"))
    api = _Service(Env("PORT"), build)
    web = _Service(Env("PORT"), api)
    build.base_dir = api.base_dir = web.base_dir = tmp_path
    watch = FileWatcher([api, web], [python_file])
    source.write_text("changed source")
    assert watch.poll() is None
    assert watch.poll() == FileChange((source,), frozenset({id(api)}))
    python_file.write_text("changed build file")
    assert watch.poll() is None
    assert watch.poll() == FileChange((python_file,), frozenset())


def test_file_watcher_reports_a_failed_status_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.txt"
    source.write_text("old")
    service = _Service(Files(source))
    service.base_dir = tmp_path
    watch = FileWatcher([service])
    original = Path.stat

    def stat(path: Path, *args: Any, **kwargs: Any) -> stat_result:
        if path == source:
            raise PermissionError("cannot read status")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        with pytest.raises(RoadieError, match="cannot watch .*source.txt: cannot read status"):
            watch.poll()
    source.write_text("new value")
    assert watch.poll() is None
    assert watch.poll() == FileChange((source,), frozenset({id(service)}))
