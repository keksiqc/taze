"""Read and update GitHub Actions references in YAML files."""

from __future__ import annotations

import re
from pathlib import Path

from taze.io.edits import Change, FileEdit
from taze.models import DepInfo
from taze.registries.github import parse_action_version


_ACTION_LINE = re.compile(
    r"^(?P<prefix>\s*(?:-\s*)?(?:uses|['\"]uses['\"])\s*:\s*)(?P<quote>['\"]?)(?P<value>[^'\"\s#]+)(?P=quote)(?P<comment>\s+#.*)?(?P<trailing>[^\S\r\n]*)$",
)
_VERSION_RE = re.compile(r"\bv?\d+(?:\.\d+){0,2}(?:[-+][A-Za-z0-9.-]+)?\b", re.IGNORECASE)
_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)


def is_action_file(path: Path) -> bool:
    relative = path.as_posix()
    return (
        re.search(r"(?:^|/)\.github/workflows/[^/]+\.ya?ml$", relative) is not None
        or re.search(r"(?:^|/)\.github/actions/(?:.*/)?action\.ya?ml$", relative) is not None
        or bool(re.search(r"(?:^|/)action\.ya?ml$", relative))
    )


def parse_actions(path: Path) -> list[DepInfo]:
    """Parse versioned ``uses:`` entries without reserialising the YAML file."""
    lines = path.read_text(encoding="utf-8").splitlines()

    result: list[DepInfo] = []
    for line_number, line in enumerate(lines, 1):
        match = _ACTION_LINE.match(line)
        if not match:
            continue
        parsed = _parse_reference(match.group("value"), match.group("comment"))
        if not parsed:
            continue
        repo, subpath, version, style, sha = parsed
        result.append(
            DepInfo(
                raw=match.group("value"),
                name=repo.lower(),
                current=version,
                operator=None,
                line_number=line_number,
                source="github-actions",
                action_repo=repo,
                action_subpath=subpath,
                action_style=style,
                action_sha=sha,
            ),
        )
    return result


def _parse_reference(value: str, comment: str | None) -> tuple[str, str, str, str, str | None] | None:
    if value.startswith(("./", "../", "docker://")) or "@" not in value:
        return None
    target, ref = value.rsplit("@", 1)
    parts = target.split("/")
    if len(parts) < 2 or not all(parts[:2]):
        return None
    repo = "/".join(parts[:2])
    subpath = "/" + "/".join(parts[2:]) if len(parts) > 2 else ""

    if _SHA_RE.fullmatch(ref):
        match = _VERSION_RE.search(comment or "")
        if not match:
            return None
        return repo, subpath, _version_tag(match.group()), "sha", ref
    if not ref.lower().startswith("v") or parse_action_version(ref) is None:
        return None
    return repo, subpath, ref, "tag", None


def _version_tag(value: str) -> str:
    return value if value.lower().startswith("v") else f"v{value}"


def plan_action_updates(
    path: Path,
    infos: list[DepInfo],
    *,
    mode: str = "major",
    style: str = "auto",
    pin_unchanged: bool = False,
) -> FileEdit:
    """Plan action edits while preserving YAML whitespace and descriptive comments."""
    before = path.read_bytes()
    lines = before.decode("utf-8").splitlines(keepends=True)
    changes: list[Change] = []
    for info in infos:
        if info.line_number is None or not info.latest or info.fetch_error:
            continue
        effective = info.action_style if style == "auto" else style
        if not info.is_shown(mode) and not (pin_unchanged and is_pinnable(info, style)):
            continue
        index = info.line_number - 1
        if not 0 <= index < len(lines):
            continue
        match = _ACTION_LINE.match(lines[index].rstrip("\r\n"))
        if not match or match.group("value") != info.raw:
            continue
        if effective == "sha":
            reference = info.action_target_sha
            if not reference or not _SHA_RE.fullmatch(reference):
                continue
            comment = match.group("comment") or ""
            if info.action_style == "sha" and (version := _VERSION_RE.search(comment)):
                comment = comment[: version.start()] + info.latest + comment[version.end() :]
            elif comment:
                # Put a version first, retaining the descriptive comment.
                comment = f"  # {info.latest} {comment.lstrip()}"
            else:
                comment = f"  # {info.latest}"
        else:
            reference = info.latest
            comment = match.group("comment") or ""
            if info.action_style == "sha" and (version := _VERSION_RE.search(comment)):
                comment = comment[: version.start()] + comment[version.end() :]
                if not comment.strip(" #"):
                    comment = ""
        value = f"{info.action_repo}{info.action_subpath}@{reference}"
        ending = lines[index][len(lines[index].rstrip("\r\n")) :]
        updated = (
            f"{match.group('prefix')}{match.group('quote')}{value}{match.group('quote')}{comment or ''}"
            f"{match.group('trailing')}{ending}"
        )
        if updated != lines[index]:
            lines[index] = updated
            changes.append(Change(info.declaration, value))
    return FileEdit(path, before, "".join(lines).encode("utf-8"), tuple(changes))


def write_action_updates(
    path: Path,
    infos: list[DepInfo],
    *,
    mode: str = "major",
    style: str = "auto",
    pin_unchanged: bool = False,
) -> int:
    edit = plan_action_updates(path, infos, mode=mode, style=style, pin_unchanged=pin_unchanged)
    edit.apply()
    return edit.count


def is_pinnable(info: DepInfo, style: str) -> bool:
    """Whether ``--github-actions-pin`` would convert this tag reference to a SHA.

    That is worth doing even when the action is already up to date (pinact
    style), so it is not a version bump the writer may skip.
    """
    effective = info.action_style if style == "auto" else style
    return info.source == "github-actions" and effective == "sha" and info.action_style != "sha"
