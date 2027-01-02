"""Resolve package versions from PyPI."""

from __future__ import annotations

import gzip
import re
import sys
import time
import urllib.parse
import urllib.request
import zlib
from collections.abc import MutableMapping
from datetime import UTC, date, datetime
from typing import Any, NamedTuple
from urllib.error import URLError

import msgspec
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from taze import __version__
from taze.io.cache import get_metadata
from taze.registries.http import retry_delay
from taze.versioning import caret_range, tilde_range


_USER_AGENT = f"taze/{__version__} (https://github.com/keksiqc/taze)"


class _PypiFile(msgspec.Struct):
    """The subset of a PyPI release file we read, decoded straight off the wire."""

    requires_python: str | None = None
    upload_time: str | None = None
    upload_time_iso_8601: str | None = None
    yanked: bool | None = None


class _PypiInfo(msgspec.Struct):
    version: str | None = None
    requires_python: str | None = None


class _PypiResponse(msgspec.Struct):
    """Schema for PyPI's ``/pypi/<name>/json`` response (untrusted, network-sourced)."""

    info: _PypiInfo = msgspec.field(default_factory=_PypiInfo)
    releases: dict[str, list[_PypiFile] | None] = msgspec.field(default_factory=dict)


class PypiResolution(NamedTuple):
    """Outcome of one PyPI lookup. ``latest`` is ``None`` when the request failed."""

    latest: str | None
    release_date: str | None
    current_release_date: str | None


def fetch_pypi_info(
    package: str,
    *,
    pre: bool = False,
    current_version: str | None = None,
    specifier: SpecifierSet | None = None,
    mode: str = "major",
    maturity_period: int = 0,
    exclude_ranges: tuple[str, ...] = (),
    include_ranges: tuple[str, ...] = (),
    maturity_exclude_ranges: tuple[str, ...] = (),
    timeout: float = 10.0,
    retries: int = 2,
    cache: MutableMapping[str, dict] | None = None,
    force: bool = False,
    python_version: Version | None = None,
) -> PypiResolution:
    """
    Return the best version for ``package`` along with release dates.

    ``python_version`` is the interpreter the *project* targets (its
    ``requires-python`` lower bound). Releases whose ``requires_python``
    excludes it are skipped. Defaults to the interpreter running taze.

    ``cache`` is deliberately an optional raw-response mapping: callers that
    need a persistent cache can load/save it around a scan, while direct use
    remains deterministic and easy to test.
    """
    package = canonicalize_name(package)
    data = get_metadata(
        cache, package, lambda: _request(package, timeout=timeout, retries=max(0, retries)), force=force
    )

    if not isinstance(data, dict):
        return PypiResolution(None, None, None)

    info = data.get("info", {})
    releases = data.get("releases", {})
    if not isinstance(info, dict) or not isinstance(releases, dict):
        return PypiResolution(None, None, None)

    info_version = info.get("version", "") if isinstance(info.get("version", ""), str) else ""
    current_date = _upload_date(releases, current_version) if current_version else None
    excluded = normalise_version_ranges(exclude_ranges)
    included = normalise_version_ranges(include_ranges)
    maturity_excluded = normalise_version_ranges(maturity_exclude_ranges)
    current = _as_version(current_version)
    python = python_version or _running_python()

    best: Version | None = None
    best_key: str | None = None
    for version_string, files in releases.items():
        if not isinstance(version_string, str) or not isinstance(files, list) or not files:
            continue
        try:
            version = Version(version_string)
        except InvalidVersion:
            continue
        if not pre and (version.is_prerelease or version.is_devrelease):
            continue
        eligible_files = [
            file
            for file in files
            if isinstance(file, dict)
            and not file.get("yanked")
            and _python_requirement_compatible(
                file.get("requires_python")
                or (info.get("requires_python") if version_string == info_version else None),
                python,
            )
        ]
        if not eligible_files:
            continue
        if included and not _version_in_ranges(version, included):
            continue
        if excluded and _version_in_ranges(version, excluded):
            continue
        if (
            maturity_period
            and not _version_in_ranges(version, maturity_excluded)
            and not _is_mature(eligible_files, maturity_period)
        ):
            continue
        if specifier and not specifier.contains(version, prereleases=pre):
            continue
        if current and (version <= current or not _within_mode(version, current, mode)):
            continue
        if best is None or version > best:
            best = version
            best_key = version_string

    if best is None:
        return PypiResolution(current_version, current_date, current_date if current_version else None)
    best_string = str(best)
    return PypiResolution(best_string, _upload_date(releases, best_key), current_date)


def _request(package: str, *, timeout: float, retries: int) -> dict | None:
    encoded = urllib.parse.quote(package, safe="")
    url = f"https://pypi.org/pypi/{encoded}/json"
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "gzip"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                    body = gzip.decompress(body)
                parsed = msgspec.json.decode(body, type=_PypiResponse, strict=False)
            return _slim(parsed)
        except (
            URLError,
            OSError,
            EOFError,
            ValueError,
            zlib.error,
            msgspec.DecodeError,
            msgspec.ValidationError,
        ) as error:
            delay = retry_delay(error, attempt)
            if delay is None or attempt >= retries:
                return None
            time.sleep(delay)
    return None


def _slim(data: _PypiResponse) -> dict:
    """Drop the per-file hashes/URLs/sizes PyPI's JSON API includes but we never read.

    A full response can run into the megabytes per package (every hash digest,
    download URL, and filename for every file of every release ever
    published), which slows down both persisting and re-parsing the local
    cache. Keeping only the fields ``fetch_pypi_info`` actually consumes cuts
    that down by roughly an order of magnitude.
    """
    slim_releases: dict[str, list[dict]] = {
        version: [
            {
                "requires_python": file.requires_python,
                "upload_time": file.upload_time or file.upload_time_iso_8601,
                "yanked": bool(file.yanked),
            }
            for file in files
        ]
        for version, files in data.releases.items()
        if files
    }
    return {
        "info": {"version": data.info.version, "requires_python": data.info.requires_python},
        "releases": slim_releases,
    }


def normalise_version_ranges(ranges: tuple[str, ...] | list[str]) -> tuple[SpecifierSet, ...]:
    """Convert upstream-style selectors such as ``7`` and ``^2`` to PEP 440."""
    result: list[SpecifierSet] = []
    for raw in ranges:
        for value in raw.split("||"):
            value = value.strip()
            if not value:
                continue
            converted = _normalise_range(value)
            if converted is None:
                continue
            try:
                result.append(SpecifierSet(converted))
            except InvalidSpecifier:
                continue
    return tuple(result)


def _normalise_range(value: str) -> str | None:
    value = value.strip()
    if value.startswith("^"):
        return caret_range(value[1:])
    if value.startswith("~") and not value.startswith("~="):
        return tilde_range(value[1:])
    if re.fullmatch(r"v?\d+(?:\.\d+){0,2}", value):
        parts = value.lstrip("v").split(".")
        if len(parts) == 1:
            return f">={value.lstrip('v')},<{int(parts[0]) + 1}"
        if len(parts) == 2:
            return f">={value.lstrip('v')},<{parts[0]}.{int(parts[1]) + 1}"
        return f"=={value.lstrip('v')}"
    return value


def _version_in_ranges(version: Version, ranges: tuple[SpecifierSet, ...]) -> bool:
    return any(specifier.contains(version, prereleases=True) for specifier in ranges)


def _running_python() -> Version:
    return Version(".".join(str(part) for part in sys.version_info[:3]))


def minimum_python(requirement: str | None) -> Version | None:
    """Return the lowest Python a ``requires-python`` specifier admits, if it states one.

    Only lower-bound style operators are considered: ``>=3.10``, ``~=3.10``,
    ``==3.10.*``, ``>3.9``. A bare upper bound such as ``<4`` gives ``None``.
    """
    if not requirement:
        return None
    try:
        specifiers = SpecifierSet(requirement)
    except InvalidSpecifier:
        return None
    candidates: list[Version] = []
    for spec in specifiers:
        if spec.operator not in (">=", ">", "~=", "==", "==="):
            continue
        try:
            candidate = Version(spec.version.rstrip("*").rstrip("."))
            if spec.operator == ">":
                if candidate.is_prerelease or candidate.is_devrelease:
                    # The final release of a prerelease boundary is already
                    # admitted (e.g. >3.12.0rc1 includes 3.12.0).
                    candidate = Version(candidate.base_version)
                else:
                    candidate = Version(f"{candidate.major}.{candidate.minor}.{candidate.micro + 1}")
            candidates.append(candidate)
        except InvalidVersion:
            continue
    return max(candidates, default=None)


def conditional_python_target(
    raw: str, project_floor: Version | None, project_requirement: str | None = None
) -> tuple[bool, Version | None]:
    """Return a safe lower-bound target for a Python-version marker.

    Non-Python markers do not restrict the scan to the current platform.
    For ambiguous disjunctions or predicates without an established lower
    bound, skip rather than guess using the host Python.
    """
    try:
        marker = Requirement(raw).marker
    except InvalidRequirement:
        return False, None
    if marker is None:
        return True, project_floor

    # Packaging exposes evaluation but not public marker-tree traversal.
    # Inspect only the known PEP 508 tree shape, failing closed on anything
    # unsupported; never evaluate the non-Python atoms against this machine.
    atoms: list[tuple[str, str, str]] = []
    disjunction = False

    def collect(node: Any) -> None:
        nonlocal disjunction
        if isinstance(node, list):
            for item in node:
                collect(item)
        elif isinstance(node, tuple) and len(node) == 3:
            lhs, op, rhs = node
            if lhs.value in ("python_version", "python_full_version") and type(lhs).__name__ == "Variable":
                atoms.append((lhs.value, op.value, rhs.value))
            elif rhs.value in ("python_version", "python_full_version") and type(rhs).__name__ == "Variable":
                reversed_op = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!=", "===": "==="}.get(
                    op.value, ""
                )
                atoms.append((rhs.value, reversed_op, lhs.value))
        elif node == "or":
            disjunction = True
        elif node != "and":
            raise ValueError("Unknown marker expression")

    try:
        collect(marker._markers)
    except (AttributeError, TypeError, ValueError):
        return False, None
    if not atoms:
        return True, project_floor
    if disjunction:
        return False, None

    floors = [project_floor] if project_floor is not None else []
    predicates: list[tuple[str, SpecifierSet]] = []
    try:
        for variable, operator, value in atoms:
            if operator not in {">", ">=", "<", "<=", "==", "!=", "~=", "==="}:
                return False, None
            bound = Version(value)
            if variable == "python_version":
                # python_version is the major.minor pair, not a patch version.
                if not re.fullmatch(r"\d+\.\d+", value) or operator in {"~=", "==="}:
                    return False, None
                if operator == ">":
                    floors.append(Version(f"{bound.major}.{bound.minor + 1}"))
                elif operator in {">=", "=="}:
                    floors.append(bound)
            elif operator in {">", ">=", "==", "~=", "==="}:
                candidate = minimum_python(f"{operator}{value}")
                if candidate is None:
                    return False, None
                floors.append(candidate)
            predicates.append((variable, SpecifierSet(f"{operator}{value}")))
        if not floors:
            return False, None
        target = max(floors)
        if project_requirement and not SpecifierSet(project_requirement).contains(target, prereleases=True):
            return False, None
        for variable, predicate in predicates:
            value = Version(f"{target.major}.{target.minor}") if variable == "python_version" else target
            if not predicate.contains(value, prereleases=True):
                return False, None
    except (InvalidSpecifier, InvalidVersion):
        return False, None
    return True, target


def _python_requirement_compatible(requirement: object, current: Version | None = None) -> bool:
    if not isinstance(requirement, str) or not requirement:
        return True
    try:
        version = current or _running_python()
        return SpecifierSet(requirement).contains(version, prereleases=True)
    except InvalidSpecifier:
        return False


def _as_version(value: str | None) -> Version | None:
    if not value:
        return None
    try:
        return Version(value.lstrip("vV"))
    except InvalidVersion:
        return None


def _within_mode(candidate: Version, current: Version | None, mode: str) -> bool:
    """Return whether a candidate stays within the requested update ceiling."""
    if current is None or candidate <= current:
        return True
    if mode == "patch":
        return candidate.major == current.major and candidate.minor == current.minor
    if mode in ("minor", "default", "stable"):
        return candidate.major == current.major if mode == "minor" else True
    return True


def _is_mature(files: list[dict], period: int, *, today: date | None = None) -> bool:
    """Whether a release has been available for at least ``period`` days."""
    if period <= 0:
        return True
    published = [_upload_date({"release": [file]}, "release") for file in files]
    if not published or any(value is None for value in published):
        return False
    try:
        released = max(date.fromisoformat(value) for value in published if value is not None)
    except ValueError:
        return False
    return ((today or datetime.now(tz=UTC).date()) - released).days >= period


def _upload_date(releases: dict, version: str | None) -> str | None:
    if not version:
        return None
    files = releases.get(version) or releases.get(version.replace("-", "_")) or []
    for file in files:
        if not isinstance(file, dict):
            continue
        timestamp = file.get("upload_time") or file.get("upload_time_iso_8601") or ""
        if timestamp:
            return str(timestamp)[:10]
    return None
