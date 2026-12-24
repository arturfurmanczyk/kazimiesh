import pytest

from platnerz.demo.loop import _git


@pytest.fixture
def git_in():
    """Run git in a folder of the test."""
    return _git
