"""Select external install commands for Python projects."""

from __future__ import annotations

import fnmatch
import posixpath
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path


def install_command(project_dir: Path) -> list[str]:
    """Return the lockfile-aware install command for a project directory."""
    if (project_dir / "uv.lock").is_file():
        return ["uv", "sync"]
    if (project_dir / "poetry.lock").is_file() or _uses_tool(project_dir, "poetry"):
        return ["poetry", "install"]
    if (project_dir / "pdm.lock").is_file() or _uses_tool(project_dir, "pdm"):
        return ["pdm", "install"]
    if (project_dir / "pixi.lock").is_file() or (project_dir / "pixi.toml").is_file():
        return ["pixi", "install"]
    if not (project_dir / "pyproject.toml").is_file():
        requirement = project_dir / "requirements.txt"
        if not requirement.is_file():
            requirement = next(iter(sorted(project_dir.glob("requirements*.txt"))), None)
        if requirement:
            return ["uv", "pip", "install", "-r", requirement.name]
    return ["uv", "sync"]


def _uses_tool(project_dir: Path, tool: str) -> bool:
    pyproject = project_dir / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        with pyproject.open("rb") as f:
            data = tomllib.load(f)
        tools = data.get("tool", {})
        return isinstance(tools, dict) and tool in tools
    except (OSError, tomllib.TOMLDecodeError, TypeError):
        return False


def _workspace_pattern_matches(relative: str, pattern: str) -> bool:
    """Match normalized uv globs; only a whole ** segment crosses directories."""
    parts = relative.split("/")
    patterns = posixpath.normpath(pattern).split("/")

    @cache
    def matches(path_index: int, pattern_index: int) -> bool:
        if pattern_index == len(patterns):
            return path_index == len(parts)
        segment = patterns[pattern_index]
        if segment == "**":
            return matches(path_index, pattern_index + 1) or (
                path_index < len(parts) and matches(path_index + 1, pattern_index)
            )
        return (
            path_index < len(parts)
            and fnmatch.fnmatchcase(parts[path_index], segment)
            and matches(path_index + 1, pattern_index + 1)
        )

    return matches(0, 0)


def _workspace_root(directory: Path, root: Path) -> Path:
    """Use the enclosing declared uv workspace for its members, not every ancestor."""
    for parent in (directory, *directory.parents):
        if not parent.is_relative_to(root):
            break
        try:
            data = tomllib.loads((parent / "pyproject.toml").read_text(encoding="utf-8"))
            workspace = data.get("tool", {}).get("uv", {}).get("workspace", {})
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(workspace, dict) or not workspace:
            continue
        rel = directory.relative_to(parent).as_posix()
        if parent == directory or (
            any(_workspace_pattern_matches(rel, pattern) for pattern in workspace.get("members", []))
            and not any(_workspace_pattern_matches(rel, pattern) for pattern in workspace.get("exclude", []))
        ):
            return parent
    return directory


@dataclass(frozen=True)
class InstallationPlan:
    commands: tuple[tuple[Path, list[str]], ...]
    unhandled_requirements: tuple[Path, ...]


def _has_project_metadata(directory: Path) -> bool:
    return any(
        (directory / name).is_file()
        for name in ("pyproject.toml", "uv.lock", "poetry.lock", "pdm.lock", "pixi.lock", "pixi.toml")
    )


def plan_installation(paths: tuple[Path, ...], root: Path) -> InstallationPlan:
    """Plan installs from changed files, without silently consuming arbitrary requirements."""
    projects: dict[Path, list[Path]] = {}
    for path in paths:
        directory = next(
            (parent for parent in path.parents if parent.is_relative_to(root) and _has_project_metadata(parent)),
            path.parent,
        )
        directory = _workspace_root(directory, root)
        projects.setdefault(directory, []).append(path)
    commands: list[tuple[Path, list[str]]] = []
    unhandled: list[Path] = []
    for directory, files in projects.items():
        requirements = [path for path in files if path.name.startswith("requirements")]
        if not _has_project_metadata(directory):
            if requirements:
                commands.append(
                    (
                        directory,
                        [
                            "uv",
                            "pip",
                            "install",
                            *(arg for path in requirements for arg in ("-r", str(path.relative_to(directory)))),
                        ],
                    )
                )
            continue

        # A locked project installer need not consume a separate requirements
        # file. Never inject it into the managed environment via uv pip.
        unhandled.extend(requirements)
        manifests = [path for path in files if path.name == "pyproject.toml"]
        if manifests or any(path.parent == directory for path in requirements):
            command = install_command(directory)
            if command == ["uv", "sync"] and any(path.parent != directory for path in manifests):
                command.append("--all-packages")
            commands.append((directory, command))
    return InstallationPlan(tuple(commands), tuple(unhandled))
