"""List files in a source directory."""

import os
import subprocess
from pathlib import Path

from roadie.engine.errors import RoadieError


# (spec) Files input
def listed_files(directory: Path) -> list[Path]:
    """Files a directory stands for.

    In a git work tree, the files `git ls-files --cached --others
    --exclude-standard` lists under it. Otherwise every file under it.
    Symbolic links are not followed, so a link to a directory is not
    descended. An unreadable directory fails with `cannot read <path>:
    <reason>`.
    """
    location = git_directory(directory)
    if location is None:
        return walk_files(directory)
    root, relative = location
    spec = relative.as_posix()
    return _git_list(root, directory, spec)


def git_directory(directory: Path) -> tuple[Path, Path] | None:
    """Return a directory's Git work tree and its path within the tree."""
    root = _work_tree(directory)
    if root is None:
        return None
    relative = _relative_to_root(directory, root)
    if relative is None:
        return None
    return root, relative


def _work_tree(directory: Path) -> Path | None:
    probe = directory
    while True:
        try:
            completed = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=probe,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as error:
            if not _cwd_denied(error, probe):
                return None
            parent = probe.parent
            if parent == probe:
                return None
            probe = parent
            continue
        if completed.returncode != 0:
            return None
        return Path(completed.stdout.strip()).resolve()


def _cwd_denied(error: OSError, probe: Path) -> bool:
    filename = error.filename
    if filename is None:
        return False
    return Path(os.fspath(filename)) == Path(os.fspath(probe))


def _relative_to_root(directory: Path, root: Path) -> Path | None:
    for candidate in (directory, Path(os.path.abspath(directory))):
        try:
            return candidate.resolve().relative_to(root)
        except (OSError, ValueError):
            continue
    return None


def _git_list(root: Path, directory: Path, spec: str) -> list[Path]:
    try:
        completed = subprocess.run(
            [
                "git",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
                "--",
                spec,
            ],
            cwd=root,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise RoadieError(f"cannot read {directory}: {error.strerror or error}") from error
    text = completed.stderr.decode(errors="replace")
    warnings = [line for line in text.splitlines() if line.startswith("warning:")]
    if warnings:
        reason = "\n".join(warnings)
        raise RoadieError(f"cannot read {directory}: {reason}")
    if completed.returncode != 0:
        detail = text.strip()
        reason = detail or f"git exited with status {completed.returncode}"
        raise RoadieError(f"cannot read {directory}: {reason}")
    names = [item for item in completed.stdout.decode().split("\0") if item]
    return [root / name for name in names]


def walk_files(directory: Path) -> list[Path]:
    """Every file and symbolic link under `directory`.

    Symbolic links are not followed, so a link to a directory is not
    descended. A directory reached twice counts once, and empty directories
    do not count. An unreadable directory fails with `cannot read <path>:
    <reason>`.
    """
    files: list[Path] = []
    seen: set[Path] = set()

    def walk(current: Path) -> None:
        try:
            resolved = current.resolve()
        except OSError as error:
            raise RoadieError(f"cannot read {current}: {error}") from error
        if resolved in seen:
            return
        seen.add(resolved)
        try:
            children = list(current.iterdir())
        except OSError as error:
            raise RoadieError(f"cannot read {current}: {error}") from error
        for child in children:
            if child.is_symlink() or not child.is_dir():
                files.append(child)
            else:
                walk(child)

    walk(directory)
    return files
