"""Ruff boost implementation."""

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from loguru import logger
from tomlkit import TOMLDocument, array, table

from pimp_my_repo.core.boosts.base import Boost, BoostSkipped
from pimp_my_repo.core.boosts.legacy_formatters import LegacyFormattersReplacer
from pimp_my_repo.core.tools.pyproject import PyProjectNotFoundError

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

    from pimp_my_repo.core.tools.subprocess import CommandResult

_MAX_RUFF_ITERATIONS = 10
_RUFF_PACKAGE = "ruff>=0.1.0,<0.16"  # 0.1.0+: --output-format; upper-bound: bump after validating new minor

# Matches ruff's deprecation warning lines, e.g.:  "  - 'select' -> 'lint.select'"
_RUFF_DEPRECATED_KEY_RE = re.compile(r"^\s+-\s+'([^']+)'\s+->\s+'lint\.[^']+'", re.MULTILINE)

# Rules that must never be suppressed via noqa:
# - ERA001: treats the noqa comment itself as commented-out code → oscillation loop.
# - RUF100: "unused noqa directive" — fired on file-level `
#   Adding `# no-qa: RUF100` to such lines doesn't suppress RUF100 (the file-level
#   directive is still unused), causing an infinite oscillation loop.
#   Both codes are added to ruff's ignore list in the config instead.
_UNSUPPRESSIBLE_CODES: frozenset[str] = frozenset({"ERA001", "RUF100"})

# Always ignored (see _ensure_ruff_config for why each is needed).
_BASE_IGNORES: frozenset[str] = frozenset({"ERA001", "RUF100", "COM812", "ISC001"})
# Strict mode keeps the docstring rules, so pick one of each conflicting pair explicitly.
_STRICT_IGNORES: frozenset[str] = frozenset({"D203", "D212"})
# Default (non-strict) mode: rules that mostly add noise to a suppression baseline.
# D: docstrings everywhere; CPY001: copyright header in every file.
_RELAXED_IGNORES: frozenset[str] = frozenset({"D", "CPY001"})
# Default (non-strict) mode: rules that don't fit test code (assert, magic values in assertions).
_RELAXED_TEST_GLOBS: frozenset[str] = frozenset({"**/tests/**", "**/test_*.py"})
_RELAXED_TEST_IGNORES: frozenset[str] = frozenset({"S101", "PLR2004"})


class ViolationLocation(NamedTuple):
    """A single violation location: file path and line number."""

    filepath: str
    lineno: int


type ErrorCodes = set[str]
type ViolationsByLocation = dict[ViolationLocation, ErrorCodes]
type LineViolations = dict[int, ErrorCodes]
type ViolationsByFile = dict[str, LineViolations]

# To avoid this project's ruff confusion, we will address the noqa comments as no-qa.
# Matches no-qa annotations case-insensitively, with or without a colon, with optional dash.
# Handles: `# no-qa: F401`, `# no-qa: F401`, `# NO-QA isort:skip`, bare `# no-qa`.
_NOQA_RE = re.compile(r"#\s*noqa\b\s*:?\s*([^#\n]*)", re.IGNORECASE)
# Matches valid ruff rule codes: 1-4 uppercase letters followed by digits.
_RUFF_CODE_RE = re.compile(r"\b([A-Z]{1,4}\d+)\b")
_TYPE_IGNORE_RE = re.compile(r"# type: ignore(?:\[([^\]]*)\])?")
# A file-level blanket exemption with no rule codes, e.g. `# flake8: noqa` or `# ruff: noqa`,
# optionally followed by another comment (such as a previously added `# no-qa: PGH004`).
_BLANKET_FILE_NOQA_RE = re.compile(r"^\s*#\s*(?:flake8|ruff)\s*:\s*noqa\s*(?:#.*)?$", re.IGNORECASE)
_BLANKET_NOQA_CODE = "PGH004"


class RuffBoost(Boost):
    """Boost for integrating Ruff linter and formatter."""

    def apply(self) -> None:
        """Add ruff, configure it, auto-format, then suppress all check violations."""
        self._verify_uv_present()
        self._verify_pyproject_present()
        if not self.skip_config:
            self._configure_ruff()
        self.run_suppress_iterations()

    def _configure_ruff(self) -> None:
        self._replace_legacy_formatters()
        if not self.pyproject.is_package_in_deps("ruff"):
            self.uv.add_package(_RUFF_PACKAGE, group="lint")
            self.uv.sync_group("lint")
        logger.info("Configuring [tool.ruff.lint] select = ['ALL'] in pyproject.toml...")
        pyproject_data = self.pyproject.read()
        pyproject_data = self._migrate_deprecated_ruff_config(pyproject_data)
        pyproject_data = self._ensure_ruff_config(pyproject_data)
        self.pyproject.write(pyproject_data)
        self.git.commit("🔧 Configure ruff", no_verify=True)

    def _replace_legacy_formatters(self) -> None:
        """Replace black/isort with ruff: they reformat after ruff and move noqa comments."""
        replacer = LegacyFormattersReplacer(repo_path=self.repo_path, pyproject=self.pyproject, uv=self.uv)
        if replacer.replace():
            self.git.commit("🔥 Replace black and isort with ruff", no_verify=True)

    def commit_message(self) -> str:
        """Generate commit message for Ruff boost."""
        return "✅ Silence ruff violations"

    def run_suppress_iterations(self) -> bool:
        """Run ruff check + noqa suppression iterations, re-formatting after each.

        Returns True if any violations were found and suppressed.
        Called by other boosts after modifying files, to restore ruff stability.
        """
        had_violations = False
        for iteration in range(1, _MAX_RUFF_ITERATIONS + 1):
            logger.info(f"Running ruff (iteration {iteration}/{_MAX_RUFF_ITERATIONS})...")
            self._run_ruff_format()
            if not self._suppress_violations_iteration():
                break
            had_violations = True
        return had_violations

    def _migrate_deprecated_ruff_config(self, data: TOMLDocument) -> TOMLDocument:
        """Move deprecated top-level [tool.ruff] lint settings to [tool.ruff.lint] (best-effort).

        Runs ruff and parses its own deprecation warnings to discover which keys to move —
        no hardcoded list to maintain, automatically correct for any ruff version.
        """
        try:
            result = self._run_ruff_check(output_format=None)
            keys_to_move = _RUFF_DEPRECATED_KEY_RE.findall(result.stderr or "")
            if not keys_to_move:
                return data
            tool_section: Any = data.get("tool", {})
            ruff_section: Any = tool_section.get("ruff")
            if not isinstance(ruff_section, dict):
                return data
            if "lint" not in ruff_section:
                ruff_section["lint"] = table()
            lint_section: Any = ruff_section["lint"]
            moved: list[str] = []
            for key in keys_to_move:
                if key not in ruff_section:
                    continue
                value = ruff_section[key]
                if key not in lint_section:
                    lint_section[key] = value
                    moved.append(key)
                del ruff_section[key]
            if moved:
                logger.info(f"Migrated deprecated ruff config to [tool.ruff.lint]: {moved}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not migrate deprecated ruff config, continuing: {e}")
        return data

    def _verify_uv_present(self) -> None:
        try:
            result = self.uv.exec("--version", check=False)
            if result.returncode != 0:
                msg = "uv is not available"
                raise BoostSkipped(msg)
        except (FileNotFoundError, OSError) as exc:
            msg = "uv is not installed"
            raise BoostSkipped(msg) from exc

    def _verify_pyproject_present(self) -> None:
        try:
            self.pyproject.verify_present()
        except PyProjectNotFoundError as exc:
            msg = "No pyproject.toml found"
            raise BoostSkipped(msg) from exc

    def _run_ruff_format(self) -> CommandResult:
        logger.debug("Running ruff format...")
        return self.uv.exec("run", "--no-sync", "ruff", "format", ".", check=False, log_on_error=False)

    def _run_ruff_check(self, output_format: str | None = "json") -> CommandResult:
        logger.debug("Running ruff check...")
        args = ["run", "--no-sync", "ruff", "check", "."]
        if output_format:
            args.extend(["--output-format", output_format])
        return self.uv.exec(*args, check=False, log_on_error=False)

    def _ensure_ruff_config(self, data: TOMLDocument) -> TOMLDocument:
        if "tool" not in data:
            data["tool"] = table()
        tool_section: Any = data["tool"]
        if "ruff" not in tool_section:
            tool_section["ruff"] = table()
        ruff_section: Any = tool_section["ruff"]
        ruff_section["line-length"] = 120
        if "lint" not in ruff_section:
            ruff_section["lint"] = table()
        lint_section: Any = ruff_section["lint"]
        lint_section["select"] = ["ALL"]
        # ERA001: adding `# no-qa: ERA001` itself gets flagged as commented-out code.
        # RUF100: "unused noqa" fires on pre-existing `
        #   inline `# no-qa: RUF100` doesn't suppress it → oscillation loop.
        # COM812, ISC001: conflict with ruff formatter, causing format/check oscillation.
        # D203, D212 (strict only): incompatible with D211/D213 (ruff picks one but warns; be explicit).
        ignore_array = array()
        ignore_array.multiline(True)  # noqa: FBT003
        for code in sorted(_BASE_IGNORES | (_STRICT_IGNORES if self.strict else _RELAXED_IGNORES)):
            ignore_array.append(code)
        lint_section["ignore"] = ignore_array
        if not self.strict:
            _add_per_file_ignores(lint_section, globs=_RELAXED_TEST_GLOBS, codes=_RELAXED_TEST_IGNORES)
        return data

    def _parse_ruff_output(self, result: CommandResult) -> ViolationsByLocation:
        """Parse a ruff check result, logging output at TRACE level on JSON parse failure."""
        try:
            return self._parse_violations(result.stdout)
        except RuntimeError:
            result.log_output(level="TRACE")
            raise

    def _parse_violations(self, output: str) -> ViolationsByLocation:
        """Parse ruff JSON output into {ViolationLocation: {rule_codes}}, using noqa_row."""
        violations: ViolationsByLocation = {}
        try:
            raw_violations = json.loads(output)
        except (json.JSONDecodeError, ValueError) as e:
            msg = "ruff check produced non-JSON output — ruff may have failed to start"
            raise RuntimeError(msg) from e

        for raw in raw_violations:
            code: str = raw.get("code", "")
            if code in _UNSUPPRESSIBLE_CODES:
                continue
            noqa_row: int | None = raw.get("noqa_row")
            if noqa_row is None:
                continue
            key = ViolationLocation(filepath=raw["filename"], lineno=noqa_row)
            violations.setdefault(key, set()).add(code)

        return violations

    def _apply_noqa(self, violations: ViolationsByLocation) -> None:
        """Insert or merge # noqa: CODES on each violating line."""
        by_file: ViolationsByFile = {}
        for location, codes in violations.items():
            by_file.setdefault(location.filepath, {})[location.lineno] = codes

        for filepath, line_violations in by_file.items():
            self._apply_noqa_to_file(filepath=filepath, line_violations=line_violations)

    def _apply_noqa_to_file(self, *, filepath: str, line_violations: LineViolations) -> None:
        full_path = self.repo_path / filepath
        if not full_path.exists():
            logger.warning(f"File not found, skipping: {full_path}")
            return

        lines = full_path.read_text(encoding="utf-8").splitlines(keepends=True)
        for lineno, codes in sorted(line_violations.items()):
            idx = lineno - 1
            if idx < 0:
                continue
            if idx >= len(lines):
                # File is shorter than expected (e.g. an empty __init__.py);
                # prepend a noqa comment so ruff can see the suppression.
                lines.insert(0, f"# noqa: {', '.join(sorted(codes))}\n")
            else:
                lines[idx] = _merge_noqa(raw_line=lines[idx], codes=codes)

        logger.trace(f"Writing 'noqa' comments to {filepath} in lines: {sorted(line_violations.keys())}")
        full_path.write_text("".join(lines), encoding="utf-8")

    def _suppress_violations_iteration(self) -> bool:
        """Run one ruff-check-then-noqa cycle. Returns True if another iteration is needed."""
        result = self._run_ruff_check()

        if result.returncode == 0:
            logger.info("ruff check passed with no violations")
            return False

        if self._convert_blanket_file_noqa(result.stdout):
            return True
        excluded = self._exclude_syntax_error_files(result.stdout)
        violations = self._parse_ruff_output(result)
        if not violations and not excluded:
            logger.info("No parseable violations found; stopping")
            return False

        if violations:
            logger.info(f"Found {len(violations)} violations, applying noqa comments...")
            self._apply_noqa(violations)
        return True

    def _convert_blanket_file_noqa(self, output: str) -> bool:
        """Replace file-level `# flake8: noqa` / `# ruff: noqa` lines with per-file-ignores = ["ALL"].

        Ruff flags these with PGH004, and an inline `# no-qa: PGH004` on the same line is read as
        part of the file-level directive, so it can never be suppressed. Moving the exemption to
        config keeps the file fully exempt, as it was. Returns True if any file was converted.
        """
        converted: set[str] = set()
        for rel_path, row in self._parse_code_locations(output, code=_BLANKET_NOQA_CODE):
            if self._remove_blanket_noqa_line(rel_path, row):
                converted.add(rel_path)
        if not converted:
            return False
        logger.info(f"Moving file-level blanket noqa to per-file-ignores: {sorted(converted)}")
        data = self.pyproject.read()
        tool_section: Any = data.setdefault("tool", table())
        ruff_section: Any = tool_section.setdefault("ruff", table())
        lint_section: Any = ruff_section.setdefault("lint", table())
        _add_per_file_ignores(lint_section, globs=converted, codes={"ALL"})
        self.pyproject.write(data)
        return True

    def _remove_blanket_noqa_line(self, rel_path: str, row: int) -> bool:
        full_path = self.repo_path / rel_path
        if not full_path.exists():
            return False
        lines = full_path.read_text(encoding="utf-8").splitlines(keepends=True)
        if not 0 < row <= len(lines) or not _BLANKET_FILE_NOQA_RE.match(lines[row - 1]):
            return False
        del lines[row - 1]
        full_path.write_text("".join(lines), encoding="utf-8")
        return True

    def _parse_code_locations(self, output: str, *, code: str) -> list[tuple[str, int]]:
        """Return (relative path, row) for each violation of ``code`` in ruff JSON output."""
        try:
            raw_violations = json.loads(output)
        except json.JSONDecodeError, ValueError:
            return []
        locations: list[tuple[str, int]] = []
        for v in raw_violations:
            if v.get("code") != code:
                continue
            row = (v.get("location") or {}).get("row")
            if isinstance(row, int):
                locations.append((self._relative_path(v.get("filename", "")), row))
        return locations

    def _relative_path(self, abs_path: str) -> str:
        try:
            return str(Path(abs_path).relative_to(self.repo_path))
        except ValueError:
            return abs_path

    def _parse_syntax_error_files(self, output: str) -> set[str]:
        """Extract relative paths of files with syntax errors from ruff JSON output."""
        files: set[str] = set()
        try:
            raw_violations = json.loads(output)
        except json.JSONDecodeError, ValueError:
            return files
        for v in raw_violations:
            if v.get("code") != "invalid-syntax":
                continue
            abs_path = v.get("filename", "")
            try:
                rel_path = str(Path(abs_path).relative_to(self.repo_path))
            except ValueError:
                rel_path = abs_path
            files.add(rel_path)
        return files

    def _exclude_syntax_error_files(self, output: str) -> bool:
        """Add files with syntax errors to [tool.ruff.exclude]. Returns True if any added."""
        files = self._parse_syntax_error_files(output)
        if not files:
            return False
        logger.info(f"Excluding {len(files)} file(s) with syntax errors from ruff: {files}")
        self._add_ruff_excludes(files)
        return True

    def _add_ruff_excludes(self, files: set[str]) -> None:
        """Append files to [tool.ruff.extend-exclude] in pyproject.toml."""
        data = self.pyproject.read()
        tool_section: Any = data["tool"]
        ruff_section: Any = tool_section["ruff"]
        existing: set[str] = set(ruff_section.get("extend-exclude") or set())
        new_excludes = existing | files
        if new_excludes == existing:
            logger.debug(f"Ruff extend-exclude unchanged (files already present): {files}")
            return
        logger.debug(f"Updating ruff extend-exclude: added {files - existing}")
        exclude_array = array()
        exclude_array.multiline(True)  # noqa: FBT003
        for item in sorted(new_excludes):
            exclude_array.append(item)
        ruff_section["extend-exclude"] = exclude_array
        self.pyproject.write(data)


def _merge_noqa(*, raw_line: str, codes: ErrorCodes) -> str:
    """Merge noqa codes into a source line.

    Handles all noqa variants (case-insensitive, with or without colon) and
    non-ruff directives like ``isort:skip``. All noqa comments on the line are
    merged into a single canonical ``# noqa: CODE1, CODE2``. Non-ruff content
    is preserved as a separate leading comment so tools like isort still see it.
    ``# type: ignore`` is placed before ``# noqa`` as mypy requires.
    """
    line = raw_line.rstrip("\n").rstrip("\r")
    eol = raw_line[len(line) :]

    noqa_matches = list(_NOQA_RE.finditer(line))
    type_match = _TYPE_IGNORE_RE.search(line)

    # Split line into code and comment section at the first recognized comment.
    first_comment = len(line)
    if noqa_matches:
        first_comment = min(first_comment, noqa_matches[0].start())
    if type_match is not None:
        first_comment = min(first_comment, type_match.start())
    code = line[:first_comment].rstrip()
    comment_section = line[first_comment:]

    # Parse noqa annotations: collect ruff codes and non-ruff directives (e.g. isort:skip).
    existing_ruff_codes: list[str] = []
    non_ruff_parts: list[str] = []
    for m in noqa_matches:
        raw = m.group(1).strip()
        existing_ruff_codes.extend(_RUFF_CODE_RE.findall(raw))
        leftover = _RUFF_CODE_RE.sub("", raw).replace(",", " ")
        non_ruff_parts.extend(leftover.split())

    # Remove noqa annotations from comment section, keeping type: ignore and other comments.
    previous_comments = re.sub(r" {2,}", "  ", _NOQA_RE.sub("", comment_section)).strip()
    # Non-ruff directives (e.g. isort:skip) go in their own comment before noqa.
    if non_ruff_parts:
        non_ruff = f"# {' '.join(non_ruff_parts)}"
        previous_comments = f"{non_ruff}  {previous_comments}" if previous_comments else non_ruff

    # Build new noqa and reconstruct with noqa at the end.
    all_codes = sorted(set(existing_ruff_codes) | codes)
    new_noqa = f"# noqa: {', '.join(all_codes)}"
    if previous_comments:
        return f"{code}  {previous_comments}  {new_noqa}{eol}"
    return f"{code}  {new_noqa}{eol}"


def _add_per_file_ignores(lint_section: Any, *, globs: AbstractSet[str], codes: AbstractSet[str]) -> None:  # noqa: ANN401
    """Merge ``codes`` into [tool.ruff.lint.per-file-ignores] for each glob, keeping existing entries."""
    if "per-file-ignores" not in lint_section:
        lint_section["per-file-ignores"] = table()
    per_file: Any = lint_section["per-file-ignores"]
    for glob in sorted(globs):
        per_file[glob] = sorted(set(per_file.get(glob, [])) | codes)
