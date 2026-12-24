"""An invented repository, and git to build it with."""

import shutil
import subprocess
from pathlib import Path

import pytest


def _git(where: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@demo.invalid",
         "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def git():
    if shutil.which("git") is None:
        pytest.skip("git is not installed in this environment")
    return _git


@pytest.fixture
def demo_shop(tmp_path, git):
    """A shop whose total forgets the quantity. Returns the folder and the full commit."""
    root = tmp_path / "demo-shop"
    for name, text in {
        "shop/__init__.py": "",
        "shop/cart.py": "def total(lines):\n    return sum(price for price, _ in lines)\n",
        "tests/test_cart.py": (
            "from shop.cart import total\n\n\ndef test_one_item():\n    assert total([(5, 1)]) == 5\n"
        ),
    }.items():
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="")
    git(tmp_path, "init", "-q", "-b", "main", str(root))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "First version")
    return root, git(root, "rev-parse", "HEAD")
