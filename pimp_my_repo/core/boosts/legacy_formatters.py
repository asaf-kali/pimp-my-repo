"""Replace black and isort with ruff.

Running black/isort after ruff format moves `# noqa` comments off the lines ruff reports,
so the suppression baseline breaks the next time the repo's own formatting recipe runs.
"""

import re
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from pathlib import Path

    from pimp_my_repo.core.tools.pyproject import PyProjectController
    from pimp_my_repo.core.tools.uv import UvController

LEGACY_FORMATTERS = ("black", "isort")

_JUSTFILE = "justfile"
_PRE_COMMIT_CONFIG = ".pre-commit-config.yaml"

# A justfile recipe line invoking black or isort, optionally behind a runner prefix such as
# `{{ run }} `, `uv run `, `poetry run --no-sync ` or `python -m `.
_JUSTFILE_COMMAND_RE = re.compile(
    r"^(?P<prefix>[ \t]+[@-]?"
    r"(?:\{\{[^}]*\}\}[ \t]+|(?:uv|poetry|pdm|pipenv|hatch)[ \t]+run[ \t]+(?:--?\S+[ \t]+)*|python3?[ \t]+-m[ \t]+)*)"
    r"(?P<tool>black|isort)(?:\[\w+\])?(?P<args>(?:[ \t].*)?)$",
    re.MULTILINE,
)
_CHECK_FLAGS = ("--check", "--check-only", "--diff")
# A pre-commit `- repo:` entry pointing at black or isort (including black's mirror repo).
_PRE_COMMIT_REPO_RE = re.compile(r"^(?P<indent>[ \t]*)-[ \t]+repo:[ \t]*\S*/(?:black|isort)[\w.-]*[ \t]*$")


class LegacyFormattersReplacer:
    """Remove black/isort dependencies and config, and point their commands at ruff."""

    def __init__(self, *, repo_path: Path, pyproject: PyProjectController, uv: UvController) -> None:
        self.repo_path = repo_path
        self.pyproject = pyproject
        self.uv = uv

    def replace(self) -> bool:
        """Replace black and isort with ruff. Return True if anything changed."""
        changed = self._remove_dependencies()
        changed = self._remove_tool_sections() or changed
        changed = self._rewrite_justfile() or changed
        changed = self._remove_pre_commit_repos() or changed
        if changed:
            logger.info("Replaced black/isort with ruff")
        return changed

    def _remove_dependencies(self) -> bool:
        removals = _find_dependency_locations(self.pyproject.read())
        for package, location_args in removals:
            logger.info(f"Removing [{package}] ({' '.join(location_args)})...")
            self.uv.exec("remove", "--no-sync", *location_args, package)
        return bool(removals)

    def _remove_tool_sections(self) -> bool:
        data = self.pyproject.read()
        tool_section: Any = data.get("tool")
        if not isinstance(tool_section, dict):
            return False
        present = [name for name in LEGACY_FORMATTERS if name in tool_section]
        for name in present:
            del tool_section[name]
        if present:
            self.pyproject.write(data)
        return bool(present)

    def _rewrite_justfile(self) -> bool:
        justfile_path = self.repo_path / _JUSTFILE
        if not justfile_path.exists():
            return False
        content = justfile_path.read_text(encoding="utf-8")
        new_content = _dedupe_ruff_lines(_JUSTFILE_COMMAND_RE.sub(_to_ruff_command, content))
        if new_content == content:
            return False
        justfile_path.write_text(new_content, encoding="utf-8")
        return True

    def _remove_pre_commit_repos(self) -> bool:
        config_path = self.repo_path / _PRE_COMMIT_CONFIG
        if not config_path.exists():
            return False
        content = config_path.read_text(encoding="utf-8")
        new_content = _drop_pre_commit_repos(content)
        if new_content == content:
            return False
        config_path.write_text(new_content, encoding="utf-8")
        return True


def _find_dependency_locations(data: Any) -> list[tuple[str, list[str]]]:  # noqa: ANN401
    """Return (package, uv remove location args) for each black/isort dependency entry."""
    locations: list[tuple[str, list[str]]] = []
    for group, deps in data.get("dependency-groups", {}).items():
        locations += [(name, ["--group", group]) for name in _legacy_names(deps)]
    for extra, deps in data.get("project", {}).get("optional-dependencies", {}).items():
        locations += [(name, ["--optional", extra]) for name in _legacy_names(deps)]
    dev_deps = data.get("tool", {}).get("uv", {}).get("dev-dependencies", [])
    locations += [(name, ["--dev"]) for name in _legacy_names(dev_deps)]
    return locations


def _legacy_names(deps: Any) -> list[str]:  # noqa: ANN401
    names = [re.split(r"[>=<!~;@\s\[]", dep)[0].lower() for dep in deps if isinstance(dep, str)]
    return [name for name in names if name in LEGACY_FORMATTERS]


def _to_ruff_command(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    is_check = any(flag in match.group("args").split() for flag in _CHECK_FLAGS)
    if match.group("tool") == "black":
        return f"{prefix}ruff format --check" if is_check else f"{prefix}ruff format"
    return f"{prefix}ruff check --select I" if is_check else f"{prefix}ruff check --select I --fix"


def _dedupe_ruff_lines(content: str) -> str:
    """Drop a rewritten line that repeats the line right above it (e.g. two `ruff format` lines)."""
    lines = content.splitlines(keepends=True)
    kept = [line for i, line in enumerate(lines) if i == 0 or "ruff " not in line or line != lines[i - 1]]
    return "".join(kept)


def _drop_pre_commit_repos(content: str) -> str:
    kept: list[str] = []
    skip_indent: int | None = None
    for line in content.splitlines(keepends=True):
        indent = len(line) - len(line.lstrip())
        if skip_indent is not None and (not line.strip() or indent > skip_indent):
            continue
        skip_indent = None
        match = _PRE_COMMIT_REPO_RE.match(line.rstrip("\n"))
        if match:
            skip_indent = len(match.group("indent"))
            continue
        kept.append(line)
    return "".join(kept)
