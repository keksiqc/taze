"""Click command definition and configuration wiring."""

from __future__ import annotations

from pathlib import Path

import click

from taze import __version__


@click.command(
    name="taze",
    help="🥬 Keep your Python deps fresh\n\nMODE: default | major | minor | patch | latest | newest | stable | next",
    no_args_is_help=False,
    context_settings={"show_default": True},
)
@click.argument("mode", default="default", required=False, metavar="[MODE]")
@click.option(
    "--cwd", "-C", type=click.Path(path_type=Path), default=None, show_default=False, help="Working directory"
)
@click.option("--config", type=click.Path(path_type=Path), default=None, help="Path to a taze.toml configuration file")
@click.option("--force", "-f", is_flag=True, default=False, help="Bypass the local metadata cache")
@click.option("--write", "-w", is_flag=True, default=False, help="Write updates back to file")
@click.option("--dry-run", is_flag=True, default=False, help="Preview only, overriding all write and install settings")
@click.option("--install", "-i", is_flag=True, default=False, help="Install directly after bumping (implies -w)")
@click.option("--update", "-u", is_flag=True, default=False, help="Alias for --install")
@click.option(
    "--recursive", "-r", is_flag=True, default=False, help="Recursively search for pyproject.toml / requirements*.txt"
)
@click.option("--ignore-paths", default=None, help="Comma-separated glob paths to skip during recursive scans")
@click.option(
    "--ignore-other-workspaces/--include-other-workspaces",
    default=True,
    help="Skip nested repositories and workspaces when scanning recursively",
)
@click.option(
    "--interactive", "-I", is_flag=True, default=False, help="Interactive mode — choose which packages to update"
)
@click.option("--include", "-n", default=None, help="Only check these deps (comma-separated names or /regex/)")
@click.option("--exclude", "-x", default=None, help="Skip these deps (comma-separated names or /regex/)")
@click.option("--all", "-a", "all_deps", is_flag=True, default=False, help="Show up-to-date packages too")
@click.option("--group/--no-group", default=True, help="Group dependencies by source file on display")
@click.option("--include-locked", "-l", is_flag=True, default=False, help="Include exact (==) version pins")
@click.option("--maturity-period", type=int, default=0, help="Wait this many days before accepting a new release")
@click.option("--maturity-period-exclude", default=None, help="Packages exempt from the maturity policy")
@click.option("--sort", default="diff-asc", help="Sort by: name-asc | name-desc | diff-asc | diff-desc")
@click.option(
    "--fail-on-outdated",
    "--check",
    is_flag=True,
    default=False,
    help="Exit with code 1 if outdated dependencies are found",
)
@click.option("--silent", "-s", is_flag=True, default=False, help="No output")
@click.option("--json", "output_json", is_flag=True, default=False, help="Machine-readable JSON output")
@click.option(
    "--github-actions/--no-github-actions",
    default=None,
    help="Opt in to checking versioned GitHub Actions references (off by default)",
)
@click.option("--github-actions-style", default="auto", help="Action write style: auto | tag | sha")
@click.option(
    "--github-actions-pin",
    is_flag=True,
    default=False,
    help="Pin GitHub Actions to their commit SHA even if already up to date (opts in and implies sha style)",
)
@click.option("--version", "-v", is_flag=True, default=False, is_eager=True, help="Show version and exit")
@click.option("--concurrency", type=int, default=10, help="Number of concurrent registry requests")
@click.option("--request-timeout", type=float, default=10.0, help="Registry request timeout in seconds")
@click.option("--retry", "retries", type=int, default=2, help="Retries after a failed registry request")
@click.option("--no-retry", is_flag=True, default=False, help="Disable registry retries")
@click.pass_context
def app(
    context: click.Context,
    mode: str,
    cwd: Path | None,
    config: Path | None,
    force: bool,
    write: bool,
    dry_run: bool,
    install: bool,
    update: bool,
    recursive: bool,
    ignore_paths: str | None,
    ignore_other_workspaces: bool,
    interactive: bool,
    include: str | None,
    exclude: str | None,
    all_deps: bool,
    group: bool,
    include_locked: bool,
    maturity_period: int,
    maturity_period_exclude: str | None,
    sort: str | None,
    fail_on_outdated: bool,
    silent: bool,
    output_json: bool,
    github_actions: bool | None,
    github_actions_style: str,
    github_actions_pin: bool,
    version: bool,
    concurrency: int,
    request_timeout: float,
    retries: int,
    no_retry: bool,
) -> None:
    if version:
        click.echo(f"taze/{__version__}")
        raise click.exceptions.Exit(0)

    # Help and version must not import registries, TOML writers, or Rich.
    from taze.config import ConfigError, TazeConfig, load_config, resolve_config

    root = (cwd or Path()).resolve()
    config_path = (root / config).resolve() if config and not config.is_absolute() else config
    try:
        project_config = load_config(root, config_path)
    except ConfigError as error:
        from taze.ui.display import error_console

        error_console.print(f"[red]✗[/]  Invalid configuration: {error}")
        raise click.exceptions.Exit(1) from error

    cli_config = TazeConfig(
        mode=mode,
        include=include,
        exclude=exclude,
        recursive=recursive,
        ignore_paths=ignore_paths,
        ignore_other_workspaces=ignore_other_workspaces,
        interactive=interactive,
        all_deps=all_deps,
        group=group,
        include_locked=include_locked,
        maturity_period=maturity_period,
        maturity_period_exclude=maturity_period_exclude,
        sort=sort,
        fail_on_outdated=fail_on_outdated,
        silent=silent,
        output_json=output_json,
        github_actions=github_actions,
        github_actions_style=github_actions_style,
        github_actions_pin=github_actions_pin,
        concurrency=concurrency,
        request_timeout=request_timeout,
        retries=retries,
        dry_run=dry_run,
        write=write,
        install=install,
        update=update,
        force=force,
    )
    from taze.core.runner import run

    run(root, resolve_config(context, cli_config, project_config), no_retry=no_retry)


if __name__ == "__main__":
    app()
