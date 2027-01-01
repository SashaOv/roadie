"""The Python files a run loaded, and whether they have changed since."""

import hashlib
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from roadie.engine.errors import RoadieError


class SourcesChanged(RoadieError):
    pass


@dataclass(frozen=True)
class LoadedSources:
    digests: Mapping[Path, str]

    @classmethod
    def capture(cls, build_files: Mapping[Path, str]) -> "LoadedSources":
        """Add every imported module to the build files, hashed as they were loaded."""
        digests = dict(build_files)
        for module in list(sys.modules.values()):
            file = getattr(module, "__file__", None)
            if isinstance(file, str) and file.endswith(".py") and Path(file).is_file():
                path = Path(file).resolve()
                if path not in digests:
                    digests[path] = source_digest(path)
        return cls(digests)

    def changed(self) -> list[Path]:
        return [
            path for path, digest in self.digests.items()
            if not path.is_file() or source_digest(path) != digest
        ]

    def check(self, root: Path) -> None:
        changed = self.changed()
        if changed:
            names = ", ".join(
                str(path.relative_to(root) if path.is_relative_to(root) else path)
                for path in changed
            )
            raise SourcesChanged(names)


def source_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise RoadieError(f"cannot read {path}: {error.strerror}") from error
