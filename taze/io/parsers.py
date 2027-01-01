"""Parse supported Python dependency file formats."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from taze.models import DepInfo
from taze.versioning import caret_range, is_bare_version, normalize_name, tilde_range


if TYPE_CHECKING:
    from pathlib import Path


def parse_dep_string(
    raw: str,
    *,
    line_number: int | None = None,
    source: str = "dependencies",
    toml_path: tuple[str | int, ...] = (),
    toml_section: str | None = None,
    toml_key: str | None = None,
    toml_value: str | None = None,
) -> DepInfo | None:
    """Parse a raw dependency string into a DepInfo, or None if it should be skipped."""
    raw = raw.strip()
    if not raw or raw.startswith(("#", "-")):
        return None
    raw = re.sub(r"\s+#.*$", "", raw).strip()
    if not raw:
        return None

    try:
        req = Requirement(raw)
    except InvalidRequirement:
        return None

    if req.url:
        return None
    # A manifest describes all target environments, not just the host
    # running taze. Preserve markers and inspect platform-specific entries.
    name = canonicalize_name(req.name)
    specs = list(req.specifier)
    current: str | None = None
    operator: str | None = None

    for op in ("===", "==", ">=", "~=", ">"):
        matches = [spec.version for spec in specs if spec.operator == op]
        if matches:
            try:
                current = max(matches, key=Version)
            except InvalidVersion:
                current = matches[0]
            operator = op
            break

    return DepInfo(
        raw=raw,
        name=name,
        current=current,
        operator=operator,
        line_number=line_number,
        source=source,
        toml_path=toml_path,
        toml_section=toml_section,
        toml_key=toml_key,
        toml_value=toml_value,
    )


class EntryMetadata(TypedDict, total=False):
    toml_path: tuple[str | int, ...]
    toml_section: str
    toml_key: str
    toml_value: str


def _array_entries(value: object, path: tuple[str, ...]) -> list[tuple[str, EntryMetadata]]:
    if not isinstance(value, list):
        return []
    return [(item, {"toml_path": (*path, index)}) for index, item in enumerate(value) if isinstance(item, str)]


def _poetry_requirement(name: str, value: object) -> tuple[str, str] | None:
    """Turn a simple Poetry constraint into a PEP 508 requirement."""
    if isinstance(value, dict):
        if any(key in value for key in ("git", "path", "url", "source", "python", "markers")):
            return None
        value = value.get("version")
    if not isinstance(value, str) or not value or value in {"*", "latest"}:
        return None
    constraint = value.strip()
    if constraint.startswith("^"):
        converted = caret_range(constraint[1:])
        if converted is None:
            return None
        constraint = converted
    elif constraint.startswith("~") and not constraint.startswith("~="):
        converted = tilde_range(constraint[1:])
        if converted is None:
            return None
        constraint = converted
    elif is_bare_version(constraint):
        constraint = f"=={constraint}"
    return f"{name}{constraint}", value


def parse_pyproject_entries(
    path: Path, *, data: dict[str, Any] | None = None
) -> dict[str, list[tuple[str, EntryMetadata]]]:
    """Return dependency groups with raw requirements and optional write metadata."""
    data = read_project_data(path) if data is None else data

    groups: dict[str, list[tuple[str, EntryMetadata]]] = {}
    project = data.get("project", {})
    if isinstance(project, dict):
        deps = _array_entries(project.get("dependencies"), ("project", "dependencies"))
        if deps:
            groups["dependencies"] = deps
        optional = project.get("optional-dependencies", {})
        if isinstance(optional, dict):
            for name, values in optional.items():
                deps = _array_entries(values, ("project", "optional-dependencies", str(name)))
                if isinstance(name, str) and deps:
                    groups[f"optional:{name}"] = deps

    dependency_groups = data.get("dependency-groups", {})
    if isinstance(dependency_groups, dict):
        for name, values in dependency_groups.items():
            deps = _array_entries(values, ("dependency-groups", str(name)))
            if isinstance(name, str) and deps:
                groups[f"group:{name}"] = deps

    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        return groups

    uv = tool.get("uv", {})
    if isinstance(uv, dict):
        for key, label in (
            ("dev-dependencies", "dev-dependencies"),
            ("constraint-dependencies", "constraints"),
            ("override-dependencies", "overrides"),
        ):
            deps = _array_entries(uv.get(key), ("tool", "uv", key))
            if deps:
                groups[label] = deps

    pdm_dev = tool.get("pdm", {}).get("dev-dependencies", {}) if isinstance(tool.get("pdm"), dict) else {}
    if isinstance(pdm_dev, dict):
        for name, values in pdm_dev.items():
            deps = _array_entries(values, ("tool", "pdm", "dev-dependencies", str(name)))
            if isinstance(name, str) and deps:
                groups[f"pdm:{name}"] = deps

    poetry = tool.get("poetry", {})
    if isinstance(poetry, dict):
        poetry_groups: list[tuple[str, object]] = [("poetry", poetry.get("dependencies", {}))]
        dev = poetry.get("dev-dependencies", {})
        poetry_groups.append(("poetry:dev", dev))
        named = poetry.get("group", {})
        if isinstance(named, dict):
            poetry_groups.extend(
                (
                    f"poetry:group:{name}" if name == "dev" and dev else f"poetry:{name}",
                    settings.get("dependencies", {}),
                )
                for name, settings in named.items()
                if isinstance(settings, dict)
            )
        for label, values in poetry_groups:
            if not isinstance(values, dict):
                continue
            entries: list[tuple[str, EntryMetadata]] = []
            for name, value in values.items():
                if not isinstance(name, str) or name == "python":
                    continue
                converted = _poetry_requirement(name, value)
                if converted:
                    raw, original = converted
                    entries.append(
                        (
                            raw,
                            {
                                "toml_path": (
                                    *_poetry_path(label, legacy_dev=bool(dev)),
                                    name,
                                    *(("version",) if isinstance(value, dict) else ()),
                                ),
                                "toml_section": ".".join(_poetry_path(label, legacy_dev=bool(dev))),
                                "toml_key": name,
                                "toml_value": original,
                            },
                        ),
                    )
            if entries:
                groups[label] = entries

    hatch = tool.get("hatch", {})
    envs = hatch.get("envs", {}) if isinstance(hatch, dict) else {}
    if isinstance(envs, dict):
        for name, settings in envs.items():
            if isinstance(name, str) and isinstance(settings, dict):
                deps = _array_entries(settings.get("dependencies"), ("tool", "hatch", "envs", name, "dependencies"))
                if deps:
                    groups[f"hatch:{name}"] = deps

    policy = source_policy(data)
    return (
        {
            label: [
                (raw, metadata)
                for raw, metadata in entries
                if (info := parse_dep_string(raw)) is None or policy.allows(info.name)
            ]
            for label, entries in groups.items()
        }
        if not policy.custom_registry
        else {}
    )


def _poetry_path(label: str, *, legacy_dev: bool) -> tuple[str, ...]:
    if label == "poetry":
        return ("tool", "poetry", "dependencies")
    if label == "poetry:dev" and legacy_dev:
        return ("tool", "poetry", "dev-dependencies")
    name = label.removeprefix("poetry:").removeprefix("group:")
    return ("tool", "poetry", "group", name, "dependencies")


@dataclass(frozen=True)
class SourcePolicy:
    excluded: frozenset[str] = frozenset()
    custom_registry: bool = False

    def allows(self, name: str) -> bool:
        return not self.custom_registry and name not in self.excluded


def _is_pypi(url: object) -> bool:
    return str(url).rstrip("/") in ("https://pypi.org/simple", "https://pypi.org")


def source_policy(data: Mapping[str, Any]) -> SourcePolicy:
    """Conservatively exclude declarations whose source is not public PyPI."""
    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        return SourcePolicy()
    uv = tool.get("uv", {})
    poetry = tool.get("poetry", {})
    pdm = tool.get("pdm", {})
    sources = uv.get("sources", {}) if isinstance(uv, dict) else {}
    excluded: set[str] = {canonicalize_name(name) for name in sources} if isinstance(sources, dict) else set()
    if isinstance(poetry, dict):
        excluded.update(_poetry_source_names(poetry))
    # Non-explicit indexes may serve any package; querying public PyPI
    # instead would be unsafe, even if PyPI remains a fallback.
    indexes = uv.get("index", []) if isinstance(uv, dict) else []
    custom = isinstance(indexes, list) and any(
        isinstance(index, dict) and not index.get("explicit") and not _is_pypi(index.get("url")) for index in indexes
    )
    if isinstance(uv, dict):
        for key in ("index-url", "default-index", "extra-index-url", "find-links", "no-index"):
            value = uv.get(key)
            if value and not _is_pypi(value):
                custom = True
    if isinstance(poetry, dict):
        custom |= any(
            isinstance(index, dict)
            and index.get("priority") != "explicit"
            and not (index.get("name", "").lower() == "pypi" or _is_pypi(index.get("url")))
            for index in poetry.get("source", [])
        )
    if isinstance(pdm, dict):
        custom |= any(isinstance(index, dict) and not _is_pypi(index.get("url")) for index in pdm.get("source", []))
    return SourcePolicy(frozenset(excluded), custom)


def _poetry_source_names(poetry: Mapping[str, Any]) -> set[str]:
    """Exclude explicitly sourced names even if also declared under PEP 621."""
    sections = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    groups = poetry.get("group", {})
    if isinstance(groups, dict):
        sections.extend(group.get("dependencies") for group in groups.values() if isinstance(group, dict))
    excluded: set[str] = set()
    for section in sections:
        if not isinstance(section, dict):
            continue
        for name, value in section.items():
            specs = value if isinstance(value, list) else [value]
            if any(
                isinstance(spec, dict) and any(key in spec for key in ("source", "git", "path", "url"))
                for spec in specs
            ):
                excluded.add(canonicalize_name(name))
    return excluded


def read_project_data(path: Path) -> dict[str, Any]:
    with path.open("rb") as file:
        return tomllib.load(file)


def parse_pyproject_deps(path: Path, *, data: dict[str, Any] | None = None) -> dict[str, list[DepInfo]]:
    """Return group_label → parsed dependencies from all recognised sections."""
    groups: dict[str, list[DepInfo]] = {}
    for label, entries in parse_pyproject_entries(path, data=data).items():
        groups[label] = [
            info
            for raw, metadata in entries
            if (
                info := parse_dep_string(
                    raw,
                    toml_path=metadata.get("toml_path", ()),
                    toml_section=metadata.get("toml_section"),
                    toml_key=metadata.get("toml_key"),
                    toml_value=metadata.get("toml_value"),
                )
            )
            is not None
        ]
    return groups


def parse_requirements(path: Path) -> list[DepInfo]:
    """Parse a ``requirements*.txt`` file, remembering each dependency's line number."""
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines:
        stripped = line.strip()
        if re.match(r"^--(?:no-index|find-links)(?:[=\s]|$)", stripped) or stripped.startswith("-f"):
            return []
        match = re.match(r"^(?:--(?:extra-)?index-url(?:[=\s]+)|-i(?:[=\s]*))(\S+)", stripped)
        if match and not _is_pypi(match.group(1)):
            return []
    return [
        info
        for line_number, line in enumerate(lines, 1)
        if (info := parse_dep_string(line, line_number=line_number)) is not None
    ]


def parse_project_name(path: Path, *, data: dict[str, Any] | None = None) -> str | None:
    """Return a normalised PEP 621 project name, when one is declared."""
    data = read_project_data(path) if data is None else data
    project = data.get("project", {})
    name = project.get("name") if isinstance(project, dict) else None
    if not isinstance(name, str) or not name:
        poetry = data.get("tool", {}).get("poetry", {})
        name = poetry.get("name") if isinstance(poetry, dict) else None
    if not isinstance(name, str) or not name:
        return None
    return canonicalize_name(name)


def parse_requires_python(path: Path, *, data: dict[str, Any] | None = None) -> str | None:
    """Return the project's ``requires-python`` specifier (PEP 621 or Poetry), if declared."""
    data = read_project_data(path) if data is None else data
    project = data.get("project", {})
    value = project.get("requires-python") if isinstance(project, dict) else None
    if not isinstance(value, str) or not value:
        tool = data.get("tool", {})
        poetry = tool.get("poetry", {}) if isinstance(tool, dict) else {}
        deps = poetry.get("dependencies", {}) if isinstance(poetry, dict) else {}
        value = deps.get("python") if isinstance(deps, dict) else None
        if isinstance(value, str) and value.startswith("^"):
            value = f">={value[1:]}"
    return value if isinstance(value, str) and value else None


def build_name_filter(pattern: str) -> re.Pattern[str] | None:
    """
    Build a compiled regex from a comma-separated list.

    Entries wrapped in /slashes/ are treated as raw regex patterns;
    plain names are matched literally (normalised to lowercase with hyphens).
    ``*`` is a small glob convenience supported by the upstream CLI.
    """
    parts = [p.strip() for p in pattern.split(",") if p.strip()]
    if not parts:
        return None
    alternatives: list[str] = []
    flags = 0
    for part in parts:
        if part.startswith("/") and "/" in part[1:]:
            end = part.rfind("/")
            suffix = part[end + 1 :]
            if re.fullmatch(r"[aiLmsux-]*", suffix):
                alternatives.append(f"(?=.*(?:{part[1:end]}))")
                if "i" in suffix:
                    flags |= re.IGNORECASE
                continue
        normalised = normalize_name(part)
        escaped = re.escape(normalised).replace(r"\*", ".*?")
        alternatives.append(f"(?=^{escaped}$)")
    return re.compile(r"^(?:" + "|".join(alternatives) + r").*$", flags)


def _selector_parts(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (str, list, tuple)):
        return []
    values = [value] if isinstance(value, str) else list(value)
    return [part.strip() for value in values if isinstance(value, str) for part in value.split(",") if part.strip()]


def parse_selectors(
    value: str | list[str] | tuple[str, ...] | None,
) -> tuple[re.Pattern[str] | None, list[tuple[re.Pattern[str], tuple[str, ...]]]]:
    """Split name filters from ``name@version`` selectors."""
    names: list[str] = []
    ranged: list[tuple[re.Pattern[str], tuple[str, ...]]] = []
    for selector in _selector_parts(value):
        if selector.startswith("/") and selector.endswith("/"):
            names.append(selector)
            continue
        at = selector.rfind("@")
        if at > 0:
            name, raw_ranges = selector[:at], selector[at + 1 :]
            pattern = build_name_filter(name)
            if pattern:
                ranged.append((pattern, tuple(item.strip() for item in raw_ranges.split("||") if item.strip())))
        else:
            names.append(selector)
    return build_name_filter(",".join(names)), ranged


def selector_ranges(
    name: str,
    selectors: list[tuple[re.Pattern[str], tuple[str, ...]]],
) -> tuple[str, ...]:
    """Return version selectors applying to a normalised package name."""
    return tuple(version for pattern, ranges in selectors if pattern.fullmatch(name) for version in ranges)
