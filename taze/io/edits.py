"""Prepare and commit source edits without changing unrelated bytes."""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from taze.models import DependencyDeclaration


@dataclass(frozen=True)
class Change:
    declaration: DependencyDeclaration
    target: str


@dataclass(frozen=True)
class FileEdit:
    path: Path
    before: bytes
    after: bytes
    changes: tuple[Change, ...]

    @property
    def count(self) -> int:
        return len(self.changes)

    def validate(self) -> None:
        if self.path.is_symlink() or self.path.read_bytes() != self.before:
            raise ValueError(f"{self.path}: changed since the update was planned or is a symlink")

    def apply(self) -> None:
        if not self.count or self.before == self.after:
            return
        self.validate()
        replace_bytes(self.path, self.after)


def replace_bytes(path: Path, content: bytes) -> None:
    """Replace a regular file atomically, retaining its permission bits."""
    mode = stat.S_IMODE(path.stat().st_mode)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
        temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
