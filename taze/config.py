"""Loading, validating, and merging project-local taze configuration."""

from __future__ import annotations

import fnmatch
import os
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import msgspec

from taze.models import MODES
from taze.versioning import normalize_name


if TYPE_CHECKING:
    import click


class ConfigError(ValueError):
    """Raised when a configuration file or ``TAZE_*`` variable cannot be used."""


class TazeConfig(msgspec.Struct, frozen=True):
    """Every option that can be set from ``taze.toml`` / ``[tool.taze]``.

    Field names must match the corresponding ``main()`` parameter name exactly —
    that's what :func:`resolve_config` uses to look up whether the CLI flag was
    passed explicitly, so a mismatch would silently make the setting inert.
    """

    mode: str = "default"
    include: str | None = None
    exclude: str | None = None
    recursive: bool = False
    ignore_paths: str | list[str] | None = None
    ignore_other_workspaces: bool = True
    interactive: bool = False
    all_deps: bool = False
    group: bool = True
    include_locked: bool = False
    maturity_period: int = 0
    maturity_period_exclude: str | None = None
    package_mode: dict[str, str] = msgspec.field(default_factory=dict)
    sort: str | None = "diff-asc"
    fail_on_outdated: bool = False
    silent: bool = False
    output_json: bool = False
    github_actions: bool | None = None  # Unset allows an explicit pin request to opt in.
    github_actions_style: str = "auto"
    github_actions_pin: bool = False
    concurrency: int = 10
    request_timeout: float = 10.0
    retries: int = 2
    dry_run: bool = False
    write: bool = False
    install: bool = False
    update: bool = False
    force: bool = False


_FIELD_TYPES: dict[str, Any] = {field.name: field.type for field in msgspec.structs.fields(TazeConfig)}


def load_config(root: Path, config_path: Path | None = None) -> dict[str, Any]:
    """Load ``taze.toml`` or ``[tool.taze]``, validated against :class:`TazeConfig`.

    Unknown keys are ignored (so older/newer taze versions can share a config
    file); recognized keys are validated by :class:`TazeConfig`. Precedence,
    highest first: ``TAZE_*`` environment variables, ``taze.toml`` (or
    ``--config``), then ``[tool.taze]`` in ``pyproject.toml``.
    """
    toml_file = config_path or root / "taze.toml"
    pyproject_file = root / "pyproject.toml"
    if config_path is not None and not config_path.is_file():
        message = f"{config_path}: no such file"
        raise ConfigError(message)

    merged: dict[str, tuple[Any, str]] = {}
    merged.update(_read_toml_table(pyproject_file, ("tool", "taze")))
    merged.update(_read_toml_table(toml_file, _toml_table_header(toml_file)))
    merged.update(_read_env())

    result: dict[str, Any] = {}
    for name, (value, origin) in merged.items():
        try:
            result[name] = msgspec.convert(value, type=_FIELD_TYPES[name], strict=False)
        except msgspec.ValidationError as error:
            message = f"{origin}: {name}: {error}"
            raise ConfigError(message) from error
    return result


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except tomllib.TOMLDecodeError as error:
        message = f"{path}: {error}"
        raise ConfigError(message) from error
    except OSError as error:
        message = f"{path}: {error.strerror or error}"
        raise ConfigError(message) from error


def _read_toml_table(path: Path, header: tuple[str, ...]) -> dict[str, tuple[Any, str]]:
    if not path.is_file():
        return {}
    table: Any = _load_toml(path)
    for key in header:
        table = table.get(key, {}) if isinstance(table, dict) else {}
    if not isinstance(table, dict):
        return {}
    origin = f"{path}" + (f" [{'.'.join(header)}]" if header else "")
    return {name: (value, origin) for name, value in table.items() if name in _FIELD_TYPES}


def _read_env() -> dict[str, tuple[Any, str]]:
    result: dict[str, tuple[Any, str]] = {}
    for name, annotation in _FIELD_TYPES.items():
        variable = f"TAZE_{name.upper()}"
        raw = os.environ.get(variable)
        if raw is None:
            continue
        try:
            result[name] = (_coerce_env_value(raw, annotation), variable)
        except (TypeError, ValueError):
            message = f"{variable}: cannot interpret {raw!r} as {_type_name(annotation)}"
            raise ConfigError(message) from None
    return result


def _type_name(annotation: Any) -> str:
    return getattr(annotation, "__name__", None) or str(annotation).replace("typing.", "")


def _coerce_env_value(raw: str, annotation: Any) -> Any:
    """Coerce a raw environment string toward one of a field's accepted types."""
    if annotation is bool:
        value = raw.strip().lower()
        if value in {"1", "true", "yes", "on"}:
            return True
        if value in {"0", "false", "no", "off"}:
            return False
        raise ValueError("expected a boolean")
    if annotation in (int, float, str):
        return annotation(raw)
    for member in getattr(annotation, "__args__", ()):
        if member is type(None):
            continue
        try:
            return _coerce_env_value(raw, member)
        except (TypeError, ValueError):
            continue
    return raw


def _toml_table_header(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        return ()
    data = _load_toml(path)
    tool = data.get("tool")
    if isinstance(tool, dict) and isinstance(tool.get("taze"), dict):
        return ("tool", "taze")
    return ("taze",) if isinstance(data.get("taze"), dict) else ()


def resolve_config(context: click.Context, cli: TazeConfig, overrides: dict[str, Any]) -> TazeConfig:
    """Layer project-file settings under explicit CLI flags: CLI flag > config file > CLI default."""
    changes: dict[str, Any] = {}
    for name, value in overrides.items():
        try:
            source = context.get_parameter_source(name)
        except Exception:  # noqa: BLE001 - defensive: never let config resolution crash on this
            source = None
        if source is None or source.name == "DEFAULT":
            changes[name] = value
    return msgspec.structs.replace(cli, **changes) if changes else cli


def package_mode_for(name: str, package_modes: object) -> str | None:
    """Return an exact or slash-delimited-regex policy for a package name."""
    if not isinstance(package_modes, dict):
        return None
    for pattern, mode in package_modes.items():
        if not isinstance(pattern, str) or not isinstance(mode, str):
            continue
        if mode != "ignore" and mode not in MODES:
            continue
        normalized_pattern = normalize_name(pattern)
        if normalized_pattern == name:
            return mode
        if pattern.startswith("/") and pattern.endswith("/"):
            try:
                if re.search(pattern[1:-1], name):
                    return mode
            except re.error:
                continue
        if fnmatch.fnmatchcase(name, normalized_pattern):
            return mode
    return None
