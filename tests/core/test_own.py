from pathlib import Path

import pytest

from kazimiesh.core.own import Part, code_folder, is_own_code, part_of
from kazimiesh.core.settings import AppSettings, SettingsError, is_closed, load_settings

ROOT = Path(__file__).resolve().parents[2]
OWN = "  - {id: kazimiesh, name: Kazimiesh, own: true%s}\n"
SHOP = "  - {id: demo-shop, name: Shop, source: {host: h, user: u}, code_path: app}\n"


def load(*apps):
    return load_settings("apps:\n" + "".join(apps))


@pytest.mark.parametrize("path", [
    "diagnosis/risk.py", "diagnosis/budget.py", "core/settings.py", "core/pauses.py", "workshop/runner.py",
    "workshop/tester.py", "workshop/paths.py", "workshop/talk.py", "diagnosis/code.py", "core/export.py", "web/auth.py",
    "web/app.py", "release/gate.py", "release/flow.py", "releases.py", "changes/automation.py", "outcomes/run.py",
    "analytics/report.py", "core/own.py", "signals/own.py", "service.py", "a_new_file.py", "web/templates/login.html",
    "web/templates/change.html", "web/templates/analytics.html", "web/locale/../../release/gate.py",
    "web/locale/en.json", "web/locale/en/../../app.py", "web/routes/signin.py", "web/panel.py", "web/static/fonts/x.woff2",
    "signals/queue.py/x", "Signals/queue.py", "signals/queue.py\n", "web/templates/../auth.py"])
def test_what_no_list_names_is_closed(path):
    assert part_of(f"src/kazimiesh/{path}") == part_of(f"kazimiesh/{path}") == Part.CLOSED


@pytest.mark.parametrize("path", [
    "Dockerfile", "compose.yaml", "tests/web/test_app.py", "scripts/test.py", "README.md", "", "signals/queue.py",
    "/src/kazimiesh/signals/queue.py", "x/src/kazimiesh/signals/queue.py", "src\\kazimiesh\\signals\\queue.py",
    "./src/kazimiesh/signals/queue.py"])
def test_what_is_outside_the_package_is_closed(path):
    assert part_of(path) == Part.CLOSED


@pytest.mark.parametrize("path, part", [
    ("signals/queue.py", Part.ORDINARY), ("cards/store.py", Part.ORDINARY), ("cards/order.py", Part.ORDINARY),
    ("web/templates/project.html", Part.ORDINARY), ("web/static/common.css", Part.ORDINARY),
    ("notify/telegram.py", Part.ORDINARY), ("diagnosis/prompt.py", Part.ORDINARY), ("core/schema.sql", Part.ORDINARY),
    ("web/locale/en/common.json", Part.OPEN), ("web/locale/pl/score.json", Part.OPEN)])
def test_the_named_parts_exist(path, part):
    assert part_of(f"src/kazimiesh/{path}") == part
    assert (ROOT / "src" / "kazimiesh" / path).is_file()  # a list of files that moved would close them unnoticed


def test_the_own_application_needs_no_source_and_comes_last():
    settings = load(SHOP, OWN % "")
    own = settings.apps[-1]
    assert own.own and own.source is None and settings.own_app is own
    assert own.visible_paths == ("kazimiesh",) and own.release_by == "date"
    assert not (own.workshop.enabled or own.release.enabled or own.release.remote or own.automatic.enabled) and own.autonomy == 1
    assert load(SHOP).own_app is None and not load(SHOP).apps[0].own
    assert load(OWN % ", expected_codes: [timeout]").own_app.expected_codes == ("timeout",)


@pytest.mark.parametrize("more", [
    ", workshop: {enabled: true}", ", workshop: {}", ", release: {}", ", automatic: {}", ", autonomy: 3", ", code_path: x",
    ", code_remote: x", ", source: {host: h, user: u}", ", closed_paths: []", ", visible_paths: [a]", ", hidden_paths: [a]",
    ", sensitive_paths: [a]"])
def test_nothing_can_be_switched_on_for_itself(more):
    with pytest.raises(SettingsError, match=more[2:].partition(":")[0]):
        load(OWN % more)


@pytest.mark.parametrize("apps", [(OWN % "", SHOP), (OWN % "", SHOP, SHOP.replace('demo-shop', 'x'))])
def test_it_is_one_and_stands_last(apps):
    with pytest.raises(SettingsError, match="last"):
        load(*apps)


def test_own_must_be_a_yes_or_no():
    with pytest.raises(SettingsError, match="own"):
        load(OWN.replace("true", "1") % "")
    assert not load(SHOP.replace("}\n", ", own: false}\n")).apps[0].own


def test_the_settings_close_what_the_lists_close():
    own = load(OWN % "").own_app
    assert is_closed("kazimiesh/release/gate.py", own) and not is_closed("kazimiesh/signals/queue.py", own)
    assert not is_closed("kazimiesh/release/gate.py", AppSettings("a", "A", None, "x"))


def test_its_own_code_is_known_whatever_it_is_called(tmp_path):
    assert is_own_code(ROOT) and is_own_code(code_folder()) and not is_own_code(tmp_path)
    assert (code_folder() / "kazimiesh" / "service.py").is_file()


def test_an_old_copy_of_its_code_is_known_too(tmp_path):
    gate = tmp_path / "src" / "kazimiesh" / "release" / "gate.py"
    gate.parent.mkdir(parents=True)
    gate.write_text("")
    assert is_own_code(tmp_path)


def test_its_id_is_fixed_so_that_a_new_name_gives_no_new_limits():
    with pytest.raises(SettingsError, match="id"):
        load(OWN.replace("id: kazimiesh", "id: other") % "")
