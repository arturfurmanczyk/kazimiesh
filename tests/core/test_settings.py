from decimal import Decimal

import pytest
import yaml

from kazimiesh.core.settings import (
    DEFAULT_SENSITIVE_PATHS,
    AppSettings,
    Settings,
    SettingsError,
    Source,
    is_closed,
    is_sensitive,
    load_settings,
)


def app_data(**changes):
    data = {
        "id": "demo-shop",
        "name": "Demo shop",
        "source": {"host": "demo.invalid", "user": "reader"},
        "code_path": "code",
    }
    data.update(changes)
    return data


def document(app=None, **top):
    return yaml.safe_dump({"apps": [app or app_data()], **top})


def without(data, key):
    return {k: v for k, v in data.items() if k != key}


def one_app(**changes):
    return load_settings(document(app_data(**changes))).apps[0]


def test_defaults():
    settings = load_settings(document())
    assert settings.max_open_cards == 5
    assert settings.problems_per_diagnosis == 3
    assert settings.monthly_limit_usd == Decimal("10")
    assert settings.apps == (
        AppSettings("demo-shop", "Demo shop", Source("demo.invalid", "reader", 22), "code"),
    )
    assert settings.apps[0].autonomy == 1
    assert settings.apps[0].release_by == "version"


def test_all_values_are_read():
    app = app_data(
        source={"host": "demo.invalid", "user": "reader", "port": 2222},
        release_by="date",
        expected_codes=["forbidden"],
        sensitive_paths=["shop/vat/*"],
        autonomy=3,
    )
    settings = load_settings(
        document(app, max_open_cards=1, problems_per_diagnosis=2, monthly_limit_usd=0.1)
    )
    assert settings == Settings(
        apps=(
            AppSettings(
                "demo-shop", "Demo shop", Source("demo.invalid", "reader", 2222), "code",
                "date", ("forbidden",), ("shop/vat/*",), 3,
            ),
        ),
        max_open_cards=1,
        problems_per_diagnosis=2,
        monthly_limit_usd=Decimal("0.1"),
    )


def test_cost_limit_of_zero_is_allowed():
    assert load_settings(document(monthly_limit_usd=0)).monthly_limit_usd == Decimal("0")


def test_ac4_default_sensitive_paths_cannot_be_removed():
    assert is_sensitive("shop/auth/login.py", one_app(sensitive_paths=[]))


def test_ac4_windows_and_capital_paths():
    app = one_app()
    assert is_sensitive("Shop\\Checkout\\Total.py", app)
    assert not is_sensitive("shop/search.py", app)


@pytest.mark.parametrize(
    "path", ["CLAUDE.md", "./CLAUDE.md", ".\\docs\\Agents.md", "./.github/workflows/a.yml", ".ENV"]
)
def test_leading_dot_slash_and_case_are_ignored(path):
    assert ".github/*" in DEFAULT_SENSITIVE_PATHS
    assert is_sensitive(path, one_app())


def test_application_pattern_is_added():
    assert not is_sensitive("shop/vat/rate.py", one_app())
    assert is_sensitive("shop/vat/rate.py", one_app(sensitive_paths=["shop/vat/*"]))
    assert is_sensitive("shop/vat/rate.py", one_app(sensitive_paths=["Shop\\VAT\\*"]))


def test_error_does_not_show_the_value():
    with pytest.raises(SettingsError) as error:
        load_settings(document(app_data(autonomy="hunter2")))
    assert "autonomy" in str(error.value)
    assert "hunter2" not in str(error.value)


@pytest.mark.parametrize(
    "text",
    [
        "apps: [hunter2",
        "apps: *hunter2",
        "apps: !!python/name:hunter2",
        "when: 2026-99-99",
        "? [hunter2]\n: 1",
    ],
)
def test_unreadable_yaml_does_not_show_the_content(text):
    with pytest.raises(SettingsError) as error:
        load_settings(text)
    assert "hunter2" not in str(error.value)
    assert error.value.__suppress_context__


APP = app_data()
SOURCE = APP["source"]

BAD = {
    "empty file": ("", "settings"),
    "not a mapping": ("- hunter2", "settings"),
    "unknown top key": (document(extra="hunter2"), "extra"),
    "unknown app key": (document(app_data(extra="hunter2")), "extra"),
    "unknown source key": (document(app_data(source={**SOURCE, "password": "hunter2"})), "password"),
    "missing apps": ("max_open_cards: 5", "apps"),
    "missing id": (document(without(APP, "id")), "id"),
    "missing name": (document(without(APP, "name")), "name"),
    "missing code_path": (document(without(APP, "code_path")), "code_path"),
    "missing host": (document(app_data(source=without(SOURCE, "host"))), "host"),
    "missing user": (document(app_data(source=without(SOURCE, "user"))), "user"),
    "no apps": ("apps: []", "apps"),
    "apps not a list": ("apps: hunter2", "apps"),
    "app not a mapping": ("apps: [hunter2]", "apps"),
    "same id twice": (yaml.safe_dump({"apps": [APP, APP]}), "id"),
    "id with capitals": (document(app_data(id="Hunter2")), "id"),
    "id too long": (document(app_data(id="a" * 41)), "id"),
    "id with newline": (document(app_data(id="shop\n")), "id"),
    "name not text": (document(app_data(name=7)), "name"),
    "name empty": (document(app_data(name="")), "name"),
    "source not a mapping": (document(app_data(source="hunter2")), "source"),
    "port as text": (document(app_data(source={**SOURCE, "port": "22"})), "port"),
    "port as bool": (document(app_data(source={**SOURCE, "port": True})), "port"),
    "port too big": (document(app_data(source={**SOURCE, "port": 65536})), "port"),
    "release_by": (document(app_data(release_by="hunter2")), "release_by"),
    "codes not a list": (document(app_data(expected_codes="hunter2")), "expected_codes"),
    "code not text": (document(app_data(expected_codes=[1])), "expected_codes"),
    "paths null": (document(app_data(sensitive_paths=None)), "sensitive_paths"),
    "autonomy 0": (document(app_data(autonomy=0)), "autonomy"),
    "autonomy 4": (document(app_data(autonomy=4)), "autonomy"),
    "autonomy true": (document(app_data(autonomy=True)), "autonomy"),
    "autonomy float": (document(app_data(autonomy=1.0)), "autonomy"),
    "no open cards": (document(max_open_cards=0), "max_open_cards"),
    "cards as bool": (document(max_open_cards=True), "max_open_cards"),
    "no problems": (document(problems_per_diagnosis=0), "problems_per_diagnosis"),
    "problems as text": (document(problems_per_diagnosis="3"), "problems_per_diagnosis"),
    "negative cost": (document(monthly_limit_usd=-0.01), "monthly_limit_usd"),
    "cost as text": (document(monthly_limit_usd="hunter2"), "monthly_limit_usd"),
    "cost as bool": (document(monthly_limit_usd=True), "monthly_limit_usd"),
    "cost nan": (document(monthly_limit_usd=float("nan")), "monthly_limit_usd"),
    "cost infinite": (document(monthly_limit_usd=float("inf")), "monthly_limit_usd"),
}


@pytest.mark.parametrize(("text", "key"), BAD.values(), ids=BAD.keys())
def test_bad_settings_name_the_key(text, key):
    with pytest.raises(SettingsError) as error:
        load_settings(text)
    assert key in str(error.value)
    assert "hunter2" not in str(error.value).lower()


@pytest.mark.parametrize("key", ["host", "user"])
@pytest.mark.parametrize("value", ["-oProxyCommand=x", "a b", "a;b"])
def test_ssh_names_cannot_become_options(key, value):
    source = {**app_data()["source"], key: value}
    with pytest.raises(SettingsError, match=key) as error:
        load_settings(document(app_data(source=source)))
    assert value not in str(error.value)


def test_repeated_key_is_refused():
    with pytest.raises(SettingsError):
        load_settings(document() + "\nmax_open_cards: 5\nmax_open_cards: 50\n")


def test_model_can_be_chosen():
    assert load_settings(document(model="some-model")).model == "some-model"


APP = "apps:\n  - {id: demo-shop, name: Demo, source: {host: h.invalid, user: u}, code_path: app"


def test_the_workshop_and_releases_are_off_unless_switched_on():
    (app,) = load_settings(APP + "}").apps
    assert app.workshop.enabled is False and app.release.enabled is False
    (app,) = load_settings(APP + ", workshop: {command: [make]}, release: {remote: 'git@h.invalid:shop'}}").apps
    assert app.workshop.enabled is False and app.release.enabled is False
    assert app.workshop.command == ("make",)


def test_a_full_loop_can_be_described():
    (app,) = load_settings(
        APP + ", workshop: {enabled: true, test_folders: [spec]}, release: {enabled: true, remote: 'git@h.invalid:shop',"
        " branch: live, server: {host: s.invalid, user: d}, window: '07:00-09:00', zone: Europe/Warsaw}}").apps
    assert app.workshop.enabled and app.workshop.test_folders == ("spec",)
    release = app.release
    assert (release.enabled, release.branch, release.server.host) == (True, "live", "s.invalid")
    assert [hour.hour for hour in release.window] == [7, 9] and release.zone == "Europe/Warsaw"


@pytest.mark.parametrize("wrong", [
    "workshop: {enabled: 'yes'}", "workshop: {enabled: 1}", "workshop: {image: x}", "workshop: {test_folders: []}",
    "release: {enabled: true}", "release: {remote: '--upload-pack=x'}", "release: {window: '07:00'}",
    "release: {window: '07:00-07:00'}", "release: {zone: Nowhere/City}", "release: {branch: '-d'}",
])
def test_an_unclear_loop_is_refused(wrong):
    with pytest.raises(SettingsError):
        load_settings(f"{APP}, {wrong}}}")


def test_the_reviewer_must_be_another_model():
    same = "\nmodel: claude-opus-5-6\n"
    assert load_settings(APP + "}" + same).model == "claude-opus-5-6"
    with pytest.raises(SettingsError, match="reviewer_model"):
        load_settings(APP + ", workshop: {enabled: true}}" + same)


PRICE = "\nopenrouter_prices: {maker/model-1.0: {input: 0.15, output: 0.7}}\n"


def test_a_model_of_openrouter_may_do_any_of_the_work():
    settings = load_settings(APP + ", workshop: {enabled: true}}" + PRICE + "author_model: maker/model-1.0\n")
    assert settings.author_model == "maker/model-1.0" and settings.model == "claude-sonnet-5-6"
    assert settings.openrouter_prices == {"maker/model-1.0": (Decimal("0.15"), Decimal("0.7"))}
    for key in ("model", "reviewer_model"):
        assert getattr(load_settings(APP + "}" + PRICE + f"{key}: maker/model-1.0\n"), key) == "maker/model-1.0"


@pytest.mark.parametrize("key", ["model", "author_model", "reviewer_model"])
def test_a_model_of_openrouter_needs_its_highest_price(key):
    with pytest.raises(SettingsError, match=key):
        load_settings(APP + "}" + PRICE + f"{key}: maker/other\n")


@pytest.mark.parametrize("prices", [
    "[]", "{claude-opus-5-6: {input: 1, output: 1}}", "{'maker/model:online': {input: 1, output: 1}}",
    "{'~maker/model': {input: 1, output: 1}}", "{maker/model: {input: 1}}", "{maker/model: {input: -1, output: 1}}",
    "{maker/model: 1}",
])
def test_unclear_prices_are_refused(prices):
    with pytest.raises(SettingsError, match="openrouter_prices"):
        load_settings(APP + "}\nopenrouter_prices: " + prices)


def test_the_same_model_through_openrouter_is_not_another_reviewer():
    text = (APP + ", workshop: {enabled: true}}\nopenrouter_prices: {anthropic/claude-opus-5.6: {input: 5, output: 25}}"
            "\nauthor_model: anthropic/claude-opus-5.6\n")
    with pytest.raises(SettingsError, match="reviewer_model"):
        load_settings(text)


def test_the_code_may_come_from_a_repository_instead_of_a_folder():
    text = APP.replace("code_path: app", "code_remote: 'git@git.invalid:me/shop.git'")
    (app,) = load_settings(text + "}").apps
    assert (app.code_remote, app.code_tag, app.code_path) == ("git@git.invalid:me/shop.git", "v{version}", "")
    assert load_settings(text + ", code_tag: 'release-{version}'}").apps[0].code_tag == "release-{version}"


@pytest.mark.parametrize("wrong", [
    "code_path: app, code_remote: x", "code_remote: '--upload-pack=x'", "code_remote: x, code_tag: v1", "autonomy: 1",
    "code_path: app, code_branch: live", "code_remote: x, code_branch: live, code_tag: 'v{version}'", "code_remote: x, code_branch: ''", "code_remote: x, code_branch: 'fix#1'", "code_remote: x, code_branch: '--all'",
])
def test_an_unclear_place_of_the_code_is_refused(wrong):
    with pytest.raises(SettingsError):
        load_settings(APP.replace("code_path: app", wrong) + "}")


@pytest.mark.parametrize("wrong", [
    "hidden_paths: docs", "hidden_paths: [/docs]", "hidden_paths: [docs/]", "hidden_paths: ['../x']",
    "hidden_paths: ['docs\\\\x']", "shown_paths: ['shop/*']",
    "visible_paths: ['app/*']", "visible_paths: []", "visible_paths: [app/]", "visible_paths: ['.']",
])
def test_a_path_that_could_never_fit_is_refused(wrong):
    with pytest.raises(SettingsError, match="_paths"):
        load_settings(f"{APP}, {wrong}}}")


def test_a_branch_to_follow():
    text = APP.replace("code_path: app", "code_remote: 'git@git.invalid:me/shop.git', code_branch: live")
    assert load_settings(text + "}").apps[0].code_branch == "live"
    assert load_settings(APP + "}").apps[0].code_branch == ""


def test_visible_paths():
    assert load_settings(APP + ", visible_paths: [app, lib/own]}").apps[0].visible_paths == ("app", "lib/own")
    assert load_settings(APP + "}").apps[0].visible_paths == ()


def test_hidden_and_shown_paths():
    (app,) = load_settings(APP + ", hidden_paths: [docs, 'customers/*'], shown_paths: [shop/credentials.py]}").apps
    assert app.hidden_paths == ("docs", "customers/*") and app.shown_paths == ("shop/credentials.py",)


@pytest.mark.parametrize("path, closed", [
    ("composer.lock", True), ("Composer.LOCK", True), ("db/migrations/0002.py", True), ("db/migrations", True),
    ("shop/db/migrations/0002.py", False), ("api/v2/schema.sql", True), ("./composer.lock", True), ("shop/cart.py", False)])
def test_closed_paths_and_all_below_them(path, closed):
    app = one_app(closed_paths=["composer.lock", "db/migrations", "*.sql"])
    assert is_closed(path, app) is closed
    assert not is_closed(path, one_app())


@pytest.mark.parametrize("wrong", ["db", ["/db"], ["db/"], ["a\\b"], [""], ["../db"], ["**/*.sql"], ["db/**"]])
def test_a_closed_path_that_could_never_fit_is_refused(wrong):
    with pytest.raises(SettingsError, match="closed_paths"):
        one_app(closed_paths=wrong)


SITE_ONLY = "apps: [{id: demo-site, name: Demo site, project: demo}]"


def test_settings_without_projects_work_as_before():
    app = load_settings(document()).apps[0]
    assert (app.project_id, app.connection, app.watched, app.has_code) == ("demo-shop", "module", True, True)


def test_a_part_of_a_project_says_how_it_is_connected():
    app = one_app(project="demo", connection="connector")
    assert (app.project_id, app.connection) == ("demo", "connector")


@pytest.mark.parametrize("key, value", [("project", "Not A Name"), ("project", ""), ("connection", "cable")])
def test_a_wrong_project_or_connection_is_refused(key, value):
    with pytest.raises(SettingsError, match=key):
        one_app(**{key: value})


def test_a_part_may_have_no_source_and_no_code():
    site = load_settings(SITE_ONLY).apps[0]
    assert not site.watched and not site.has_code
    assert (site.source, site.code_path, site.code_remote) == (None, "", "")


def test_a_part_may_have_code_and_no_source():
    app = load_settings(document(without(app_data(), "source"))).apps[0]
    assert app.has_code and not app.watched


def test_a_watched_part_still_needs_its_code():
    with pytest.raises(SettingsError, match="missing key code_path"):
        load_settings(document(without(app_data(), "code_path")))


def test_kazimiesh_itself_is_watched_and_has_code():
    own = load_settings("apps: [{id: kazimiesh, name: K, own: true}]").apps[0]
    assert own.watched and own.has_code


def test_without_a_source_no_version_names_a_tag():
    data = without(without(app_data(code_remote="git@git.invalid:demo/site.git"), "code_path"), "source")
    with pytest.raises(SettingsError, match="code_branch"):
        load_settings(document(data))
    assert load_settings(document(data | {"code_branch": "main"})).apps[0].has_code


@pytest.mark.parametrize("missing", [("source", "code_path"), ("source",)])
@pytest.mark.parametrize("switch", [{"workshop": {"enabled": True}}, {"release": {"enabled": True, "remote": "x"}}])
def test_nothing_is_switched_on_for_a_part_without_source_or_code(missing, switch):
    data = app_data(**switch)
    for key in missing:
        del data[key]
    with pytest.raises(SettingsError, match="without a source or code"):
        load_settings(document(data))
