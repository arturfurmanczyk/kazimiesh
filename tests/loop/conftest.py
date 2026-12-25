import pytest

from kazimiesh.demo.loop import _git


@pytest.fixture
def git_in():
    """Run git in a folder of the test."""
    return _git
