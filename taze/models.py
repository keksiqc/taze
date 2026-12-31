from __future__ import annotations

import re
from dataclasses import dataclass

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version


BUMP_ORDER: dict[str, int] = {"major": 3, "minor": 2, "patch": 1, "same": 0, "?": -1}

BUMP_COLOR: dict[str, str] = {
    "major": "red",
    "minor": "cyan",
    "patch": "green",
    "same": "dim",
    "?": "dim",
}

MODES = ("default", "major", "latest", "stable", "minor", "patch", "newest", "next")
PRE_RELEASE_MODES = {"newest", "next"}

MODE_CEILING = {"minor": 2, "patch": 1}


def pad_partial_version(value: str) -> str:
    """Expand the partial ``v4`` / ``4.1`` tags used by actions to three components."""
    value = value.strip().lstrip("vV")
    if re.fullmatch(r"\d+(?:\.\d+)?", value):
        value += ".0" * (2 - value.count("."))
    return value


def _version(value: str) -> Version:
    """Parse Python versions and the partial ``v4`` tags used by actions."""
    return Version(pad_partial_version(value))


def calc_bump(current: str | None, latest: str | None) -> str:
    """Return the bump level between current and latest version strings."""
    if not current or not latest:
        return "?"
    try:
        c = _version(current)
        la = _version(latest)
    except InvalidVersion:
        return "?"
    if la <= c:
        return "same"
    if la.epoch > c.epoch or la.major > c.major:
        return "major"
    if la.minor > c.minor:
        return "minor"
    return "patch"


def bump_allowed(bump: str, mode: str) -> bool:
    """Return True if this bump level should be shown/updated in the given mode."""
    return 0 < BUMP_ORDER.get(bump, -1) <= MODE_CEILING.get(mode, 3)


@dataclass(frozen=True)
class DependencyDeclaration:
    """Immutable source identity used by update plans, independent of resolution."""

    raw: str
    name: str
    source: str
    current: str | None
    operator: str | None
    line_number: int | None = None
    toml_path: tuple[str | int, ...] = ()


@dataclass
class DepInfo:
    """Holds parsed and resolved metadata for a single dependency."""

    raw: str
    name: str
    current: str | None
    operator: str | None
    line_number: int | None = None
    latest: str | None = None
    release_date: str | None = None  # ISO date of latest release
    current_release_date: str | None = None  # ISO date of the current pinned release
    bump: str = "?"
    fetch_error: bool = False
    effective_mode: str | None = None
    source: str = "dependencies"
    toml_path: tuple[str | int, ...] = ()
    toml_section: str | None = None
    toml_key: str | None = None
    toml_value: str | None = None
    action_repo: str | None = None
    action_subpath: str = ""
    action_style: str | None = None
    action_sha: str | None = None
    action_target_sha: str | None = None
    available_versions: tuple[str, ...] = ()

    @property
    def declaration(self) -> DependencyDeclaration:
        return DependencyDeclaration(
            self.raw, self.name, self.source, self.current, self.operator, self.line_number, self.toml_path
        )

    @property
    def current_spec(self) -> str:
        """Return the current version specifier string, e.g. '>=1.2.3'."""
        if self.source == "github-actions" and self.current:
            return self.current
        if self.operator and self.current:
            return f"{self.operator}{self.current}"
        return "(any)"

    @property
    def latest_spec(self) -> str:
        """Return the latest version as a specifier string, e.g. '>=2.0.0'."""
        if not self.latest:
            return "—"
        if self.source == "github-actions" or not self.operator:
            return self.latest
        if self.operator == "~=":
            n = len(self.current.split(".")) if self.current else 2
            parts = self.latest.split(".")[:n]
            return f"~={'.'.join(parts)}"
        return f"{self.write_operator}{self.latest}"

    @property
    def write_operator(self) -> str | None:
        """Operator used when rewriting: an exclusive ``>`` must become ``>=`` so the new version is allowed."""
        return ">=" if self.operator == ">" else self.operator

    @property
    def is_outdated(self) -> bool:
        """Return True if a newer version is available and was fetched successfully."""
        return self.bump not in ("same", "?") and not self.fetch_error

    @property
    def is_locked(self) -> bool:
        """Whether this dependency is an exact pin rather than a version range."""
        return self.operator in ("==", "===")

    def is_shown(self, mode: str) -> bool:
        """True if this dep's update should be shown in the given mode."""
        if self.fetch_error:
            return True
        if not self.is_outdated:
            return False
        return bump_allowed(self.bump, self.effective_mode or mode)

    def updated_raw(self) -> str:
        """Return the raw dependency string rewritten to pin the latest version."""
        if not self.latest or not self.operator:
            return self.raw
        try:
            Requirement(self.raw)
        except InvalidRequirement:
            return self.raw

        if not self.current:
            return self.raw
        version = self.latest
        if self.operator == "~=":
            parts = self.latest.split(".")[: len(self.current.split("."))]
            version = ".".join(parts)

        # Rewrite precisely the specifier we selected as the baseline. This
        # preserves markers, extras, upper bounds and comments in PEP 508
        # declarations instead of reserialising only the parsed name/specs.
        # PEP 508 allows whitespace around the operator ("requests >= 2.0"),
        # so match it loosely but keep whatever spacing the author used.
        pattern = re.compile(
            rf"(?P<operator>{re.escape(self.operator)})(?P<gap>\s*){re.escape(self.current)}(?![A-Za-z0-9_.!-])"
        )
        updated = pattern.sub(lambda m: f"{self.write_operator}{m.group('gap')}{version}", self.raw, count=1)
        # A bump must leave a satisfiable declaration that actually admits
        # the selected version; never silently remove an authored upper bound.
        try:
            if Requirement(updated).specifier.contains(self.latest, prereleases=True):
                return updated
        except (InvalidRequirement, InvalidVersion):
            pass
        return self.raw
