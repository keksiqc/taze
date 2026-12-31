"""Build a validated, format-independent update plan."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from taze.io.actions import is_action_file, plan_action_updates
from taze.io.edits import FileEdit, replace_bytes
from taze.io.writers import plan_pyproject_updates, plan_requirements_updates
from taze.models import DependencyDeclaration, DepInfo


@dataclass(frozen=True)
class UpdatePlan:
    edits: tuple[FileEdit, ...] = ()

    @property
    def count(self) -> int:
        return sum(edit.count for edit in self.edits)

    @property
    def python_files(self) -> tuple[Path, ...]:
        return tuple(edit.path for edit in self.edits if not is_action_file(edit.path))

    @property
    def targets(self) -> dict[str, dict[DependencyDeclaration, str]]:
        return {str(edit.path): {change.declaration: change.target for change in edit.changes} for edit in self.edits}

    def for_write(self, *, write: bool, pin_actions: bool) -> UpdatePlan:
        return UpdatePlan(tuple(edit for edit in self.edits if write or (pin_actions and is_action_file(edit.path))))

    def apply(self) -> None:
        # Validate all inputs before the first write. Each file is replaced
        # atomically; roll back completed edits on an ordinary write failure.
        for edit in self.edits:
            edit.validate()
        applied: list[FileEdit] = []
        try:
            for edit in self.edits:
                edit.apply()
                applied.append(edit)
        except (OSError, ValueError) as error:
            recovery_errors: list[str] = []
            for edit in reversed(applied):
                try:
                    if edit.path.read_bytes() != edit.after:
                        raise ValueError("file changed after applying; not overwriting")
                    replace_bytes(edit.path, edit.before)
                except (OSError, ValueError) as recovery_error:
                    recovery_errors.append(f"{edit.path}: {recovery_error}")
            if recovery_errors:
                raise ValueError(f"{error}; rollback incomplete: {'; '.join(recovery_errors)}") from error
            raise


def plan_updates(
    resolved: dict[Path, dict[str, list[DepInfo]]],
    *,
    mode: str,
    action_style: str,
    pin_actions: bool,
    originals: dict[Path, bytes] | None = None,
) -> UpdatePlan:
    edits: list[FileEdit] = []
    for path, groups in resolved.items():
        infos = [info for group in groups.values() for info in group]
        if not any(info.is_outdated or (pin_actions and info.source == "github-actions") for info in infos):
            continue
        if is_action_file(path):
            edit = plan_action_updates(path, infos, mode=mode, style=action_style, pin_unchanged=pin_actions)
        elif path.name == "pyproject.toml":
            edit = plan_pyproject_updates(path, groups, mode=mode)
        else:
            edit = plan_requirements_updates(path, infos, mode=mode)
        if originals is not None and edit.before != originals.get(path):
            raise ValueError(f"{path}: changed since dependency discovery")
        if edit.count:
            edits.append(edit)
    return UpdatePlan(tuple(edits))
