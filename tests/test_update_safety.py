"""Regression tests for the CLI's safe update plan."""

from __future__ import annotations

import json
import os
import time
import tomllib
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from packaging.version import Version

from taze.core.plan import plan_updates
from taze.io.cache import RegistryCache
from taze.io.parsers import parse_pyproject_deps, parse_requirements
from taze.io.writers import write_pyproject_updates
from taze.main import app
from taze.registries.github import ActionResolution, fetch_github_action_info
from taze.registries.pypi import PypiResolution, fetch_pypi_info, minimum_python


def metadata(latest="2.0"):
    return {
        "info": {"version": latest},
        "releases": {
            "1.0": [{"upload_time": "2025-01-01", "requires_python": ">=3.11"}],
            latest: [{"upload_time": "2025-01-01", "requires_python": ">=3.11"}],
        },
    }


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr("taze.core.runner.load_cache", lambda **_: RegistryCache())
    monkeypatch.setattr("taze.core.runner.save_cache", lambda _: None)
    with patch("taze.registries.pypi._request", return_value=metadata()) as lookup:
        yield lookup


def invoke(root, *args, input=None):
    return CliRunner().invoke(app, ["-C", str(root), *args], input=input)


def project(root, deps, extra=""):
    root.mkdir(parents=True, exist_ok=True)
    path = root / "pyproject.toml"
    path.write_text('[project]\nname = "demo"\ndependencies = ' + json.dumps(deps) + "\n" + extra, encoding="utf-8")
    return path


def workflow(root, content="steps:\n  - uses: owner/example@v1\n"):
    path = root / ".github/workflows/ci.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode())
    return path


def test_invalid_range_is_not_written(tmp_path, registry):
    path = project(tmp_path, ["demo-dep>=1.0,<2"])
    before = path.read_bytes()
    result = invoke(tmp_path, "major", "-w", "--json")
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before
    assert "skipped unsafe" in result.stderr
    assert json.loads(result.stdout)[str(path)]["dependencies"][0]["planned_target"] is None


def test_toml_writer_targets_exact_array_index_and_preserves_comment(tmp_path):
    path = tmp_path / "pyproject.toml"
    before = (
        "[project]\r\n# Example: 'demo-dep>=1.0'\r\n"
        "dependencies = [\r\n  'demo-dep>=1.0', # keep\r\n]\r\n"
        "[dependency-groups]\r\ndev = ['demo-dep>=1.0']\r\n"
    )
    path.write_bytes(before.encode())
    groups = parse_pyproject_deps(path)
    dep = groups["group:dev"][0]
    dep.latest, dep.bump = "2.0", "major"
    assert write_pyproject_updates(path, {"group:dev": [dep]}) == 1
    assert path.read_bytes() == before.replace("dev = ['demo-dep>=1.0']", "dev = ['demo-dep>=2.0']").encode()


def test_group_include_does_not_shift_source_indices(tmp_path, registry):
    path = project(tmp_path, [], '[dependency-groups]\nbase = []\ndev = [{include-group = "base"}, "demo-dep>=1.0"]\n')
    assert invoke(tmp_path, "-w").exit_code == 0
    assert tomllib.loads(path.read_text())["dependency-groups"]["dev"] == [{"include-group": "base"}, "demo-dep>=2.0"]


def test_github_actions_ignored_by_default_even_on_write(tmp_path, registry):
    path = project(tmp_path, ["demo-dep>=1.0"])
    action = workflow(tmp_path)
    original = action.read_bytes()
    with patch("taze.core.resolution.fetch_github_action_info") as lookup:
        result = invoke(tmp_path, "major", "--json", "-w")
    assert result.exit_code == 0, result.output
    lookup.assert_not_called()
    assert action.read_bytes() == original
    assert str(action) not in json.loads(result.stdout)
    assert "demo-dep>=2.0" in path.read_text()


@pytest.mark.parametrize("method", ["flag", "config", "env"])
def test_actions_opt_in(tmp_path, registry, monkeypatch, method):
    action = workflow(tmp_path)
    args = ["major", "--json", "-w"]
    if method == "flag":
        args.append("--github-actions")
    elif method == "config":
        (tmp_path / "taze.toml").write_text("github_actions = true\n")
    else:
        monkeypatch.setenv("TAZE_GITHUB_ACTIONS", "true")
    with patch(
        "taze.core.resolution.fetch_github_action_info", return_value=ActionResolution("v2", None, None, "a" * 40)
    ) as lookup:
        result = invoke(tmp_path, *args)
    assert result.exit_code == 0, result.output
    lookup.assert_called_once()
    assert action.read_text().endswith("owner/example@v2\n")


@pytest.mark.parametrize("disable", ["flag", "config", "env"])
def test_explicit_actions_disable_overrides_pin_opt_in(tmp_path, registry, monkeypatch, disable):
    project(tmp_path, ["demo-dep>=1.0"], "[tool.taze]\ngithub_actions_pin = true\n")
    action = workflow(tmp_path)
    original = action.read_bytes()
    args = ["--github-actions-pin", "-w", "--json"]
    if disable == "flag":
        args.append("--no-github-actions")
    elif disable == "config":
        (tmp_path / "taze.toml").write_text("github_actions = false\n")
    else:
        monkeypatch.setenv("TAZE_GITHUB_ACTIONS", "false")
    with patch("taze.core.resolution.fetch_github_action_info") as lookup:
        result = invoke(tmp_path, *args)
    assert result.exit_code == 0, result.output
    lookup.assert_not_called()
    assert action.read_bytes() == original


def test_pin_only_does_not_write_python_and_json_reports_pin(tmp_path, registry):
    path = project(tmp_path, ["demo-dep>=1.0"], "[tool.taze]\ngithub_actions_pin = true\n")
    action = workflow(tmp_path)
    before = path.read_bytes()
    with patch(
        "taze.core.resolution.fetch_github_action_info", return_value=ActionResolution("v1", None, None, "a" * 40)
    ):
        result = invoke(tmp_path, "--json")
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before
    assert action.read_text().endswith("a" * 40 + "  # v1\n")
    assert json.loads(result.stdout)[str(action)]["github-actions"][0]["planned_target"] == f"owner/example@{'a' * 40}"


def test_dry_run_overrides_all_mutation_flags(tmp_path, registry):
    path = project(
        tmp_path,
        ["demo-dep>=1.0"],
        "[tool.taze]\nwrite = true\ninstall = true\nupdate = true\ngithub_actions_pin = true\n",
    )
    action = workflow(tmp_path)
    before = [path.read_bytes(), action.read_bytes()]
    with (
        patch(
            "taze.core.resolution.fetch_github_action_info", return_value=ActionResolution("v1", None, None, "a" * 40)
        ),
        patch("taze.core.runner.subprocess.run") as installer,
    ):
        result = invoke(tmp_path, "--dry-run", "--json", "-w", "-i")
    assert result.exit_code == 0, result.output
    assert [path.read_bytes(), action.read_bytes()] == before
    installer.assert_not_called()
    assert json.loads(result.stdout)[str(path)]["dependencies"][0]["planned_target"] == "demo-dep>=2.0"


def test_json_install_runs_installer_with_machine_readable_stdout(tmp_path, registry):
    path = project(tmp_path, ["demo-dep>=1.0"])
    with patch("taze.core.runner.subprocess.run", return_value=type("Result", (), {"returncode": 0})()) as installer:
        result = invoke(tmp_path, "--json", "-i")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)
    assert "demo-dep>=2.0" in path.read_text()
    assert installer.call_args.kwargs["capture_output"] is True


def test_json_interactive_is_rejected_before_fetch(tmp_path, registry):
    project(tmp_path, ["demo-dep>=1.0"])
    assert invoke(tmp_path, "--json", "-I").exit_code == 1
    registry.assert_not_called()


def test_recursive_installs_each_project(tmp_path, registry):
    project(tmp_path / "a", ["demo-dep>=1.0"])
    project(tmp_path / "b", ["other-dep>=1.0"])
    with patch("taze.core.runner.subprocess.run", return_value=type("Result", (), {"returncode": 0})()) as installer:
        result = invoke(tmp_path, "-r", "-i")
    assert result.exit_code == 0, result.output
    assert {call.kwargs["cwd"] for call in installer.call_args_list} == {tmp_path / "a", tmp_path / "b"}


def test_recursive_uv_workspace_installs_once(tmp_path, registry):
    project(tmp_path, ["demo-dep>=1.0"], '[tool.uv.workspace]\nmembers = ["packages/*"]\n')
    project(tmp_path / "packages/a", ["other-dep>=1.0"])
    with patch("taze.core.runner.subprocess.run", return_value=type("Result", (), {"returncode": 0})()) as installer:
        result = invoke(tmp_path, "-r", "-i")
    assert result.exit_code == 0, result.output
    assert len(installer.call_args_list) == 1
    assert installer.call_args.kwargs["cwd"] == tmp_path


def test_pin_preserves_descriptive_comment_and_crlf(tmp_path, registry):
    action = workflow(tmp_path, "steps:\r\n  - uses: owner/example@v1  # keep this explanation\r\n")
    with patch(
        "taze.core.resolution.fetch_github_action_info", return_value=ActionResolution("v1.2.0", None, None, "a" * 40)
    ):
        result = invoke(tmp_path, "--github-actions-pin")
    assert result.exit_code == 0, result.output
    assert (
        action.read_bytes()
        == f"steps:\r\n  - uses: owner/example@{'a' * 40}  # v1.2.0 # keep this explanation\r\n".encode()
    )


@pytest.mark.parametrize("mode", ["default", "major"])
def test_pypi_requires_non_yanked_compatible_artifact(mode):
    data = metadata()
    data["releases"]["2.0"] = [
        {"requires_python": ">=3.11", "yanked": True},
        {"requires_python": ">=3.14", "yanked": False},
    ]
    result = fetch_pypi_info(
        "demo-dep", mode=mode, current_version="1.0", python_version=Version("3.11"), cache={"demo-dep": data}
    )
    assert result.latest == "1.0"


def test_github_unknown_maturity_and_floating_alias_cannot_bypass():
    tags = [
        {"name": "v1", "commit": {"sha": "a" * 40}},
        {"name": "v2", "commit": {"sha": "b" * 40}},
        {"name": "v2.0.0", "commit": {"sha": "c" * 40}},
    ]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._release_dates", return_value={}),
    ):
        result = fetch_github_action_info("owner/example", current_version="v1", maturity_period=7)
        assert result.latest == "v1"
        assert result.target_sha is None
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch(
            "taze.registries.github._release_dates",
            return_value={"v2.0.0": datetime(2020, 1, 1, tzinfo=UTC).timestamp()},
        ),
    ):
        result = fetch_github_action_info("owner/example", current_version="v1", maturity_period=7)
        assert result.latest == "v2.0.0"
        assert result.target_sha == "c" * 40


def test_explicit_sources_not_queried_even_in_nested_member(tmp_path, registry):
    parent = project(tmp_path, ["internal-demo>=1.0"], '[tool.uv.sources]\ninternal-demo = {path = "../private"}\n')
    child = project(tmp_path / "child", ["internal-demo>=1.0", "public-demo>=1.0"])
    assert invoke(tmp_path, "-r", "-w").exit_code == 0
    assert "internal-demo>=1.0" in parent.read_text()
    assert "internal-demo>=1.0" in child.read_text()
    assert "public-demo>=2.0" in child.read_text()
    assert [call.args[0] for call in registry.call_args_list] == ["public-demo"]


def test_private_requirements_index_not_queried(tmp_path, registry):
    path = tmp_path / "requirements.txt"
    path.write_text("--index-url https://private.invalid/simple\ninternal-demo>=1.0\n")
    before = path.read_bytes()
    assert invoke(tmp_path, "-w").exit_code == 0
    registry.assert_not_called()
    assert path.read_bytes() == before


def test_platform_markers_are_preserved_and_checked(tmp_path, registry):
    path = project(tmp_path, ['demo-dep>=1.0; sys_platform == "win32"'])
    assert invoke(tmp_path, "-w").exit_code == 0
    assert tomllib.loads(path.read_text())["project"]["dependencies"] == ['demo-dep>=2.0; sys_platform == "win32"']


def test_all_shows_current_dependencies(tmp_path, registry):
    project(tmp_path, ["demo-dep>=2.0"])
    result = invoke(tmp_path, "--all")
    assert result.exit_code == 0
    assert "demo-dep" in result.stdout


def test_cache_deduplicates_forced_fetch_across_groups(tmp_path, registry):
    project(
        tmp_path,
        ["demo-dep>=1.0", 'demo-dep>=1.0; sys_platform == "win32"'],
        '[dependency-groups]\ndev = ["demo-dep>=1.0"]\n',
    )
    assert invoke(tmp_path, "--force", "--json").exit_code == 0
    registry.assert_called_once()


def test_plan_refuses_stale_file_before_applying_any(tmp_path):
    paths = [tmp_path / "requirements-a.txt", tmp_path / "requirements-b.txt"]
    resolved = {}
    for path in paths:
        path.write_text("demo-dep>=1.0\n")
        infos = parse_requirements(path)
        infos[0].latest, infos[0].bump = "2.0", "major"
        resolved[path] = {"requirements": infos}
    plan = plan_updates(resolved, mode="major", action_style="auto", pin_actions=False)
    paths[1].write_text("other-dep>=1.0\n")
    with pytest.raises(ValueError, match="changed since"):
        plan.apply()
    assert paths[0].read_text() == "demo-dep>=1.0\n"


def test_python_floor_uses_strongest_lower_bound():
    assert minimum_python(">=3.10,>=3.12") == Version("3.12")


def test_plan_rolls_back_completed_edits_on_write_failure(tmp_path):
    from taze.io.edits import replace_bytes

    paths = [tmp_path / "requirements-a.txt", tmp_path / "requirements-b.txt"]
    resolved = {}
    for path in paths:
        path.write_text("demo-dep>=1.0\n")
        infos = parse_requirements(path)
        infos[0].latest, infos[0].bump = "2.0", "major"
        resolved[path] = {"requirements": infos}
    plan = plan_updates(resolved, mode="major", action_style="auto", pin_actions=False)

    def fail_second(path, content):
        if path == paths[1]:
            raise OSError("simulated failure")
        replace_bytes(path, content)

    with patch("taze.io.edits.replace_bytes", side_effect=fail_second), pytest.raises(OSError, match="simulated"):
        plan.apply()
    assert [path.read_text() for path in paths] == ["demo-dep>=1.0\n"] * 2


def test_plan_refuses_changed_source_after_registry_lookup(tmp_path, registry):
    path = project(tmp_path, ["demo-dep>=1.0"])

    def changed(*args, **kwargs):
        path.write_text('[project]\nname = "demo"\ndependencies = ["other-dep>=1.0"]\n')
        return metadata()

    registry.side_effect = changed
    result = invoke(tmp_path, "-w")
    assert result.exit_code == 1
    assert "changed since dependency discovery" in " ".join(result.stderr.split())
    assert "other-dep>=1.0" in path.read_text()


def test_uv_toml_default_index_is_not_queried(tmp_path, registry):
    project(tmp_path, ["internal-demo>=1.0"])
    (tmp_path / "uv.toml").write_text('[[index]]\nurl = "https://private.invalid/simple"\ndefault = true\n')
    assert invoke(tmp_path, "-w").exit_code == 0
    registry.assert_not_called()


def test_github_release_age_cache_is_shared():
    tag = {"name": "v2.0.0", "commit": {"sha": "a" * 40}}
    cache = RegistryCache()
    with (
        patch("taze.registries.github._request_tags", return_value=[tag]) as tags,
        patch("taze.registries.github._release_dates", return_value={"v2.0.0": 1_600_000_000}) as dates,
    ):
        for current in ("v1", "v1.0.0"):
            assert (
                fetch_github_action_info(
                    "owner/example", current_version=current, maturity_period=7, cache=cache, force=True
                ).latest
                == "v2.0.0"
            )
        tags.assert_called_once()
        dates.assert_called_once()


def test_pyproject_named_poetry_dev_group_updates_correctly(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[tool.poetry.group.dev.dependencies]\nfoo = "^1.0" # keep\n')
    groups = parse_pyproject_deps(path)
    dep = groups["poetry:dev"][0]
    dep.latest, dep.bump = "2.0", "major"
    assert write_pyproject_updates(path, groups) == 1
    assert path.read_text() == '[tool.poetry.group.dev.dependencies]\nfoo = "^2.0" # keep\n'


def test_pep503_names_match_filters_and_per_package_modes(tmp_path, registry):
    path = project(tmp_path, ["Demo_Pkg>=1.0"], '[tool.taze.package_mode]\n"demo.pkg" = "newest"\n')
    registry.return_value = metadata("2.0a1")
    result = invoke(tmp_path, "-n", "demo.pkg", "-w")
    assert result.exit_code == 0
    assert "Demo_Pkg>=2.0a1" in path.read_text()


def test_declining_interactive_write_prevents_action_pinning(tmp_path, registry):
    action = workflow(tmp_path)
    before = action.read_bytes()
    with patch(
        "taze.core.resolution.fetch_github_action_info",
        return_value=ActionResolution("v1.2.0", None, None, "a" * 40),
    ):
        result = invoke(tmp_path, "-I", "--github-actions-pin", input="a\nn\n")
    assert result.exit_code == 0, result.output
    assert action.read_bytes() == before


def test_nested_uv_config_applies_to_descendants(tmp_path, registry):
    pkg = tmp_path / "pkg"
    service = pkg / "service"
    service.mkdir(parents=True)
    (pkg / "uv.toml").write_text('[[index]]\nurl = "https://private.invalid/simple"\ndefault = true\n')
    path = service / "requirements.txt"
    path.write_text("internal-demo>=1.0\n")
    before = path.read_bytes()
    result = invoke(tmp_path, "-r", "-w")
    assert result.exit_code == 0, result.output
    registry.assert_not_called()
    assert path.read_bytes() == before


@pytest.mark.parametrize("args", [(), ("--check",), ("--json",)])
def test_malformed_uv_config_fails_and_never_queries_registry(tmp_path, registry, args):
    (tmp_path / "uv.toml").write_text("[[index]")
    path = tmp_path / "requirements.txt"
    path.write_text("internal-demo>=1.0\n")
    before = path.read_bytes()
    result = invoke(tmp_path, *args)
    assert result.exit_code == 1, result.output
    assert "Failed to read source configuration" in " ".join(result.stderr.split())
    assert "uv.toml" in "".join(result.stderr.split())
    assert "already up-to-date" not in result.stdout
    registry.assert_not_called()
    assert path.read_bytes() == before


@pytest.mark.parametrize("table", ["dependencies", "dev-dependencies", "group.test.dependencies"])
def test_poetry_sources_exclude_duplicate_pep621_declarations(tmp_path, registry, table):
    path = project(
        tmp_path,
        ["Internal_Demo>=1.0", "public-demo>=1.0"],
        f'[tool.poetry.{table}]\ninternal-demo = {{ version = ">=1.0", source = "corp" }}\n'
        '[[tool.poetry.source]]\nname = "corp"\nurl = "https://private.invalid/simple"\npriority = "explicit"\n',
    )
    result = invoke(tmp_path, "-w")
    assert result.exit_code == 0, result.output
    assert [call.args[0] for call in registry.call_args_list] == ["public-demo"]
    assert tomllib.loads(path.read_text())["project"]["dependencies"] == [
        "Internal_Demo>=1.0",
        "public-demo>=2.0",
    ]


@pytest.mark.parametrize(
    "option",
    ["-ihttps://private.invalid/simple", "-i https://private.invalid/simple", "-f./wheels", "-f ./wheels"],
)
def test_requirements_short_options_are_source_aware(tmp_path, registry, option):
    path = tmp_path / "requirements.txt"
    path.write_text(f"{option}\ninternal-demo>=1.0\n")
    before = path.read_bytes()
    assert invoke(tmp_path, "-w").exit_code == 0
    registry.assert_not_called()
    assert path.read_bytes() == before


def test_recursive_uv_member_install_selects_all_workspace_packages(tmp_path, registry):
    project(tmp_path, [], '[tool.uv.workspace]\nmembers = ["packages/*"]\n')
    project(tmp_path / "packages/a", ["demo-dep>=1.0"])
    with patch("taze.core.runner.subprocess.run", return_value=type("Result", (), {"returncode": 0})()) as installer:
        result = invoke(tmp_path, "-r", "-i")
    assert result.exit_code == 0, result.output
    assert installer.call_count == 1
    assert installer.call_args.args[0] == ["uv", "sync", "--all-packages"]
    assert installer.call_args.kwargs["cwd"] == tmp_path


def test_unreferenced_nested_requirements_are_explicitly_reported_not_installed(tmp_path, registry):
    project(tmp_path, [])
    nested = tmp_path / "tools"
    nested.mkdir()
    path = nested / "requirements.txt"
    path.write_text("demo-dep>=1.0\n")
    with patch("taze.core.runner.subprocess.run") as installer:
        result = invoke(tmp_path, "-r", "--json", "-i")
    assert result.exit_code == 1, result.output
    assert "not installed automatically" in " ".join(result.stderr.split())
    assert "requirements.txt" in "".join(result.stderr.split())
    assert path.read_text().strip() == "demo-dep>=2.0"
    assert json.loads(result.stdout)
    installer.assert_not_called()


def test_pixi_metadata_takes_priority_over_requirements_fallback(tmp_path, registry):
    (tmp_path / "pixi.toml").write_text('[workspace]\nname = "demo"\n')
    (tmp_path / "requirements.txt").write_text("demo-dep>=1.0\n")
    with patch("taze.core.runner.subprocess.run", return_value=type("Result", (), {"returncode": 0})()) as installer:
        result = invoke(tmp_path, "-i")
    assert result.exit_code == 1, result.output  # pixi does not consume arbitrary requirements files
    assert installer.call_args.args[0] == ["pixi", "install"]
    assert "not installed automatically" in " ".join(result.stderr.split())


def test_requirements_only_install_preserves_each_file(tmp_path, registry):
    (tmp_path / "requirements-a.txt").write_text("demo-dep>=1.0\n")
    (tmp_path / "requirements-b.txt").write_text("other-dep>=1.0\n")
    with patch("taze.core.runner.subprocess.run", return_value=type("Result", (), {"returncode": 0})()) as installer:
        result = invoke(tmp_path, "-i")
    assert result.exit_code == 0, result.output
    assert installer.call_args.args[0] == [
        "uv",
        "pip",
        "install",
        "-r",
        "requirements-a.txt",
        "-r",
        "requirements-b.txt",
    ]


@pytest.mark.parametrize("marker", ['python_version < "3.10"', 'python_version >= "3.12" or sys_platform == "win32"'])
def test_unknown_conditional_python_target_is_not_updated(tmp_path, registry, marker):
    path = tmp_path / "requirements.txt"
    path.write_text(f"demo-dep>=1.0; {marker}\n")
    before = path.read_bytes()
    assert invoke(tmp_path, "-w").exit_code == 0
    registry.assert_not_called()
    assert path.read_bytes() == before


def test_python_marker_selects_against_project_floor_not_host(tmp_path, registry):
    path = project(tmp_path, ['demo-dep>=1.0; python_version < "3.10"'])
    # Python version compatibility should use the project floor (3.8).
    path.write_text(path.read_text().replace('name = "demo"', 'name = "demo"\nrequires-python = ">=3.8"'))
    data = metadata()
    data["releases"]["1.0"][0]["requires_python"] = ">=3.8"
    data["releases"]["2.0"][0]["requires_python"] = ">=3.10"
    registry.return_value = data
    before = path.read_bytes()
    result = invoke(tmp_path, "-w")
    assert result.exit_code == 0, result.output
    registry.assert_called_once()
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "marker",
    [
        'python_version >= "3.12"',
        '"3.11" < python_version',
        'python_full_version >= "3.12.0" and sys_platform == "win32"',
    ],
)
def test_python_marker_lower_bound_can_enable_compatible_update(tmp_path, registry, marker):
    path = project(tmp_path, [f"demo-dep>=1.0; {marker}"])
    path.write_text(path.read_text().replace('name = "demo"', 'name = "demo"\nrequires-python = ">=3.8"'))
    data = metadata()
    data["releases"]["2.0"][0]["requires_python"] = ">=3.12"
    registry.return_value = data
    result = invoke(tmp_path, "-w")
    assert result.exit_code == 0, result.output
    assert tomllib.loads(path.read_text())["project"]["dependencies"] == [f"demo-dep>=2.0; {marker}"]


def test_poetry_epoch_pin_round_trips(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[tool.poetry.dependencies]\nfoo = "1.0" # keep\n')
    groups = parse_pyproject_deps(path)
    dep = groups["poetry"][0]
    dep.latest, dep.bump = "1!2.0", "major"
    assert write_pyproject_updates(path, groups) == 1
    assert path.read_text() == '[tool.poetry.dependencies]\nfoo = "1!2.0" # keep\n'
    parsed = parse_pyproject_deps(path)["poetry"][0]
    assert parsed.raw == "foo==1!2.0"
    assert parsed.current == "1!2.0"


def test_prerelease_python_floor_does_not_skip_final_release():
    assert minimum_python(">3.12.0rc1") == Version("3.12.0")
    assert minimum_python(">3.12.0.dev1") == Version("3.12.0")
    assert minimum_python(">3.12.0") == Version("3.12.1")


def test_failed_github_release_dates_not_persisted_but_empty_success_is(tmp_path, monkeypatch):
    from taze.io.cache import load_cache, save_cache

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    tag = {"name": "v2.0.0", "commit": {"sha": "a" * 40}}
    with (
        patch("taze.registries.github._request_tags", return_value=[tag]),
        patch("taze.registries.github._request_json", return_value=None),
    ):
        cache = RegistryCache()
        result = fetch_github_action_info("owner/example", current_version="v1.0.0", maturity_period=7, cache=cache)
        assert result.latest is None
        save_cache(cache)
    key = "github-releases:owner/example"
    reopened = load_cache()
    assert key not in reopened
    with patch("taze.registries.github._request_json", return_value=[]):
        result = fetch_github_action_info("owner/example", current_version="v1.0.0", maturity_period=7, cache=reopened)
        assert result.latest == "v1.0.0"
        save_cache(reopened)
    assert load_cache()[key] == {}
    with patch(
        "taze.registries.github._request_json",
        return_value=[{"tag_name": "v2.0.0", "published_at": "2020-01-01T00:00:00Z"}],
    ):
        recovered = fetch_github_action_info(
            "owner/example", current_version="v1.0.0", maturity_period=7, cache=cache, force=True
        )
        assert recovered.latest is None  # a failing lookup is not retried within the same scan
        fresh = fetch_github_action_info(
            "owner/example",
            current_version="v1.0.0",
            maturity_period=7,
            cache=RegistryCache({"github:owner/example": [tag]}),
        )
        assert fresh.latest == "v2.0.0"


@pytest.mark.parametrize("child_requirement", [None, "<3.13"])
def test_unknown_nearest_project_floor_does_not_inherit_parent_floor(tmp_path, registry, child_requirement):
    root = project(tmp_path, [])
    root.write_text(root.read_text().replace('name = "demo"', 'name = "demo"\nrequires-python = ">=3.12"'))
    child = project(tmp_path / "child", ['demo-dep>=1.0; python_version < "3.13"'])
    if child_requirement is not None:
        child.write_text(
            child.read_text().replace('name = "demo"', f'name = "demo"\nrequires-python = "{child_requirement}"')
        )
    before = child.read_bytes()
    assert invoke(tmp_path, "-r", "-w").exit_code == 0
    registry.assert_not_called()
    assert child.read_bytes() == before


def test_child_without_python_requirement_uses_marker_floor(tmp_path, registry):
    root = project(tmp_path, [])
    root.write_text(root.read_text().replace('name = "demo"', 'name = "demo"\nrequires-python = ">=3.12"'))
    child = project(tmp_path / "child", ['demo-dep>=1.0; sys_platform == "win32" and python_version >= "3.8"'])
    data = metadata()
    data["releases"]["1.0"][0]["requires_python"] = ">=3.8"
    data["releases"]["2.0"][0]["requires_python"] = ">=3.12"
    registry.return_value = data
    before = child.read_bytes()
    assert invoke(tmp_path, "-r", "-w").exit_code == 0
    registry.assert_called_once()
    assert child.read_bytes() == before


@pytest.mark.parametrize("dates", [None, []])
def test_github_release_date_failure_sets_check_error(tmp_path, registry, dates):
    action = workflow(tmp_path)
    original = action.read_bytes()
    tags = [{"name": "v2.0.0", "commit": {"sha": "a" * 40}}]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._request_json", return_value=dates),
    ):
        result = invoke(tmp_path, "major", "--github-actions", "--check", "--maturity-period", "7", "--json", "--all")
    assert result.exit_code == (1 if dates is None else 0), result.output
    entry = json.loads(result.stdout)[str(action)]["github-actions"][0]
    assert entry["error"] is (dates is None)
    assert entry["planned_target"] is None
    assert action.read_bytes() == original


def test_github_exempt_update_does_not_need_release_dates(tmp_path, registry):
    action = workflow(tmp_path, "steps:\n  - uses: owner/example@v1.0.0\n")
    tags = [{"name": "v2.0.0", "commit": {"sha": "a" * 40}}]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._release_dates", return_value=None) as dates,
    ):
        result = invoke(
            tmp_path,
            "major",
            "--dry-run",
            "--json",
            "--maturity-period",
            "7",
            "--maturity-period-exclude",
            "owner/example@2",
            "--github-actions",
        )
    assert result.exit_code == 0, result.output
    entry = json.loads(result.stdout)[str(action)]["github-actions"][0]
    assert entry["error"] is False
    assert entry["planned_target"] == "owner/example@v2.0.0"
    dates.assert_not_called()


def test_recursive_scan_shares_worker_pool_preserving_project_targets(tmp_path, registry):
    first = project(tmp_path / "a", ["first>=1.0"])
    second = project(tmp_path / "b", ["second>=1.0"])
    first.write_text(first.read_text().replace('name = "demo"', 'name = "a"\nrequires-python = ">=3.11"'))
    second.write_text(second.read_text().replace('name = "demo"', 'name = "b"\nrequires-python = ">=3.13"'))
    barrier = Barrier(2)
    targets = {}

    def lookup(name, *, python_version, **kwargs):
        targets[name] = str(python_version)
        barrier.wait(timeout=5)
        return PypiResolution("2.0", None, None)

    with patch("taze.core.resolution.fetch_pypi_info", side_effect=lookup):
        result = invoke(tmp_path, "--recursive", "--concurrency", "2", "--json", "--dry-run")
    assert result.exit_code == 0, result.output
    assert targets == {"first": "3.11", "second": "3.13"}
    data = json.loads(result.stdout)
    assert list(data) == [str(first), str(second)]
    assert [data[str(path)]["dependencies"][0]["planned_target"] for path in (first, second)] == [
        "first>=2.0",
        "second>=2.0",
    ]


def test_warm_scan_does_not_rewrite_registry_cache(tmp_path, monkeypatch):
    from taze.io.cache import cache_path, save_cache

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    path = project(tmp_path, ["demo-dep>=1.0"])
    save_cache({"demo-dep": metadata()})
    cached = cache_path()
    stamp = time.time() - 60
    os.utime(cached, (stamp, stamp))
    before = cached.read_bytes()
    before_mtime = cached.stat().st_mtime_ns
    with patch("taze.registries.pypi._request") as lookup:
        result = invoke(tmp_path, "--json", "--dry-run")
    assert result.exit_code == 0, result.output
    lookup.assert_not_called()
    assert cached.read_bytes() == before
    assert cached.stat().st_mtime_ns == before_mtime
    assert json.loads(result.stdout)[str(path)]["dependencies"][0]["planned_target"] == "demo-dep>=2.0"

    with patch("taze.registries.pypi._request", return_value=metadata("3.0")) as lookup:
        result = invoke(tmp_path, "--json", "--dry-run", "--force")
    assert result.exit_code == 0, result.output
    lookup.assert_called_once()
    assert cached.read_bytes() != before
    assert json.loads(result.stdout)[str(path)]["dependencies"][0]["planned_target"] == "demo-dep>=3.0"
