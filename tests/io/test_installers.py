from __future__ import annotations

import pytest

from taze.io.installers import install_command, plan_installation


class TestInstallCommand:
    def test_prefers_uv_lock(self, tmp_path) -> None:
        (tmp_path / "uv.lock").touch()
        assert install_command(tmp_path) == ["uv", "sync"]

    def test_detects_poetry(self, tmp_path) -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.poetry]\nname = 'demo'\n")
        assert install_command(tmp_path) == ["poetry", "install"]

    def test_detects_pdm(self, tmp_path) -> None:
        (tmp_path / "pdm.lock").touch()
        assert install_command(tmp_path) == ["pdm", "install"]

    def test_detects_pixi(self, tmp_path) -> None:
        (tmp_path / "pixi.toml").touch()
        assert install_command(tmp_path) == ["pixi", "install"]

    def test_installs_requirements_without_pyproject(self, tmp_path) -> None:
        (tmp_path / "requirements-dev.txt").touch()
        assert install_command(tmp_path) == ["uv", "pip", "install", "-r", "requirements-dev.txt"]


@pytest.mark.parametrize("members", ["./packages/*", "packages/*"])
def test_workspace_patterns_group_members_but_not_standalone_projects(tmp_path, members):
    root = tmp_path / "pyproject.toml"
    root.write_text(f'[tool.uv.workspace]\nmembers = ["{members}"]\nexclude = ["./packages/excluded"]\n')
    changed = []
    for rel in ("packages/member", "packages/team", "packages/excluded", "packages/team/nested"):
        manifest = tmp_path / rel / "pyproject.toml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("[project]\n")
        changed.append(manifest)
    plan = plan_installation(tuple(changed), tmp_path)
    assert dict(plan.commands) == {
        tmp_path: ["uv", "sync", "--all-packages"],
        tmp_path / "packages/excluded": ["uv", "sync"],
        tmp_path / "packages/team/nested": ["uv", "sync"],
    }


def test_workspace_recursive_glob_matches_nested_members(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["./packages/**/member", "packages/group/excluded"]\nexclude = ["packages/group/ignored/../excluded"]\n'
    )
    changed = []
    for rel in ("packages/member", "packages/group/member", "packages/group/excluded"):
        manifest = tmp_path / rel / "pyproject.toml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("[project]\n")
        changed.append(manifest)
    assert dict(plan_installation(tuple(changed), tmp_path).commands) == {
        tmp_path: ["uv", "sync", "--all-packages"],
        tmp_path / "packages/group/excluded": ["uv", "sync"],
    }
