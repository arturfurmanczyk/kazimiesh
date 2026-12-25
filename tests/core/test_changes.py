from dataclasses import replace

import pytest

from kazimiesh.core.changes import ReadyChange

CHANGE = ReadyChange(
    card_id=1, app_id="demo-shop", base_commit="a" * 40, commit="b" * 40,
    files=("app/coupons.py",), tests_passed=True, review_passed=True,
    author_model="model-a", reviewer_model="model-b", has_migration=False,
)


def test_only_a_tested_and_reviewed_change_is_releasable():
    assert CHANGE.releasable
    assert not replace(CHANGE, tests_passed=False).releasable
    assert not replace(CHANGE, review_passed=False).releasable


@pytest.mark.parametrize("wrong", [
    {"commit": "b" * 7}, {"commit": "main"}, {"commit": "a" * 40}, {"commit": "b" * 40 + "\n"},
    {"base_commit": "B" * 40}, {"files": ()}, {"reviewer_model": "model-a"},
])
def test_an_unclear_change_is_refused(wrong):
    with pytest.raises(ValueError):
        replace(CHANGE, **wrong)
