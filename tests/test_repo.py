from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pimp_my_repo.core.tools.repo import RepositoryController

_BRANCH = "feat/pmr"


def test_init_pmr_creates_branch(mock_repo: RepositoryController) -> None:
    mock_repo.init_pmr(branch_name=_BRANCH)
    assert mock_repo.current_branch() == _BRANCH


def test_init_pmr_stays_on_current_branch(mock_repo: RepositoryController) -> None:
    mock_repo.init_pmr(branch_name=_BRANCH)
    mock_repo.add_and_commit(relative_path="a.txt", content="a", message="a")
    sha = mock_repo.get_current_commit_sha()
    mock_repo.init_pmr(branch_name=_BRANCH)
    assert mock_repo.current_branch() == _BRANCH
    assert mock_repo.get_current_commit_sha() == sha


def test_init_pmr_resumes_branch_based_on_head(mock_repo: RepositoryController) -> None:
    base = mock_repo.current_branch()
    mock_repo.init_pmr(branch_name=_BRANCH)
    mock_repo.add_and_commit(relative_path="a.txt", content="a", message="a")
    mock_repo.execute("checkout", base)
    mock_repo.init_pmr(branch_name=_BRANCH)
    assert mock_repo.current_branch() == _BRANCH


def test_init_pmr_refuses_stale_branch(mock_repo: RepositoryController) -> None:
    base = mock_repo.current_branch()
    mock_repo.init_pmr(branch_name=_BRANCH)
    mock_repo.execute("checkout", base)
    mock_repo.add_and_commit(relative_path="b.txt", content="b", message="main moved on")
    with pytest.raises(ValueError, match="already exists and is not based on the current HEAD"):
        mock_repo.init_pmr(branch_name=_BRANCH)
    assert mock_repo.current_branch() == base
