import pytest
from web_helpers import Panel


@pytest.fixture
def make_panel():
    return Panel


@pytest.fixture
def anonymous():
    return Panel()


@pytest.fixture
def panel():
    panel = Panel()
    assert panel.sign_in().status_code == 303
    return panel
