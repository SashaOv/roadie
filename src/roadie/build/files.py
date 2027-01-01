"""See docs/spec.md, "Files input"."""

import os
import subprocess
from pathlib import Path

from roadie.build.path import content_digest, link_target
from roadie.engine.errors import RoadieError
from roadie.engine.files import git_directory, listed_files
from roadie.engine.inputs import Input, digest
from roadie.engine.root import project_root


# (spec) Files input
class Files(Input):
    def __init__(self, *paths: str | Path) -> None:
        self.paths = paths

    def __repr__(self) -> str:
        shown = ", ".join(
            repr(path if isinstance(path, str) else os.fspath(path)) for path in self.paths
        )
        return f"Files({shown})"

    def declared_files(self, base_dir: Path) -> set[Path]:
        declared: set[Path] = set()
        for raw in self.paths:
            path = _resolve(base_dir, raw)
            if path.is_symlink():
                declared.add(path)
            elif path.is_dir():
                _refuse_ignored_directory(raw, path)
                declared.update(listed_files(path))
            else:
                declared.add(path)
        return declared

    def fingerprint(self, base_dir: Path) -> str:
        try:
            root = project_root().resolve()
        except RoadieError:
            root = None
        entries = {
            _entry_key(path, root): _file_mark(path)
            for path in self.declared_files(base_dir)
        }
        return digest(entries)


def _entry_key(path: Path, root: Path | None) -> str:
    absolute = path if path.is_absolute() else path.absolute()
    if root is None:
        return str(absolute)
    try:
        relative = absolute.relative_to(root)
    except ValueError:
        return str(absolute)
    return relative.as_posix() if relative.parts else "."


def _file_mark(path: Path) -> str:
    if path.is_symlink():
        return link_target(path)
    if not path.is_file():
        return "missing"
    return content_digest(path)


def _resolve(base_dir: Path, raw: str | Path) -> Path:
    path = Path(raw)
    joined = path if path.is_absolute() else base_dir / path
    return Path(os.path.abspath(joined))


def _refuse_ignored_directory(raw: str | Path, directory: Path) -> None:
    location = git_directory(directory)
    if location is None:
        return
    root, relative = location
    if not relative.parts:
        return
    completed = subprocess.run(
        ["git", "check-ignore", "-q", "--", relative.as_posix()],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return
    shown = raw if isinstance(raw, str) else os.fspath(raw)
    raise RoadieError(
        f"Files({shown}): {shown} is ignored by git; take the step that builds it"
    )
