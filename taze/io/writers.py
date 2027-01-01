"""Plan dependency updates while preserving source formatting."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import tomlkit
from packaging.requirements import InvalidRequirement, Requirement
from tomlkit.items import String

from taze.io.edits import Change, FileEdit
from taze.io.parsers import _poetry_requirement, parse_pyproject_entries
from taze.models import DepInfo
from taze.versioning import is_bare_version


def plan_pyproject_updates(path: Path, all_infos: dict[str, list[DepInfo]], *, mode: str = "major") -> FileEdit:
    """Replace only the parsed location, keeping the original TOML trivia."""
    before = path.read_bytes()
    document = tomlkit.parse(before.decode("utf-8"))
    changes: list[Change] = []
    entries = parse_pyproject_entries(path)
    for label, infos in all_infos.items():
        for info in infos:
            if not info.is_outdated or not info.is_shown(mode) or not info.latest:
                continue
            location = info.toml_path
            if not location:
                # Callers constructing DepInfo manually have no source index.
                # Only accept an unambiguous match in the declared group.
                matches = [metadata.get("toml_path", ()) for raw, metadata in entries.get(label, []) if raw == info.raw]
                if len(matches) != 1:
                    continue
                location = matches[0]
            if not location:
                continue
            parent: Any = document
            try:
                for key in location[:-1]:
                    parent = parent[key]
                key = location[-1]
                old = parent[key]
            except (IndexError, KeyError, TypeError):
                continue
            expected = info.toml_value if info.toml_value is not None else info.raw
            if not isinstance(old, String) or str(old) != expected:
                continue
            updated = _updated_toml_value(info) if info.toml_value is not None else info.updated_raw()
            if updated == expected:
                continue
            # Use the original string type (literal/basic, single/multiline).
            replacement = String.from_raw(updated, type_=old.type)
            parent[key] = replacement
            changes.append(Change(info.declaration, updated))
    after = tomlkit.dumps(document).encode("utf-8") if changes else before
    if changes:
        tomllib.loads(after.decode("utf-8"))
    return FileEdit(path, before, after, tuple(changes))


def write_pyproject_updates(path: Path, all_infos: dict[str, list[DepInfo]], *, mode: str = "major") -> int:
    edit = plan_pyproject_updates(path, all_infos, mode=mode)
    edit.apply()
    return edit.count


def _updated_toml_value(info: DepInfo) -> str:
    """Retain Poetry's constraint syntax and verify it admits the selected version."""
    original = info.toml_value or ""
    if not info.latest:
        return original
    prefix = original[:1] if original[:1] in "^~" and not original.startswith("~=") else ""
    parts = info.latest.split(".")
    count = len(re.findall(r"\d+", original))
    if prefix:
        candidate = prefix + ".".join(parts[: max(1, min(count, len(parts)))])
    elif is_bare_version(original):
        # A plain Poetry version is an exact pin, so do not truncate.
        candidate = info.latest
    else:
        updated = info.updated_raw()
        if updated == info.raw:
            return original
        candidate = updated[len(info.toml_key or info.name) :].lstrip()
    converted = _poetry_requirement(info.toml_key or info.name, candidate)
    if not converted:
        return original
    try:
        if Requirement(converted[0]).specifier.contains(info.latest, prereleases=True):
            return candidate
    except InvalidRequirement:
        pass
    return original


def plan_requirements_updates(path: Path, infos: list[DepInfo], *, mode: str = "major") -> FileEdit:
    before = path.read_bytes()
    lines = before.decode("utf-8").splitlines(keepends=True)
    changes: list[Change] = []
    for info in infos:
        if not info.is_outdated or not info.is_shown(mode) or info.line_number is None:
            continue
        new_raw = info.updated_raw()
        if new_raw == info.raw:
            continue
        idx = info.line_number - 1
        if not 0 <= idx < len(lines):
            continue
        old_line = lines[idx]
        body = old_line.rstrip("\n\r")
        prefix = body[: len(body) - len(body.lstrip())]
        tail = re.search(r"(\s+#.*)$", body)
        comment = tail.group(1) if tail else ""
        old_raw = body[len(prefix) : tail.start() if tail else len(body)].rstrip()
        if old_raw != info.raw:
            continue
        ending = old_line[len(body) :]
        lines[idx] = prefix + new_raw + comment + ending
        changes.append(Change(info.declaration, new_raw))
    return FileEdit(path, before, "".join(lines).encode("utf-8"), tuple(changes))


def write_requirements_updates(path: Path, infos: list[DepInfo], *, mode: str = "major") -> int:
    edit = plan_requirements_updates(path, infos, mode=mode)
    edit.apply()
    return edit.count
