"""Every area of the panel has files of its own, so that two people can write two areas at once."""

import json
import re
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest

import kazimiesh.web.app as web_app
from kazimiesh.core.own import Part, part_of
from kazimiesh.web.texts import FILES, LANGUAGES, keys, read_texts

WEB = Path(web_app.__file__).parent
ROOT = Path(__file__).resolve().parents[2]
AREAS = ("today", "history", "card", "change", "project", "score", "idea")


def of_file(language, name):
    return json.loads((WEB / "locale" / language / f"{name}.json").read_text(encoding="utf-8"))


def test_the_files_of_texts_are_those_of_the_areas():
    assert FILES == ("common", *AREAS)
    for language in LANGUAGES:
        assert {path.stem for path in (WEB / "locale" / language).iterdir()} == set(FILES)


@pytest.mark.parametrize("name", ("common", *AREAS))
def test_a_file_has_the_same_keys_and_placeholders_in_both_languages(name):
    english, polish = of_file("en", name), of_file("pl", name)
    assert english.keys() == polish.keys()
    for key in english:
        assert english[key].strip() and polish[key].strip(), key
        assert re.findall(r"\{\w+\}", english[key]) == re.findall(r"\{\w+\}", polish[key]), key


def test_no_text_is_lost_between_the_files():
    for language in LANGUAGES:
        assert keys(language) == {key for name in FILES for key in of_file(language, name)}


@pytest.mark.parametrize("files, where", [
    ({"common": '{"a": "1"}', "today": '{"a": "2"}'}, "today.json: a"),
    ({"common": '{"a": "1", "a": "2"}'}, "common.json: a"),
])
def test_a_key_that_repeats_is_refused(tmp_path, files, where):
    for name in FILES:
        (tmp_path / f"{name}.json").write_text(files.get(name, "{}"), encoding="utf-8")
    with pytest.raises(ValueError, match=where):
        read_texts(tmp_path)


def test_the_texts_stay_open_to_the_cards_about_kazimiesh_itself():
    for path in (WEB / "locale").rglob("*.json"):
        assert part_of(f"kazimiesh/{path.relative_to(WEB.parent).as_posix()}") == Part.OPEN


def test_the_one_stylesheet_holds_the_styles_of_every_area(anonymous):
    assert {path.name for path in (WEB / "static").glob("*.css")} == {f"{name}.css" for name in ("common", *AREAS)}
    served = anonymous.client.get("/static/style.css")
    assert served.headers["content-type"].startswith("text/css")
    places = [served.text.index((WEB / "static" / f"{name}.css").read_text(encoding="utf-8").strip())
              for name in ("common", *AREAS)]
    assert places == sorted(places)


@pytest.mark.parametrize("area", AREAS)
def test_the_styles_of_an_area_touch_only_its_pages(area):
    styles = re.sub(r"/\*.*?\*/", "", (WEB / "static" / f"{area}.css").read_text(encoding="utf-8"), flags=re.S)
    for selectors in re.findall(r"([^{};]+)\{", styles):
        if not selectors.strip().startswith("@"):
            for selector in selectors.split(","):
                assert selector.strip().startswith(f".area-{area}"), selector


def test_every_file_of_the_panel_goes_into_the_package():
    package = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = [pattern.removeprefix("**/") for pattern in package["tool"]["setuptools"]["package-data"]["kazimiesh"]]
    for path in WEB.rglob("*"):
        if path.is_file() and path.suffix not in (".py", ".pyc"):
            assert any(fnmatch(path.name, pattern) for pattern in patterns), path
