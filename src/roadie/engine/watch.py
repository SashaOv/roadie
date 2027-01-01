"""Detect settled changes to the files a serving stack uses."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from roadie.engine.enforce import declared_files
from roadie.engine.errors import RoadieError
from roadie.engine.inputs import run_scope
from roadie.engine.parameters import current_step
from roadie.engine.step import Step

WATCH_INTERVAL = 0.5

type _Stamp = tuple[int, int, int] | None


@dataclass(frozen=True)
class FileChange:
    paths: tuple[Path, ...]
    services: frozenset[int]

    def describe(self, root: Path) -> str:
        first = self.paths[0]
        label = first.relative_to(root) if first.is_relative_to(root) else first
        more = f" and {len(self.paths) - 1} more" if len(self.paths) > 1 else ""
        return f"changed: {label}{more}"


@dataclass(frozen=True)
class _Snapshot:
    files: frozenset[Path]
    stamps: dict[Path, _Stamp]


@dataclass
class _Watch:
    step: Step[Any] | None
    services: frozenset[int]
    settled: _Snapshot
    latest: _Snapshot

    def refresh(self, stamps: dict[Path, _Stamp]) -> bool:
        observed = {path: _read_stamp(path, stamps) for path in self.latest.stamps}
        if observed == self.latest.stamps:
            return False
        if self.step is None:
            self.latest = _Snapshot(self.latest.files, observed)
        else:
            directories = {
                path for path, stamp in observed.items()
                if path not in self.latest.files and stamp is not None
            }
            try:
                self.latest = _snapshot(self.step, stamps, directories)
            except RoadieError:
                self.latest = _Snapshot(self.latest.files, observed)
                raise
        return True


class FileWatcher:
    _watches: list[_Watch]

    def __init__(
        self, services: Sequence[Step[Any]], python_files: Sequence[Path] = (),
        *, since_ns: int | None = None,
    ) -> None:
        """Watch from now on, and report files modified after `since_ns` at the first poll."""
        self._watches = []
        owners: dict[int, set[int]] = {}
        steps: dict[int, Step[Any]] = {}
        for service in services:
            seen: set[int] = set()
            pending = [service]
            while pending:
                step = pending.pop()
                key = id(step)
                if key in seen or (step.serves and step is not service):
                    continue
                seen.add(key)
                steps[key] = step
                owners.setdefault(key, set()).add(id(service))
                pending.extend(step.dependencies())
        stamps: dict[Path, _Stamp] = {}
        with run_scope():
            for key, step in steps.items():
                initial = _snapshot(step, stamps)
                if initial.files:
                    self._watches.append(_Watch(step, frozenset(owners[key]), initial, initial))
        self.add_fixed_files(python_files)
        if since_ns is not None:
            for watch in self._watches:
                watch.settled = _before(watch.settled, since_ns)

    def add_fixed_files(self, paths: Sequence[Path]) -> None:
        added = frozenset(paths).difference(self.files())
        if added:
            stamps: dict[Path, _Stamp] = {}
            initial = _Snapshot(added, {path: _read_stamp(path, stamps) for path in added})
            self._watches.append(_Watch(None, frozenset(), initial, initial))

    def files(self) -> tuple[Path, ...]:
        return tuple(sorted({path for watch in self._watches for path in watch.latest.files}))

    def poll(self) -> FileChange | None:
        """Return changed files after consecutive polls agree on their status."""
        stamps: dict[Path, _Stamp] = {}
        updating = False
        with run_scope():
            for watch in self._watches:
                updating |= watch.refresh(stamps)
        if updating:
            return None
        paths: set[Path] = set()
        services: set[int] = set()
        for watch in self._watches:
            changed = set(watch.latest.files ^ watch.settled.files)
            changed.update(
                path for path in watch.latest.files & watch.settled.files
                if watch.latest.stamps[path] != watch.settled.stamps[path]
            )
            if changed:
                paths.update(changed)
                services.update(watch.services)
            watch.settled = watch.latest
        return FileChange(tuple(sorted(paths)), frozenset(services)) if paths else None


def _before(snapshot: _Snapshot, since_ns: int) -> _Snapshot:
    """Forget the status of files modified after `since_ns`, so they count as changed."""
    return _Snapshot(snapshot.files, {
        path: None if path in snapshot.files and stamp is not None and stamp[1] > since_ns else stamp
        for path, stamp in snapshot.stamps.items()
    })


def _snapshot(
    step: Step[Any], stamps: dict[Path, _Stamp], directories: set[Path] | None = None,
) -> _Snapshot:
    with current_step(step):
        files = frozenset(declared_files(step))
    directories = set() if directories is None else directories
    if files:
        directories.add(step.base_dir)
    for path in files:
        for parent in path.parents:
            directories.add(parent)
            if parent == step.base_dir or not parent.is_relative_to(step.base_dir):
                break
    return _Snapshot(files, {path: _read_stamp(path, stamps) for path in files | directories})


def _read_stamp(path: Path, cache: dict[Path, _Stamp]) -> _Stamp:
    if path not in cache:
        try:
            status = path.stat(follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            cache[path] = None
        except OSError as error:
            raise RoadieError(f"cannot watch {path}: {error.strerror or error}") from error
        else:
            cache[path] = status.st_size, status.st_mtime_ns, status.st_ino
    return cache[path]
