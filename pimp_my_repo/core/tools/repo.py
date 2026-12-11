"""Git operations for pimp-my-repo."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

from loguru import logger

from pimp_my_repo.core.tools.subprocess import CommandResult, run_command

PMR_EMAIL = "pimp-my-repo@pypi.org"
_DEFAULT_BRANCH_NAME = "feat/pmr"
_DEFAULT_COMMIT_AUTHOR = f"pmr <{PMR_EMAIL}>"


class RepositoryController:
    """Manages git operations for the repository."""

    def __init__(self, path: Path) -> None:
        """Initialize GitController with repository path."""
        self.path = path

    def init_pmr(self, branch_name: str = _DEFAULT_BRANCH_NAME) -> None:
        """Set up git manager and prepare the pmr branch."""
        logger.info(f"Checking git status on [{self.path}]...")
        if not self.is_clean():
            msg = "Git working directory is not clean. Please commit or stash your changes."
            raise ValueError(msg)
        logger.info(f"Switching to branch: [{branch_name}]")
        self.switch_branch(branch_name)
        logger.info(f"On branch: [{branch_name}]")

    def execute(self, *args: str, check: bool = True) -> CommandResult:
        """Run a git command in the repository directory."""
        return run_command(["git", *args], cwd=self.path, check=check)

    def add(self, *paths: str) -> None:
        """Stage files for commit."""
        if paths:
            self.execute("add", *paths)
        else:
            self.execute("add", "-A")

    def write_file(self, relative_path: str, content: str) -> Path:
        """Write a file into the repository (does not stage or commit)."""
        full_path = self.path / relative_path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(content)
        return full_path

    def add_and_commit(self, relative_path: str, content: str, message: str, **commit_kwargs: Any) -> None:  # noqa: ANN401
        """Write a file, stage it, and commit."""
        self.write_file(relative_path=relative_path, content=content)
        self.add(relative_path)
        self.commit(message, **commit_kwargs)

    def commit(self, message: str, *, no_verify: bool = True, author: str = _DEFAULT_COMMIT_AUTHOR) -> bool:
        """Commit changes with the given message.

        Args:
            message: Commit message
            no_verify: Skip git hooks
            author: Author string (defaults to COMMIT_AUTHOR)

        Returns:
            True if a commit was created, False if there was nothing to commit.

        """
        self.add()
        if self.is_clean():
            return False
        commit_args = ["commit", "--author", author, "-m", message]
        if no_verify:
            commit_args.append("--no-verify")
        self.execute(*commit_args)
        return True

    def status(self, *, porcelain: bool = False) -> CommandResult:
        """Get git status."""
        args = ["status"]
        if porcelain:
            args.append("--porcelain")
        return self.execute(*args, check=False)

    def reset_tracking(self) -> None:
        """Untrack all files then re-add, so gitignored files leave the index."""
        self.execute("rm", "-r", "--cached", ".")
        self.add()

    def is_clean(self, *, log_output: bool = True) -> bool:
        """Check if git working directory is clean."""
        result = self.execute("status", "--porcelain", check=False)
        if log_output:
            result.log_output()
        return result.returncode == 0 and not result.stdout.strip()

    def switch_branch(self, branch_name: str) -> None:
        """Create and switch to a new branch, or resume one that builds on the current HEAD.

        An existing branch is reused only if it contains the current HEAD (e.g. re-running PMR
        from the branch itself, or from the commit it was created from). A stale branch from an
        earlier run on a different base is never silently reused.
        """
        if self.current_branch() == branch_name:
            return
        result = self.execute("branch", "--list", branch_name, check=False)
        if not result.stdout.strip():
            self.execute("checkout", "-b", branch_name)
            return
        if not self._is_ancestor(ancestor="HEAD", descendant=branch_name):
            msg = (
                f"Branch '{branch_name}' already exists and is not based on the current HEAD. "
                f"Delete it (git branch -D {branch_name}) or choose another name with --branch."
            )
            raise ValueError(msg)
        self.execute("checkout", branch_name)

    def current_branch(self) -> str:
        """Return the current branch name (empty when HEAD is detached)."""
        return self.execute("branch", "--show-current").stdout.strip()

    def _is_ancestor(self, *, ancestor: str, descendant: str) -> bool:
        return self.execute("merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0

    def get_origin_url(self) -> str:
        """Get the git origin URL."""
        return self._get_stripped_output("remote", "get-url", "origin", error_msg="Git origin URL is empty")

    def get_current_commit_sha(self) -> str:
        """Get the current commit SHA."""
        return self._get_stripped_output("rev-parse", "HEAD", error_msg="Git commit SHA is empty")

    def reset_hard(self, sha: str) -> None:
        """Reset the working tree and index to the given commit SHA."""
        self.execute("reset", "--hard", sha)

    def commit_count(self) -> int:
        """Return the number of commits on HEAD."""
        result = self.execute("rev-list", "--count", "HEAD")
        return int(result.stdout.strip())

    def _get_stripped_output(self, *args: str, error_msg: str) -> str:
        """Run a git command and return its stripped stdout, raising if empty."""
        result = self.execute(*args, check=True)
        stripped_output = result.stdout.strip()
        if not stripped_output:
            raise ValueError(error_msg)
        return stripped_output
