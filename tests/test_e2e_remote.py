"""Remote repo e2e tests — clones real GitHub repos; runs only on main."""

import pytest

from tests.e2e_utils import run_e2e_test, setup_remote_repo

pytestmark = [pytest.mark.e2e_remote, pytest.mark.usefixtures("e2e_cleanup")]


def test_remote_repo(e2e_url: str, e2e_rev: str | None, e2e_pmr_args: list[str]) -> None:
    repo_path = setup_remote_repo(url=e2e_url, rev=e2e_rev)
    run_e2e_test(repo_path, pmr_args=e2e_pmr_args)
