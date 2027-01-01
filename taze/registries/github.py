"""Resolve GitHub Action versions and commit SHAs."""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import time
import urllib.request
from collections.abc import MutableMapping
from datetime import UTC, datetime
from typing import NamedTuple
from urllib.error import URLError
from urllib.parse import quote

import msgspec
from packaging.version import InvalidVersion, Version

from taze.io.cache import get_metadata
from taze.models import pad_partial_version
from taze.registries.http import is_rate_limited, retry_delay
from taze.registries.pypi import normalise_version_ranges


class _GithubCommit(msgspec.Struct):
    sha: str | None = None


class _GithubTag(msgspec.Struct):
    """Schema for one entry of the GitHub ``/repos/{repo}/tags`` response."""

    name: str | None = None
    commit: _GithubCommit | None = None


class _GithubRelease(msgspec.Struct):
    """Schema for one entry of the GitHub ``/repos/{repo}/releases`` response."""

    tag_name: str | None = None
    published_at: str | None = None
    created_at: str | None = None


class ActionResolution(NamedTuple):
    """Outcome of one GitHub Action lookup. ``latest`` is ``None`` when the request failed."""

    latest: str | None
    release_date: str | None
    current_release_date: str | None
    target_sha: str | None


rate_limit_hit = False
"""Set once GitHub answers with an exhausted quota, so the CLI can suggest a token."""

_TAGS_DECODER = msgspec.json.Decoder(list[_GithubTag], strict=False)
_RELEASES_DECODER = msgspec.json.Decoder(list[_GithubRelease], strict=False)


def fetch_github_action_info(
    repo: str,
    *,
    current_version: str | None,
    mode: str = "major",
    pre: bool = False,
    maturity_period: int = 0,
    exclude_ranges: tuple[str, ...] = (),
    include_ranges: tuple[str, ...] = (),
    maturity_exclude_ranges: tuple[str, ...] = (),
    timeout: float = 10.0,
    retries: int = 2,
    cache: MutableMapping[str, object] | None = None,
    force: bool = False,
    precise: bool = False,
) -> ActionResolution:
    """Return the best version tag and commit SHA for an action repository."""
    repo = repo.lower()
    data = get_metadata(
        cache, f"github:{repo}", lambda: _request_tags(repo, timeout=timeout, retries=max(0, retries)), force=force
    )
    if not isinstance(data, list):
        return ActionResolution(None, None, None, None)
    candidates: list[tuple[Version, str, str | None]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        tag = item.get("name")
        if not isinstance(tag, str) or not tag.lower().startswith("v"):
            continue
        version = parse_action_version(tag)
        if version is None or (not pre and version.is_prerelease):
            continue
        sha = item.get("commit", {}).get("sha") if isinstance(item.get("commit"), dict) else None
        candidates.append(
            (version, tag, sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}", sha) else None)
        )
    known_tags = {item[1]: item[2] for item in candidates}
    all_candidates = candidates.copy()

    current = parse_action_version(current_version)
    if current is not None:
        candidates = [item for item in candidates if item[0] > current]
    included = normalise_version_ranges(include_ranges)
    if included:
        candidates = [item for item in candidates if any(spec.contains(item[0], prereleases=True) for spec in included)]
    excluded = normalise_version_ranges(exclude_ranges)
    if excluded:
        candidates = [
            item for item in candidates if not any(spec.contains(item[0], prereleases=True) for spec in excluded)
        ]

    if current is not None:
        effective_mode = mode
        if mode in ("default", "stable"):
            effective_mode = "minor"
        if effective_mode == "patch":
            candidates = [
                item for item in candidates if item[0].major == current.major and item[0].minor == current.minor
            ]
        elif effective_mode == "minor":
            candidates = [item for item in candidates if item[0].major == current.major]

    mature_excluded = normalise_version_ranges(maturity_exclude_ranges)

    def needs_date(version: Version) -> bool:
        return maturity_period > 0 and not any(spec.contains(version, prereleases=True) for spec in mature_excluded)

    current_sha = known_tags.get(current_version or "")
    # Only an eligible update or a current reference that may be pinned needs
    # conclusive date evidence. An exempt version sharing the current SHA
    # already satisfies the pin's maturity policy.
    needs_release_dates = any(needs_date(version) for version, _, _ in candidates)
    if not candidates and current is not None and current_sha is not None and needs_date(current):
        needs_release_dates = not any(
            sha == current_sha and not needs_date(version) for version, _, sha in all_candidates
        )
    release_dates = (
        get_metadata(
            cache,
            f"github-releases:{repo}",
            lambda: _release_dates(repo, timeout=timeout, retries=max(0, retries)),
            force=force,
        )
        if needs_release_dates
        else {}
    )
    if not isinstance(release_dates, dict):
        return ActionResolution(None, None, None, None)
    cutoff = time.time() - maturity_period * 24 * 60 * 60

    def mature(item: tuple[Version, str, str | None]) -> bool:
        if not needs_date(item[0]):
            return True
        timestamp = release_dates.get(item[1])
        return isinstance(timestamp, (int, float)) and timestamp <= cutoff

    candidates = [item for item in candidates if mature(item)]
    if not candidates:
        # Nothing newer, but still report the current tag's SHA so callers can
        # pin an already-up-to-date reference (e.g. --github-actions-pin).
        if current is not None and not mature((current, current_version or "", current_sha)):
            # A floating tag is safe to pin only if it points to a known
            # mature release. Unknown timestamps never bypass the policy.
            current_sha = (
                current_sha
                if any(
                    sha == current_sha and sha is not None and mature((version, tag, sha))
                    for version, tag, sha in all_candidates
                )
                else None
            )
        return ActionResolution(current_version, None, None, current_sha)
    best_version, best_tag, best_sha = max(candidates, key=lambda item: item[0])
    target_tag = best_tag
    # A SHA-pinned write (pinact-style) wants the exact tag/commit, not the
    # floating major tag matching the current pin's granularity.
    if current_version and not precise:
        parts = current_version.lstrip("vV").split(".")
        desired_parts = [str(best_version.major)]
        if len(parts) >= 2:
            desired_parts.append(str(best_version.minor))
        if len(parts) >= 3:
            desired_parts.append(str(best_version.micro))
        desired = "v" + ".".join(desired_parts)
        if desired in known_tags and (not maturity_period or known_tags[desired] == best_sha):
            target_tag = desired
            best_sha = known_tags[desired] or best_sha
    return ActionResolution(
        target_tag,
        _release_date(release_dates.get(best_tag)),
        _release_date(release_dates.get(current_version or "")),
        best_sha,
    )


def parse_action_version(value: str | None) -> Version | None:
    """Parse a version tag supported by GitHub Actions references."""
    if not value:
        return None
    value = value.lstrip("vV")
    if not re.fullmatch(r"\d+(?:\.\d+){0,2}(?:[-+][A-Za-z0-9.-]+)?", value):
        return None
    try:
        return Version(pad_partial_version(value))
    except InvalidVersion:
        return None


def _request_tags(repo: str, *, timeout: float, retries: int) -> list[dict] | None:
    tags: list[dict] = []
    for page in range(1, 6):
        data = _request_json(
            f"https://api.github.com/repos/{quote(repo, safe='/')}/tags?per_page=100&page={page}",
            timeout=timeout,
            retries=retries,
            decoder=_TAGS_DECODER,
        )
        if not data:
            break
        tags.extend(data)
        if len(data) < 100:
            break
    return tags or None


def _release_dates(repo: str, *, timeout: float, retries: int) -> dict[str, float] | None:
    data = _request_json(
        f"https://api.github.com/repos/{quote(repo, safe='/')}/releases?per_page=100",
        timeout=timeout,
        retries=retries,
        decoder=_RELEASES_DECODER,
    )
    if data is None:
        return None
    result: dict[str, float] = {}
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("tag_name"), str):
            continue
        published = item.get("published_at")
        if not isinstance(published, str):
            continue
        try:
            result[item["tag_name"]] = datetime.fromisoformat(published).timestamp()
        except (OverflowError, ValueError):
            continue
    return result


def _release_date(timestamp: float | None) -> str | None:
    return datetime.fromtimestamp(timestamp, tz=UTC).date().isoformat() if timestamp is not None else None


def _request_json(url: str, *, timeout: float, retries: int, decoder: msgspec.json.Decoder) -> list[dict] | None:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "taze"}
    token = _github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = decoder.decode(response.read())
            return msgspec.to_builtins(data)
        except (URLError, OSError, ValueError, msgspec.DecodeError, msgspec.ValidationError) as error:
            if is_rate_limited(error):
                global rate_limit_hit
                rate_limit_hit = True
                return None
            delay = retry_delay(error, attempt)
            if delay is None or attempt >= retries:
                return None
            time.sleep(delay)
    return None


def _github_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or _gh_cli_token()


@functools.cache
def _gh_cli_token() -> str | None:
    """Ask the ``gh`` CLI for a token once per process; it is spawned from every worker thread otherwise."""
    if not shutil.which("gh"):
        return None
    try:
        result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=False, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None
