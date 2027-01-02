"""End-to-end dependency check workflow."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import click
from packaging.version import Version
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm

from taze.config import TazeConfig
from taze.core.plan import plan_updates
from taze.core.resolution import ResolutionGroup, ResolvePolicy, resolve_groups
from taze.io.actions import is_action_file, parse_actions
from taze.io.cache import load_cache, save_cache
from taze.io.discovery import discover_files
from taze.io.installers import InstallationPlan, plan_installation
from taze.io.parsers import (
    SourcePolicy,
    parse_project_name,
    parse_pyproject_deps,
    parse_requirements,
    parse_requires_python,
    read_project_data,
    source_policy,
)
from taze.models import MODES, DepInfo
from taze.registries import github
from taze.registries.pypi import minimum_python
from taze.ui.display import console, error_console, interactive_select, render_file, render_json


SORT_CHOICES = ("name-asc", "name-desc", "diff-asc", "diff-desc")
ACTION_STYLES = ("auto", "tag", "sha")

FileGroups = dict[str, list[DepInfo]]
Resolved = dict[Path, FileGroups]


@dataclass(frozen=True)
class RunOptions:
    """Validated, derived run settings (``-i`` implies ``-w``, ``--github-actions-pin`` implies ``sha``)."""

    write: bool
    install: bool
    action_style: str
    pin_actions: bool


@dataclass
class Workspace:
    """Dependency files found under the root, plus what the enclosing projects declare."""

    groups: Resolved = field(default_factory=dict)
    local_package_names: set[str] = field(default_factory=set)
    project_python_requirements: dict[Path, str | None] = field(default_factory=dict)
    project_sources: dict[Path, SourcePolicy] = field(default_factory=dict)
    incomplete: bool = False
    invalid_source_config: bool = False
    originals: dict[Path, bytes] = field(default_factory=dict)

    def python_for(self, file_path: Path) -> Version | None:
        """Use the floor of the nearest declared project requirement, if known."""
        return minimum_python(self.python_requirement_for(file_path))

    def python_requirement_for(self, path: Path) -> str | None:
        return next(
            (
                self.project_python_requirements[parent]
                for parent in path.parents
                if parent in self.project_python_requirements
            ),
            None,
        )

    def allows(self, path: Path, info: DepInfo) -> bool:
        if info.source == "github-actions":
            return True
        # Source rules from enclosing projects (including the uv workspace
        # root) apply to nested requirements as well.
        return all(
            policy.allows(info.name) for parent, policy in self.project_sources.items() if path.is_relative_to(parent)
        )

    @property
    def package_count(self) -> int:
        return sum(len(infos) for groups in self.groups.values() for infos in groups.values())


def run(root: Path, cfg: TazeConfig, *, no_retry: bool = False) -> None:
    """Run one dependency check from discovery through optional installation."""
    options = _validate(cfg)
    workspace = _collect(root, cfg)
    try:
        policy = ResolvePolicy.from_config(
            cfg,
            local_package_names=frozenset(workspace.local_package_names),
            github_actions_style=options.action_style,
            retries=0 if no_retry else None,
        )
    except re.error as error:
        _fail(f"Invalid dependency filter: {error}")
    resolved = _resolve(workspace, policy, cfg)

    if cfg.interactive:
        resolved = _select_interactively(resolved, cfg, _file_labels(resolved, root))
        console.print()

    total_outdated = _count_outdated(resolved, cfg.mode)
    errors = sum(info.fetch_error for groups in resolved.values() for info in _flatten(groups))
    # Plan against the same resolved data for every output format. Dry runs
    # prepare edits but never apply them, even if local config says to write.
    try:
        plan = plan_updates(
            resolved,
            mode=cfg.mode,
            action_style=options.action_style,
            pin_actions=options.pin_actions,
            originals=workspace.originals,
        )
    except (OSError, ValueError) as error:
        _fail(f"Cannot plan updates: {error}", silent=cfg.silent)
    targets = plan.targets
    if not cfg.silent:
        for path, groups in resolved.items():
            skipped = [
                info.name
                for info in _flatten(groups)
                if info.is_outdated and info.is_shown(cfg.mode) and info.declaration not in targets.get(str(path), {})
            ]
            if skipped:
                error_console.print(f"[yellow]![/] {path}: skipped unsafe or unsupported updates: {', '.join(skipped)}")
    write, install = options.write, options.install
    pin_only = options.pin_actions and not cfg.dry_run and not cfg.interactive
    if cfg.output_json:
        render_json(
            {str(path): groups for path, groups in resolved.items()},
            mode=cfg.mode,
            show_up_to_date=cfg.all_deps,
            targets=targets,
        )
    elif not cfg.silent:
        if total_outdated or errors or cfg.all_deps or plan.count:
            console.print()
            _render_all(resolved, cfg, _file_labels(resolved, root))
        elif workspace.incomplete:
            error_console.print("[yellow]![/] Dependency check incomplete")
        else:
            console.print("[green]dependencies are already up-to-date[/]")
        if cfg.interactive and not write and not cfg.dry_run and plan.count:
            write = Confirm.ask("  [green]Write updates?[/]", default=True, console=console)
            console.print()

    selected = plan.for_write(write=write, pin_actions=pin_only)
    installation = plan_installation(selected.python_files, root)
    if selected.count:
        try:
            selected.apply()
        except (OSError, ValueError) as error:
            _fail(str(error), silent=cfg.silent)
        if not (cfg.silent or cfg.output_json):
            for edit in selected.edits:
                console.print(f"  [green]✓[/]  Wrote [bold]{edit.count}[/] update(s) to [cyan]{edit.path.name}[/]")
            console.print()
            if cfg.interactive and not install and selected.python_files:
                install = Confirm.ask("  [green]Install now?[/]", default=True, console=console)
                console.print()
            elif not install:
                for directory, command in installation.commands:
                    console.print(f"  [dim]Run [cyan]{' '.join(command)}[/] in {directory} to install the updates.[/]")
                _report_unhandled_requirements(installation, silent=cfg.silent)
    elif plan.count and not (cfg.silent or cfg.output_json):
        console.print(f"  [dim]Run [cyan]taze -w[/] to write {plan.count} update(s)[/]")
        console.print()

    if install and not cfg.dry_run:
        for directory, command in installation.commands:
            _install(directory, command, silent=cfg.silent, json_output=cfg.output_json)
        _report_unhandled_requirements(installation, silent=cfg.silent)
        if installation.unhandled_requirements:
            raise click.exceptions.Exit(1)
    if workspace.invalid_source_config:
        raise click.exceptions.Exit(1)
    _exit(cfg, total_outdated + errors + workspace.incomplete)


# --- phases -----------------------------------------------------------------


def _validate(cfg: TazeConfig) -> RunOptions:
    if cfg.mode not in MODES:
        _fail(f"Unknown mode [bold]{cfg.mode!r}[/]. Available: {' | '.join(MODES)}")
    if cfg.sort and cfg.sort not in SORT_CHOICES:
        _fail(f"--sort must be one of: {', '.join(SORT_CHOICES)}")
    if cfg.github_actions_style not in ACTION_STYLES:
        _fail("--github-actions-style must be auto, tag, or sha")
    if cfg.concurrency < 1 or cfg.request_timeout <= 0 or cfg.retries < 0 or cfg.maturity_period < 0:
        _fail("concurrency, timeout, and maturity-period must be positive; retries cannot be negative")
    if cfg.interactive and (cfg.output_json or cfg.silent):
        _fail("--interactive cannot be combined with --json or --silent")
    if cfg.github_actions_pin and cfg.github_actions_style == "tag":
        _fail("--github-actions-pin requires sha style")
    style = "sha" if cfg.github_actions_pin else cfg.github_actions_style
    install = (cfg.install or cfg.update) and not cfg.dry_run
    return RunOptions(
        write=(cfg.write or install) and not cfg.dry_run,
        install=install,
        action_style=style,
        pin_actions=cfg.github_actions_pin,
    )


def _collect(root: Path, cfg: TazeConfig) -> Workspace:
    """Discover and parse every supported file. Exits when nothing usable was found."""
    files = discover_files(
        root,
        recursive=cfg.recursive,
        ignore_paths=_path_patterns(cfg.ignore_paths),
        ignore_other_workspaces=cfg.ignore_other_workspaces,
        github_actions=cfg.github_actions if cfg.github_actions is not None else cfg.github_actions_pin,
    )
    if not files:
        _fail(f"No supported dependency files found in {root}", silent=cfg.silent)

    workspace = Workspace()
    projects: dict[Path, dict[str, Any]] = {}
    for path in files:
        if path.name != "pyproject.toml":
            continue
        try:
            original = path.read_bytes()
            data = read_project_data(path)
            if path.read_bytes() != original:
                raise ValueError("manifest changed while reading")
            workspace.originals[path] = original
            projects[path] = data
            name = parse_project_name(path, data=data)
            # A project without a Python requirement still forms a boundary.
            workspace.project_python_requirements[path.parent] = parse_requires_python(path, data=data)
            workspace.project_sources[path.parent] = source_policy(data)
        except (AttributeError, OSError, TypeError, ValueError):
            workspace.project_sources[path.parent] = SourcePolicy(custom_registry=True)
            workspace.incomplete = True
            continue
        if name:
            workspace.local_package_names.add(name)

    directories = {root}
    for path in files:
        directories.update(parent for parent in path.parents if parent.is_relative_to(root))
    for directory in sorted(directories):
        config = directory / "uv.toml"
        if config.is_file():
            try:
                inherited = source_policy({"tool": {"uv": read_project_data(config)}})
                existing = workspace.project_sources.get(directory, SourcePolicy())
                workspace.project_sources[directory] = SourcePolicy(
                    inherited.excluded | existing.excluded, inherited.custom_registry or existing.custom_registry
                )
            except (OSError, ValueError, TypeError, AttributeError) as error:
                workspace.project_sources[directory] = SourcePolicy(custom_registry=True)
                workspace.incomplete = True
                workspace.invalid_source_config = True
                if not cfg.silent:
                    error_console.print(f"[red]✗[/]  Failed to read source configuration {config}: {error}")
    for path in files:
        try:
            original = workspace.originals.get(path)
            if original is None:
                original = path.read_bytes()
            groups = _parse_file(path, data=projects.get(path))
            if path.read_bytes() != original:
                raise ValueError("file changed while reading")
            workspace.originals[path] = original
        except (AttributeError, OSError, TypeError, UnicodeError, ValueError) as error:
            if not cfg.silent:
                error_console.print(f"[red]✗[/]  Failed to parse {path}: {error}")
            workspace.incomplete = True
            continue
        if groups is not None:
            workspace.groups[path] = {
                label: [info for info in infos if workspace.allows(path, info)] for label, infos in groups.items()
            }

    if not workspace.groups:
        raise click.exceptions.Exit(1)
    return workspace


def _parse_file(path: Path, *, data: dict[str, Any] | None = None) -> FileGroups | None:
    if path.name == "pyproject.toml":
        return parse_pyproject_deps(path, data=data)
    if is_action_file(path):
        infos = parse_actions(path)
        return {"github-actions": infos} if infos else None
    return {"requirements": parse_requirements(path)}


def _resolve(workspace: Workspace, policy: ResolvePolicy, cfg: TazeConfig) -> Resolved:
    cache = load_cache(force=cfg.force)
    resolved: Resolved = {path: {} for path in workspace.groups}
    keys: list[tuple[Path, str]] = []
    batches: list[ResolutionGroup] = []
    for path, groups in workspace.groups.items():
        python_version = workspace.python_for(path)
        python_requirement = workspace.python_requirement_for(path)
        for label, infos in groups.items():
            keys.append((path, label))
            batches.append(ResolutionGroup(infos, python_version, python_requirement))
    with Progress(
        TextColumn("[dim]Checking packages on registries…[/]"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
        disable=cfg.silent or cfg.output_json,
    ) as progress:
        task_id = progress.add_task("checking", total=workspace.package_count)
        results = resolve_groups(
            batches, policy, cache=cache, on_progress=lambda n: progress.update(task_id, advance=n)
        )
        for (path, label), infos in zip(keys, results, strict=True):
            resolved[path][label] = infos
    if cache.has_updates:
        save_cache(cache)
    if github.rate_limit_hit and not cfg.silent:
        error_console.print(
            "[yellow]![/]  GitHub API rate limit reached; set [cyan]GITHUB_TOKEN[/] or run [cyan]gh auth login[/] "
            "to check actions."
        )
    return resolved


def _select_interactively(resolved: Resolved, cfg: TazeConfig, labels: dict[Path, str]) -> Resolved:
    """Let the user pick from the outdated entries; returns only what they chose."""
    categories: list[tuple[str, list[tuple[str, list[DepInfo]]]]] = []
    candidates: list[DepInfo] = []
    for path, groups in resolved.items():
        sections = groups.items() if cfg.group else [("dependencies", _flatten(groups))]
        file_groups: list[tuple[str, list[DepInfo]]] = []
        for label, infos in sections:
            outdated = [info for info in infos if info.is_shown(cfg.mode) and not info.fetch_error]
            if outdated:
                file_groups.append((label, outdated))
                candidates.extend(outdated)
        if file_groups:
            categories.append((labels[path], file_groups))
    chosen = {id(info) for info in interactive_select(candidates, categories)}
    return {
        path: {label: [info for info in infos if id(info) in chosen] for label, infos in groups.items()}
        for path, groups in resolved.items()
    }


def _render_all(resolved: Resolved, cfg: TazeConfig, labels: dict[Path, str]) -> None:
    for path, groups in resolved.items():
        render_file(labels[path], groups, mode=cfg.mode, show_up_to_date=cfg.all_deps, sort=cfg.sort, grouped=cfg.group)


def _report_unhandled_requirements(installation: InstallationPlan, *, silent: bool) -> None:
    if not silent:
        for path in installation.unhandled_requirements:
            error_console.print(
                f"[yellow]![/] {path}: not installed automatically; install separately in an appropriate environment."
            )


def _install(directory: Path, command: list[str], *, silent: bool, json_output: bool = False) -> None:
    command_text = " ".join(command)
    quiet = silent or json_output
    if not quiet:
        console.print(f"  [dim]Running [cyan]{command_text}[/]…[/]")
    try:
        result = subprocess.run(command, cwd=directory, capture_output=quiet, check=False)
    except OSError as error:
        _fail(f"{command_text} failed: {error}", silent=silent)
    if result.returncode != 0:
        _fail(f"[bold]{command_text}[/] failed", silent=silent, code=result.returncode)
    if not quiet:
        console.print(f"  [green]✓[/]  [bold]{command_text}[/] complete")
        console.print()


# --- helpers ----------------------------------------------------------------


def _fail(message: str, *, silent: bool = False, code: int = 1) -> NoReturn:
    if not silent:
        error_console.print(f"[red]✗[/]  {message}")
    raise click.exceptions.Exit(code)


def _exit(cfg: TazeConfig, total_outdated: int) -> NoReturn:
    raise click.exceptions.Exit(1 if (cfg.fail_on_outdated and total_outdated) else 0)


def _flatten(groups: FileGroups) -> list[DepInfo]:
    return [info for infos in groups.values() for info in infos]


def _count_outdated(resolved: Resolved, mode: str) -> int:
    return sum(
        1 for groups in resolved.values() for info in _flatten(groups) if info.is_outdated and info.is_shown(mode)
    )


def _file_labels(resolved: Resolved, root: Path) -> dict[Path, str]:
    """Short names when unique, root-relative paths when the same filename appears more than once."""
    counts: dict[str, int] = {}
    for path in resolved:
        counts[path.name] = counts.get(path.name, 0) + 1
    labels: dict[Path, str] = {}
    for path in resolved:
        if counts[path.name] == 1:
            labels[path] = path.name
        else:
            try:
                labels[path] = str(path.relative_to(root))
            except ValueError:
                labels[path] = str(path)
    return labels


def _path_patterns(value: object) -> tuple[str, ...]:
    """Normalise a comma-separated string or TOML list of glob patterns."""
    if isinstance(value, str):
        return tuple(pattern.strip() for pattern in value.split(",") if pattern.strip())
    if isinstance(value, list):
        return tuple(pattern for pattern in value if isinstance(pattern, str))
    return ()
