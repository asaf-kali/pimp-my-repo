"""Base boost interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from pimp_my_repo.core.run_config import RunConfig
    from pimp_my_repo.core.tools.boost_tools import BoostTools
    from pimp_my_repo.core.tools.http import HttpController
    from pimp_my_repo.core.tools.pyproject import PyProjectController
    from pimp_my_repo.core.tools.repo import RepositoryController
    from pimp_my_repo.core.tools.uv import UvController

type BoostName = str
type BoostStartCallback = Callable[[BoostName], None]


class BoostSkipped(Exception):  # noqa: N818
    """Raised inside apply() to signal that the boost should be skipped.

    The boost must not have made any changes before raising this exception.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Boost(ABC):
    """Abstract base class for all boosts."""

    def __init__(self, tools: BoostTools, run_config: RunConfig) -> None:
        self.tools = tools
        self.run_config = run_config

    @property
    def skip_config(self) -> bool:
        return self.run_config.skip_config

    @property
    def strict(self) -> bool:
        return self.run_config.strict

    @property
    def repo_path(self) -> Path:
        return self.git.path

    @property
    def git(self) -> RepositoryController:
        return self.tools.git

    @property
    def uv(self) -> UvController:
        return self.tools.uv

    @property
    def http(self) -> HttpController:
        return self.tools.http

    @property
    def pyproject(self) -> PyProjectController:
        return self.tools.pyproject

    @classmethod
    def get_name(cls) -> BoostName:
        """Extract boost name from class name.

        Returns:
            Boost name (e.g., 'UvBoost' -> 'uv')

        """
        class_name = cls.__name__.lower()
        if class_name.endswith("boost"):
            return class_name[:-5]
        return class_name

    @abstractmethod
    def apply(self) -> None:
        """Apply the boost.

        Raise BoostSkippedError (before making any changes) if the boost cannot
        or should not be applied. Any other exception signals a failure; the
        caller will reset the git state back to before this method was called.
        """
        raise NotImplementedError

    @abstractmethod
    def commit_message(self) -> str:
        """Generate commit message for this boost."""
        raise NotImplementedError
