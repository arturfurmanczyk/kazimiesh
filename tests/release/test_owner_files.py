"""Files that steer production never go out unasked."""

import pytest

from kazimiesh.core.settings import AppSettings, Source, is_sensitive


@pytest.mark.parametrize("path", [
    "Dockerfile", "docker-compose.yml", "compose.loop.yaml", "deploy.sh", "Jenkinsfile", ".circleci/config.yml",
    "requirements.txt", "package-lock.json", "uv.lock", "Makefile"])
def test_what_builds_or_installs_is_sensitive(path):
    assert is_sensitive(path, AppSettings("demo-shop", "Demo", Source("a", "b"), "code"))
    assert not is_sensitive("shop/stock.py", AppSettings("demo-shop", "Demo", Source("a", "b"), "code"))
