from __future__ import annotations

from unittest.mock import patch

import pytest

from taze.registries import github
from taze.registries.github import fetch_github_action_info


def test_floating_major_tag_is_not_rewritten_in_default_mode() -> None:
    tags = [
        {"name": "v3", "commit": {"sha": "0" * 40}},
        {"name": "v3.6.0", "commit": {"sha": "1" * 40}},
    ]
    with patch("taze.registries.github._request_tags", return_value=tags):
        latest, _, _, _ = fetch_github_action_info("actions/checkout", current_version="v3", mode="default")
    assert latest == "v3"


def test_action_resolution_honours_mode() -> None:
    tags = [
        {"name": "v4", "commit": {"sha": "0" * 40}},
        {"name": "v4.1.0", "commit": {"sha": "1" * 40}},
        {"name": "v5", "commit": {"sha": "2" * 40}},
    ]
    with patch("taze.registries.github._request_tags", return_value=tags):
        latest, _, _, _ = fetch_github_action_info("actions/checkout", current_version="v4.0.0", mode="minor")
    assert latest == "v4.1.0"


def test_gh_cli_token_is_looked_up_once(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    github._gh_cli_token.cache_clear()
    runs = []
    monkeypatch.setattr(github.shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(
        github.subprocess, "run", lambda *a, **k: runs.append(a) or type("R", (), {"stdout": "tok\n"})()
    )
    assert github._github_token() == "tok"
    assert github._github_token() == "tok"
    assert len(runs) == 1
    github._gh_cli_token.cache_clear()


def test_rate_limit_is_final_and_flagged(monkeypatch) -> None:
    import io
    from email.message import Message
    from urllib.error import HTTPError

    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(github, "rate_limit_hit", False)
    calls = []

    def limited(request, timeout=None):
        calls.append(request)
        headers = Message()
        headers["X-RateLimit-Remaining"] = "0"
        raise HTTPError(request.full_url, 403, "Forbidden", headers, io.BytesIO(b""))

    with patch("urllib.request.urlopen", side_effect=limited), patch("time.sleep") as mock_sleep:
        result = fetch_github_action_info("actions/checkout", current_version="v4", retries=2)

    assert result == (None, None, None, None)
    assert len(calls) == 1
    mock_sleep.assert_not_called()
    assert github.rate_limit_hit is True
    monkeypatch.setattr(github, "rate_limit_hit", False)


@pytest.mark.parametrize("filters", [{"exclude_ranges": ("1.2",)}, {"include_ranges": ("1.1",)}])
def test_release_dates_skipped_for_candidates_filtered_before_maturity(filters):
    tags = [
        {"name": "v1.0.0", "commit": {"sha": "0" * 40}},
        {"name": "v1.1.0", "commit": {"sha": "1" * 40}},
        {"name": "v1.2.0", "commit": {"sha": "2" * 40}},
        {"name": "v2.0.0", "commit": {"sha": "3" * 40}},
    ]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._release_dates", return_value=None) as dates,
    ):
        result = fetch_github_action_info(
            "owner/example",
            current_version="v1.0.0",
            mode="minor",
            maturity_period=7,
            maturity_exclude_ranges=("1.1",),
            **filters,
        )
    assert result.latest == "v1.1.0"
    dates.assert_not_called()


def test_mixed_maturity_candidates_still_require_dates():
    tags = [
        {"name": "v2.0.0", "commit": {"sha": "a" * 40}},
        {"name": "v3.0.0", "commit": {"sha": "b" * 40}},
    ]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._release_dates", return_value=None) as dates,
    ):
        result = fetch_github_action_info(
            "owner/example",
            current_version="v1.0.0",
            maturity_period=7,
            maturity_exclude_ranges=("2",),
        )
    assert result.latest is None
    dates.assert_called_once()


def test_current_floating_pin_still_needs_maturity_validation():
    tags = [
        {"name": "v1", "commit": {"sha": "a" * 40}},
        {"name": "v1.1.0", "commit": {"sha": "a" * 40}},
    ]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._release_dates", return_value=None) as dates,
    ):
        result = fetch_github_action_info(
            "owner/example", current_version="v1", mode="patch", maturity_period=7, precise=True
        )
    assert result.latest is None
    dates.assert_called_once()


def test_current_pin_with_exempt_alias_does_not_need_dates():
    tags = [
        {"name": "v1", "commit": {"sha": "a" * 40}},
        {"name": "v1.1.0", "commit": {"sha": "a" * 40}},
    ]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._release_dates", return_value=None) as dates,
    ):
        result = fetch_github_action_info(
            "owner/example",
            current_version="v1",
            mode="patch",
            maturity_period=7,
            maturity_exclude_ranges=("1.1",),
            precise=True,
        )
    assert result.latest == "v1"
    assert result.target_sha == "a" * 40
    dates.assert_not_called()


def test_no_eligible_update_or_pinnable_reference_skips_release_dates():
    tags = [{"name": "v2.0.0", "commit": {"sha": "a" * 40}}]
    with (
        patch("taze.registries.github._request_tags", return_value=tags),
        patch("taze.registries.github._release_dates", return_value=None) as dates,
    ):
        result = fetch_github_action_info("owner/example", current_version="v1", mode="minor", maturity_period=7)
    assert result == ("v1", None, None, None)
    dates.assert_not_called()
