import re

from kazimiesh.core import version
from kazimiesh.diagnosis import prompt
from kazimiesh.workshop import talk


def test_the_engine_version_is_taken_from_its_files(tmp_path):
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    (tmp_path / "s.sql").write_bytes(b"SELECT 1;\n")
    first = version.of_folder(tmp_path)
    assert re.fullmatch("[0-9a-f]{12}", first)
    (tmp_path / "a.py").write_bytes(b"x = 1\r\n")  # a checkout on Windows is the same engine
    (tmp_path / "notes.txt").write_bytes(b"other")
    assert version.of_folder(tmp_path) == first
    (tmp_path / "a.py").write_bytes(b"x = 2\n")
    assert version.of_folder(tmp_path) != first


def test_the_installed_engine_has_a_version():
    assert re.fullmatch("[0-9a-f]{12}", version.engine_version())


def test_the_prompt_version_follows_its_text(monkeypatch):
    before = prompt.prompt_version("en")
    assert re.fullmatch("[0-9a-f]{12}", before)
    assert prompt.prompt_version("pl") != before
    monkeypatch.setattr(prompt, "SYSTEM", prompt.SYSTEM + "Be brief.\n")
    assert prompt.prompt_version("en") != before


def test_the_workshop_has_its_own_prompt_version(monkeypatch):
    before = talk.prompt_version()
    monkeypatch.setattr(talk, "REVIEWER", talk.REVIEWER + " Be strict.")
    assert talk.prompt_version() != before
