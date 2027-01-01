"""Shared version range conversions for Poetry and upstream-style selectors."""

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version


def caret_range(value: str) -> str | None:
    try:
        base = Version(value)
    except InvalidVersion:
        return None
    if base.major or len(base.release) == 1:
        upper = f"{base.major + 1}.0"
    elif base.minor or len(base.release) == 2:
        upper = f"0.{base.minor + 1}"
    else:
        upper = f"0.0.{base.micro + 1}"
    return f">={base},<{upper}"


def tilde_range(value: str) -> str | None:
    try:
        base = Version(value)
    except InvalidVersion:
        return None
    upper = f"{base.major + 1}.0" if len(base.release) == 1 else f"{base.major}.{base.minor + 1}"
    return f">={base},<{upper}"


def normalize_name(value: str) -> str:
    """Normalize package names without changing GitHub repository punctuation."""
    return value.lower() if "/" in value else canonicalize_name(value)


def is_bare_version(value: str) -> bool:
    """Recognize bare PEP 440 versions, including epochs and prereleases."""
    try:
        Version(value)
    except InvalidVersion:
        return False
    return True
