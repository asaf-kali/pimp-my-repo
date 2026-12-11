"""UV boost implementation."""

import ast
import configparser
import re
import subprocess
import sys
from typing import TYPE_CHECKING, Any

from loguru import logger
from tomlkit import TOMLDocument, document, table

from pimp_my_repo.core.boosts.base import Boost
from pimp_my_repo.core.boosts.uv.detector import detect_dependency_files
from pimp_my_repo.core.boosts.uv.models import ProjectRequirements
from pimp_my_repo.core.boosts.uv.python_version import resolve_requires_python
from pimp_my_repo.core.tools.subprocess import run_command
from pimp_my_repo.core.tools.uv import UvNotFoundError

if TYPE_CHECKING:
    from pathlib import Path

_MAX_PYTHON_MINOR: int = 14  # Upper bound for requires-python search; update as new Python releases land
_MIN_PYTHON_MINOR: int = 8

# Build backends that require native compilation (C/C++/Rust etc.).
# Projects using these cannot be built by uv without external toolchains,
# so we set package = false to skip the local-build step.
_MULTI_TOP_LEVEL_PACKAGES_MSG = "Multiple top-level packages discovered in a flat-layout"
_MISSING_PYTHON_MODULE_MSG = "Expected a Python module at:"

_NATIVE_BUILD_BACKEND_PREFIXES: tuple[str, ...] = (
    "mesonpy",
    "scikit_build_core",
    "scikit-build-core",
    "maturin",
)

_SETUP_PY_TO_SETUP_CFG: dict[str, str] = {
    "name": "name",
    "version": "version",
    "description": "description",
    "author": "author",
    "author_email": "author-email",
    "url": "url",
    "license": "license",
    "keywords": "keywords",
}


class UvBoost(Boost):
    """Boost for integrating UV dependency management."""

    def apply(self) -> None:
        """Create pyproject.toml if needed and migrate using uvx migrate-to-uv."""
        if not self._uv_is_available():
            msg = "uv is not installed and could not be installed automatically"
            raise UvNotFoundError(msg)
        self._run_migration_if_needed()
        self._ensure_pyproject_exists()
        self._ensure_uv_config_present()
        self._lock_with_requires_python()
        self._sync()

    def commit_message(self) -> str:
        """Generate commit message for UV boost."""
        return "✨ Add UV dependency management"

    def _uv_is_available(self) -> bool:
        if self._check_uv_installed():
            return True
        if not self._install_uv():
            return False
        return self._check_uv_installed()

    def _check_uv_installed(self) -> bool:
        """Check if UV is installed."""
        try:
            result = self.uv.exec("--version", check=False)
        except subprocess.CalledProcessError:
            return False
        except OSError:
            return False
        return result.returncode == 0

    def _install_uv(self) -> bool:
        """Attempt to install UV automatically."""
        logger.info("UV not found, attempting to install...")
        if self._try_script_install():
            return True
        if self._try_pip_install():
            return True
        logger.error("Failed to install UV automatically")
        return False

    def _try_pip_install(self) -> bool:
        try:
            result = run_command(
                [sys.executable, "-m", "pip", "install", "uv"],
                cwd=self.tools.repo_path,
                check=False,
            )
        except OSError as e:
            logger.debug(f"Failed to install UV via pip: {e}")
            return False
        if result.returncode != 0:
            return False
        logger.info("Successfully installed UV via pip")
        return True

    def _try_script_install(self) -> bool:
        installer_url = "https://astral.sh/uv/install.sh"
        try:
            result = run_command(
                ["sh", "-c", f"curl -LsSf {installer_url} | sh"],
                cwd=self.tools.repo_path,
                check=False,
            )
        except OSError as e:
            logger.debug(f"Failed to install UV via official installer: {e}")
            return False
        if result.returncode != 0:
            return False
        logger.info("Successfully installed UV via official installer")
        return True

    def _ensure_uv_config(self, pyproject_data: TOMLDocument) -> TOMLDocument:
        """Ensure [tool.uv] section exists."""
        if "tool" not in pyproject_data:
            pyproject_data["tool"] = table()
        tool_section: Any = pyproject_data["tool"]
        if "uv" not in tool_section:
            tool_section["uv"] = table()
        uv_section: Any = tool_section["uv"]
        # Don't set package=true when setup.py exists: uv would try to build the project
        # via setuptools, which conflicts with a minimal pyproject.toml we may have created.
        # After migrate-to-uv runs, setup.py is removed, so this branch applies only to
        # projects that bypass migration (e.g. setup.py-only without migration source).
        if not (self.tools.repo_path / "setup.py").exists():
            uv_section["package"] = self._is_installable_package()
        return pyproject_data

    def _is_installable_package(self) -> bool:
        """Return True if the project has a real Python package structure.

        A project is a package if it has a ``src/`` directory or at least one
        top-level directory containing an ``__init__.py``.  Plain script repos
        and data-science projects typically have neither, so we mark them as
        ``package = false`` to prevent uv from trying to build them.
        """
        repo = self.tools.repo_path
        if (repo / "src").is_dir():
            return True
        return any((d / "__init__.py").exists() for d in repo.iterdir() if d.is_dir() and not d.name.startswith("."))

    def _has_native_build_backend(self) -> bool:
        """Return True if the project uses a build backend that requires native compilation."""
        try:
            pyproject_data = self.pyproject.read()
        except OSError, ValueError:
            return False
        build_system = pyproject_data.get("build-system", {})
        if not isinstance(build_system, dict):
            return False
        backend: str = build_system.get("build-backend", "")
        return any(backend.startswith(prefix) for prefix in _NATIVE_BUILD_BACKEND_PREFIXES)

    def _extract_group_from_filename(self, filename: str) -> str | None:
        """Extract group name from requirements filename.

        Returns:
            Group name if found, None for main requirements.txt

        """
        # requirements.txt -> None (main)
        if filename == "requirements.txt":
            return None

        # requirements-X.txt -> X
        match = re.match(r"^requirements-([^.]+)\.txt$", filename)
        if match:
            return match.group(1)

        # requirements.X.txt -> X
        match = re.match(r"^requirements\.([^.]+)\.txt$", filename)
        if match:
            return match.group(1)

        # X-requirements.txt -> X
        match = re.match(r"^([^-]+)-requirements\.txt$", filename)
        if match:
            return match.group(1)

        return None

    def _categorize_requirements_file(self, file_path: Path, result: ProjectRequirements) -> None:
        """Categorize a single requirements file into main or grouped.

        Args:
            file_path: Path to the requirements file
            result: ProjectRequirements object to update

        """
        # Get relative path from repo root for consistent handling
        try:
            rel_path = file_path.relative_to(self.tools.repo_path)
        except ValueError:
            return

        filename = rel_path.name
        group = self._extract_group_from_filename(filename)

        if group is None:
            # Main requirements.txt
            if filename == "requirements.txt":
                result.main = file_path
        else:
            # Grouped requirements file
            if group not in result.groups:
                result.groups[group] = []
            result.groups[group].append(file_path)

    def _detect_requirements_files(self) -> ProjectRequirements:
        """Detect and categorize requirements files at the repository root.

        Only scans the root directory (and one level deep for a dedicated
        ``requirements/`` sub-directory) to avoid picking up unrelated files
        such as ``docs/requirements.txt`` or test-fixture templates.

        Returns:
            ProjectRequirements with main file and grouped files

        """
        result = ProjectRequirements()

        root = self.tools.repo_path
        candidates = list(root.glob("requirements*.txt")) + list(root.glob("*-requirements.txt"))

        # Also look inside a top-level ``requirements/`` directory (common convention).
        req_dir = root / "requirements"
        if req_dir.is_dir():
            candidates += list(req_dir.glob("*.txt"))

        for file_path in candidates:
            self._categorize_requirements_file(file_path, result)

        return result

    def _has_requirements_to_add(self, requirements_files: ProjectRequirements) -> bool:
        """Return True if there are requirements files that still need to be added via uv add."""
        if requirements_files.main is not None and requirements_files.main.exists():
            return True
        return any(f.exists() for files in requirements_files.groups.values() for f in files)

    def _is_setup_cfg_bare(self) -> bool:
        """Return True if setup.cfg is absent or has no [options] section.

        migrate-to-uv requires [options] (for install_requires etc.) to recognise setup.cfg
        as a migration source. A setup.cfg with only [metadata] and no [options] is treated
        as bare so that the best-effort augmentation path is used instead.
        """
        setup_cfg_path = self.tools.repo_path / "setup.cfg"
        if not setup_cfg_path.exists():
            return True
        config = configparser.ConfigParser()
        config.read(setup_cfg_path)
        return "options" not in config.sections()

    def _parse_setup_py_str_kwargs(self) -> dict[str, str]:
        """AST-walk setup.py and return only string-literal kwargs from setup()."""
        setup_py_path = self.tools.repo_path / "setup.py"
        if not setup_py_path.exists():
            return {}
        try:
            source = setup_py_path.read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (SyntaxError, OSError):  # fmt: skip
            return {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not _is_setup_call(node):
                continue
            return _extract_str_kwargs(node)
        return {}

    def _augment_setup_cfg_from_setup_py(self) -> None:
        """Write a [metadata] section into setup.cfg from setup.py string kwargs."""
        kwargs = self._parse_setup_py_str_kwargs()
        if not kwargs:
            logger.debug("No extractable string metadata in setup.py; skipping setup.cfg augmentation")
            return
        setup_cfg_path = self.tools.repo_path / "setup.cfg"
        config = configparser.ConfigParser()
        if setup_cfg_path.exists():
            config.read(setup_cfg_path)
        if "metadata" not in config:
            config["metadata"] = {}
        for setup_key, cfg_key in _SETUP_PY_TO_SETUP_CFG.items():
            if setup_key in kwargs and cfg_key not in config["metadata"]:
                config["metadata"][cfg_key] = kwargs[setup_key]
        with setup_cfg_path.open("w", encoding="utf-8") as f:
            config.write(f)
        logger.info("Augmented setup.cfg with metadata from setup.py (best-effort)")

    def _has_project_table(self) -> bool:
        """Return True if pyproject.toml already has a [project] section (PEP 621)."""
        try:
            data = self.pyproject.read()
        except (OSError, ValueError):  # fmt: skip
            return False
        return "project" in data

    def _has_migration_source(self) -> bool:
        """Check if there are any migration sources supported by migrate-to-uv.

        migrate-to-uv supports: Poetry (pyproject.toml with [tool.poetry]),
        Pipfile, and pip requirements files. setup.cfg is NOT supported by
        migrate-to-uv — it is handled separately by ``_migrate_from_setup_cfg``.

        Projects that already have a [project] table (PEP 621) need no migration.
        """
        detected = detect_dependency_files(self.tools.repo_path)

        # Already using modern PEP 621 format — migrate-to-uv has nothing to do.
        if detected.pyproject_toml and self._has_project_table():
            return False

        if detected.poetry_lock:
            return True
        if detected.pipfile or detected.pipfile_lock:
            return True
        if self._has_poetry_config():
            return True

        requirements_files = self._detect_requirements_files()
        return requirements_files.main is not None or bool(requirements_files.groups)

    def _has_poetry_config(self) -> bool:
        pyproject_path = self.tools.repo_path / "pyproject.toml"
        if not pyproject_path.exists():
            return False
        try:
            pyproject_data = self.pyproject.read()
        except (OSError, ValueError):  # fmt: skip
            return False
        tool_section: Any = pyproject_data.get("tool", {})
        return isinstance(tool_section, dict) and bool(tool_section.get("poetry"))

    def _run_migration_if_needed(self) -> None:
        """Run migration and add grouped requirements files."""
        detected = detect_dependency_files(self.tools.repo_path)

        # setup.cfg is not supported by migrate-to-uv; migrate it manually first.
        if detected.setup_cfg and not self._is_setup_cfg_bare():
            self._migrate_from_setup_cfg()
            return

        # Detect grouped requirements files regardless of migration path — even repos that
        # already have a [project] table may have leftover requirements-dev.txt etc.
        requirements_files = self._detect_requirements_files()

        if self._has_migration_source():
            # Run migrate-to-uv for main migration (handles Pipfile, Poetry, requirements.txt, etc.)
            logger.info("Detected migration source, using uvx migrate-to-uv...")
            # --skip-lock: let _lock_with_requires_python() handle locking with proper version detection.
            # Without this, migrate-to-uv runs `uv lock` internally using the current Python (e.g. 3.14),
            # which fails for old packages that have no pre-built wheel and can't be built with modern setuptools.
            self.uv.exec_uvx("migrate-to-uv", "--skip-lock")
            logger.info("Migration completed successfully")
            # migrate-to-uv may write `name = ""`, which newer uv versions reject on any `uv add`.
            self._fix_empty_project_name()

        # Add requirements files that migrate-to-uv did not consume (or that were skipped because
        # the repo already has a [project] table).  Process main first so that group files with
        # "-r requirements.txt" includes don't pull main deps into the wrong dependency group.
        self._strip_native_metadata_before_add(requirements_files=requirements_files)

        if requirements_files.main is not None and requirements_files.main.exists():
            self.uv.add_from_requirements_file(requirements_files.main)
            requirements_files.main.unlink()
            logger.info(f"Added [{requirements_files.main}] to main dependencies and removed the file")

        self._add_requirements_groups(requirements_files=requirements_files)

    def _strip_native_metadata_before_add(self, requirements_files: ProjectRequirements) -> None:
        if not self._has_requirements_to_add(requirements_files):
            return
        if not self._has_native_build_backend():
            return
        # uv add resolves the full dependency graph, which includes building the local package.
        # For native-build repos (mesonpy, maturin, etc.) this invokes the native build backend
        # (e.g. mesonpy.build_wheel) which fails without a C/C++ compiler.
        # Strip the [build-system] and other native metadata so uv falls back to hatchling,
        # which resolves static metadata without compiling anything.
        logger.info("Native build backend detected; stripping native metadata before uv add")
        pyproject_data = self.pyproject.read()
        pyproject_data = self._strip_native_backend_metadata(pyproject_data)
        self.pyproject.write(pyproject_data)

    def _add_requirements_groups(self, requirements_files: ProjectRequirements) -> None:
        for group, files in requirements_files.groups.items():
            for file_path in files:
                if not file_path.exists():
                    continue
                self.uv.add_from_requirements_file(file_path, group=group)
                file_path.unlink()
                logger.info(f"Added [{file_path}] to uv group [{group}] and removed the file")

    def _ensure_pyproject_exists(self) -> None:
        pyproject_path = self.tools.repo_path / "pyproject.toml"
        if not pyproject_path.exists():
            logger.info("No pyproject.toml found, creating minimal one...")
            pyproject_data = document()
            project_name = self._infer_project_name()
            project_table = table()
            project_table["name"] = project_name
            project_table["version"] = "0.1.0"
            pyproject_data["project"] = project_table
            self.pyproject.write(pyproject_data)
            return
        self._fix_empty_project_name()

    def _infer_project_name(self) -> str:
        return self.tools.repo_path.name.lower().replace(" ", "-").replace("_", "-").strip("-")

    def _fix_empty_project_name(self) -> None:
        """Fix empty project name left by migrate-to-uv (name must be a valid PEP 508 identifier)."""
        if not (self.tools.repo_path / "pyproject.toml").exists():
            return
        pyproject_data = self.pyproject.read()
        project_section: Any = pyproject_data.get("project")
        if not isinstance(project_section, dict):
            return
        if project_section.get("name"):
            return
        project_name = self._infer_project_name()
        logger.info(f"Fixing empty project name, setting to '{project_name}'...")
        project_section["name"] = project_name
        self.pyproject.write(pyproject_data)

    def _write_requires_python(self, requires_python: str) -> None:
        pyproject_data = self.pyproject.read()
        project_section: Any = pyproject_data.get("project")
        if not isinstance(project_section, dict):
            project_section = table()
            pyproject_data["project"] = project_section
        project_section["requires-python"] = requires_python
        self.pyproject.write(pyproject_data)

    def _remove_requires_python(self) -> None:
        pyproject_data = self.pyproject.read()
        project_section: Any = pyproject_data.get("project")
        if not isinstance(project_section, dict):
            return
        project_section.pop("requires-python", None)
        self.pyproject.write(pyproject_data)

    def _try_lock(self) -> bool:
        try:
            self._lock()
        except subprocess.CalledProcessError:
            return False
        else:
            return True

    def _try_lock_and_sync_all(self) -> bool:
        """Lock and sync everything with the default interpreter; used to validate a PMR-chosen version."""
        try:
            self._lock()
            self._sync_all(python=None)
        except subprocess.CalledProcessError:
            return False
        else:
            return True

    def _ensure_upper_bound(self) -> None:
        """If requires-python is a bare '>=x.y', add the upper bound '<x.(y+1)'."""
        pyproject_data = self.pyproject.read()
        project_section: Any = pyproject_data.get("project")
        if not isinstance(project_section, dict):
            return
        current: str = project_section.get("requires-python", "")
        match = re.fullmatch(r">=(\d+)\.(\d+)", current.strip())
        if not match:
            return
        major, minor = int(match.group(1)), int(match.group(2))
        pinned = f">={major}.{minor},<{major}.{minor + 1}"
        logger.info(f"Adding upper bound to requires-python: '{current}' → '{pinned}'")
        self._write_requires_python(pinned)

    def _lock_with_requires_python(self) -> None:
        """Ensure requires-python is set and the project locks.

        A requires-python the project already declares is kept as long as it locks: a sync failure
        (e.g. a dependency without wheels that needs a compiler) says nothing about which Python
        versions the project supports, and is handled separately by ``_sync``.

        When PMR has to choose the version itself (none declared, or the declared one can't lock),
        a candidate must both lock and sync, so the search skips versions that lack wheels.
        """
        pyproject_data = self.pyproject.read()
        project_section: Any = pyproject_data.get("project")
        if isinstance(project_section, dict) and project_section.get("requires-python"):
            self._ensure_upper_bound()
            if self._try_lock():
                return
            logger.info(f"Lock failed with pre-existing requires-python, searching from 3.{_MAX_PYTHON_MINOR} down...")
            self._search_requires_python(skip_minor=None)
            return
        self._resolve_and_lock_requires_python()

    def _resolve_and_lock_requires_python(self) -> None:
        initial = resolve_requires_python(repo_path=self.tools.repo_path)
        if initial is None:
            logger.debug("No Python version detected, locking without requires-python")
            self._lock()
            return
        match = re.match(r">=3\.(\d+)", initial)
        if not match:
            self._write_requires_python(initial)
            self._lock()
            return
        detected_minor = int(match.group(1))
        requires_python = f">=3.{detected_minor},<3.{detected_minor + 1}"
        logger.info(f"Setting requires-python = '{requires_python}'")
        self._write_requires_python(requires_python)
        if self._try_lock_and_sync_all():
            return
        logger.info(f"Lock+sync failed for '{requires_python}', searching from 3.{_MAX_PYTHON_MINOR} down...")
        self._search_requires_python(skip_minor=detected_minor)

    def _search_requires_python(self, skip_minor: int | None) -> None:
        for minor in range(_MAX_PYTHON_MINOR, _MIN_PYTHON_MINOR - 1, -1):
            if minor == skip_minor:
                continue
            requires_python = f">=3.{minor},<3.{minor + 1}"
            logger.info(f"Trying requires-python = '{requires_python}'")
            self._write_requires_python(requires_python)
            if self._try_lock_and_sync_all():
                return
        logger.warning("No compatible requires-python found, removing constraint and locking")
        self._remove_requires_python()
        self._lock()

    def _strip_native_backend_metadata(self, pyproject_data: TOMLDocument) -> TOMLDocument:
        """Remove pyproject metadata that prevents uv from locking a native-build-backend project.

        Projects using native build backends (e.g. mesonpy) cannot be built by uv without
        native toolchains. Two adjustments are needed:

        - ``[build-system]``: uv invokes the native build backend to collect PEP 517 metadata.
          Removing it lets uv fall back to hatchling, which resolves static metadata without
          compiling any native extensions.
        - ``dynamic = ["version"]``: uv must run the build backend to obtain a dynamic
          version, which requires the native toolchain. Replace with a high static placeholder
          so that other packages' lower-bound version constraints (e.g. ``fastparquet>=1.5.0``)
          are satisfied when uv resolves the local project as a dependency.
        - Other ``dynamic`` fields (e.g. ``license``): without the native backend, the fallback
          backend (setuptools) can't resolve them and the build fails. They are dropped.
        """
        if "build-system" in pyproject_data:
            logger.info("Removing [build-system] for native build backend (prevents uv from invoking native tools)")
            del pyproject_data["build-system"]
        project_section: Any = pyproject_data.get("project")
        if not isinstance(project_section, dict):
            return pyproject_data
        dynamic = list(project_section.get("dynamic", []))
        if not dynamic:
            return pyproject_data
        del project_section["dynamic"]
        if "version" in dynamic:
            _set_placeholder_version(project_section)
        dropped = [field for field in dynamic if field != "version"]
        if dropped:
            logger.info(f"Dropping dynamic fields the fallback build backend can't resolve: {dropped}")
        return pyproject_data

    def _ensure_uv_config_present(self) -> None:
        pyproject_data = self.pyproject.read()
        pyproject_data = self._ensure_uv_config(pyproject_data)
        if self._has_native_build_backend():
            pyproject_data = self._strip_native_backend_metadata(pyproject_data)
        self.pyproject.write(pyproject_data)

    def _apply_setup_cfg_scripts(self, config: configparser.ConfigParser, pyproject_data: TOMLDocument) -> None:
        """Add [project.scripts] to pyproject_data from setup.cfg console_scripts."""
        console_scripts_str = config.get("options.entry_points", "console_scripts", fallback="")
        scripts = _parse_cfg_scripts(console_scripts_str)
        if not scripts:
            return
        scripts_tbl: Any = table()
        for script_name, target in scripts.items():
            scripts_tbl[script_name] = target
        project_section: Any = pyproject_data["project"]
        project_section["scripts"] = scripts_tbl

    def _migrate_from_setup_cfg(self) -> None:
        """Migrate a setup.cfg + setup.py project to pyproject.toml (PEP 621).

        migrate-to-uv does not support setup.cfg, so we handle it manually:
        read [metadata] / [options] / [options.entry_points], write pyproject.toml,
        then remove setup.cfg and setup.py so uv can take over cleanly.
        """
        setup_cfg_path = self.tools.repo_path / "setup.cfg"
        setup_py_path = self.tools.repo_path / "setup.py"

        config = configparser.ConfigParser()
        config.read(setup_cfg_path)

        pyproject_data = document()
        pyproject_data["project"] = self._build_project_table(config)
        self._apply_setup_cfg_scripts(config, pyproject_data)

        build_system_tbl: Any = table()
        build_system_tbl["requires"] = ["hatchling"]
        build_system_tbl["build-backend"] = "hatchling.build"
        pyproject_data["build-system"] = build_system_tbl

        self.pyproject.write(pyproject_data)
        logger.info("Migrated setup.cfg → pyproject.toml")

        setup_cfg_path.unlink()
        if setup_py_path.exists():
            setup_py_path.unlink()
        logger.info("Removed setup.cfg and setup.py after migration")

    def _build_project_table(self, config: configparser.ConfigParser) -> Any:  # noqa: ANN401
        """Build the [project] tomlkit table from setup.cfg sections."""
        project_tbl: Any = table()

        name = config.get("metadata", "name", fallback=None) or self._infer_project_name()
        project_tbl["name"] = name.strip()

        version = config.get("metadata", "version", fallback=None)
        # setuptools `attr:` / `file:` syntax is not valid PEP 621 — replace with a static placeholder.
        if version and version.strip().startswith(("attr:", "file:")):
            logger.info(f"Replacing dynamic version '{version.strip()}' with static placeholder '0.1.0'")
            version = "0.1.0"
        project_tbl["version"] = version.strip() if version else "0.1.0"

        python_requires = config.get("options", "python_requires", fallback=None)
        if python_requires:
            project_tbl["requires-python"] = python_requires.strip()

        deps = _parse_cfg_list(config.get("options", "install_requires", fallback=""))
        if deps:
            project_tbl["dependencies"] = deps

        extras = _parse_cfg_extras(config)
        if extras:
            project_tbl["optional-dependencies"] = extras

        return project_tbl

    def _lock(self) -> None:
        logger.debug("Running uv lock...")
        self.uv.exec("lock")

    def _sync(self) -> None:
        """Install all groups and extras, without touching requires-python.

        If syncing with the default interpreter fails (typically a dependency that must be built
        from source), try other Python versions and pin the first one that works via
        ``.python-version``. As a last resort, install only the default groups.
        """
        if self._try_sync_all(python=None):
            logger.info("Venv fully synced")
            return
        logger.info(f"Sync failed with the default Python, trying 3.{_MAX_PYTHON_MINOR} down...")
        for minor in range(_MAX_PYTHON_MINOR, _MIN_PYTHON_MINOR - 1, -1):
            python = f"3.{minor}"
            if self._try_sync_all(python=python):
                logger.info(f"Venv fully synced with Python {python}; pinning it in .python-version")
                self.uv.exec("python", "pin", python)
                return
        logger.warning("Could not install all groups and extras; installing default groups only")
        self.uv.exec("sync")

    def _try_sync_all(self, *, python: str | None) -> bool:
        try:
            self._sync_all(python=python)
        except subprocess.CalledProcessError:
            return False
        else:
            return True

    def _sync_all(self, *, python: str | None) -> None:
        try:
            self.uv.sync_all(python=python)
        except subprocess.CalledProcessError as e:
            self._handle_sync_package_error(e, python=python)

    def _handle_sync_package_error(self, e: subprocess.CalledProcessError, *, python: str | None) -> None:
        stderr = e.stderr or ""
        if _MULTI_TOP_LEVEL_PACKAGES_MSG in stderr:
            logger.info("Multiple top-level packages detected; setting [tool.uv] package = false and retrying")
        elif _MISSING_PYTHON_MODULE_MSG in stderr:
            logger.info("Package module not found; setting [tool.uv] package = false and retrying")
        else:
            raise e
        self._set_uv_package_false()
        self.uv.sync_all(python=python)

    def _set_uv_package_false(self) -> None:
        pyproject_data = self.pyproject.read()
        tool: Any = pyproject_data.setdefault("tool", {})
        uv_section: Any = tool.setdefault("uv", {})
        uv_section["package"] = False
        self.pyproject.write(pyproject_data)


def _is_setup_call(node: ast.Call) -> bool:
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "setup") or (
        isinstance(func, ast.Attribute) and func.attr == "setup"
    )


def _extract_str_kwargs(node: ast.Call) -> dict[str, str]:
    return {
        kw.arg: kw.value.value
        for kw in node.keywords
        if kw.arg and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
    }


def _set_placeholder_version(project_section: Any) -> None:  # noqa: ANN401
    if project_section.get("version"):
        return
    logger.info("Replacing dynamic version with static placeholder for native build backend")
    # High placeholder so other packages' lower-bound version constraints are satisfied.
    project_section["version"] = "999.0.0"


def _parse_cfg_extras(config: configparser.ConfigParser) -> dict[str, list[str]]:
    """Parse [options.extras_require] into a name→deps dict."""
    if not config.has_section("options.extras_require"):
        return {}
    extras: dict[str, list[str]] = {}
    for extra_name, extra_val in config.items("options.extras_require"):
        parsed = _parse_cfg_list(extra_val)
        if parsed:
            extras[extra_name] = parsed
    return extras


def _parse_cfg_list(value: str) -> list[str]:
    """Parse a multiline requirements list from a setup.cfg value."""
    result = []
    for raw in value.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        dep = stripped[: stripped.index(" #")].strip() if " #" in stripped else stripped
        result.append(dep)
    return result


def _parse_cfg_scripts(value: str) -> dict[str, str]:
    """Parse console_scripts entry points string into a name→target dict."""
    result = {}
    for raw in value.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, target = stripped.split("=", 1)
        result[name.strip()] = target.strip()
    return result
