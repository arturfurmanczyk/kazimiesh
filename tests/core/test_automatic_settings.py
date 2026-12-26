import pytest
import yaml

from kazimiesh.core.settings import AutomaticSettings, SettingsError, load_settings


def one_app(**values):
    app = {"id": "demo-shop", "name": "Demo shop", "source": {"host": "demo.invalid", "user": "reader"},
           "code_path": "code", **values}
    return load_settings(yaml.safe_dump({"apps": [app]})).apps[0]


def test_it_is_off_unless_the_settings_say_otherwise():
    assert one_app(autonomy=3).automatic == AutomaticSettings(False, 5)
    assert one_app(automatic={"after_releases": 4}).automatic == AutomaticSettings(False, 4)
    assert one_app(release={"zone": "Europe/Warsaw"}, automatic={"enabled": True, "after_releases": 3}).automatic == AutomaticSettings(True, 3)


@pytest.mark.parametrize("given", [{"enabled": "yes"}, {"enabled": 1}, {"after_releases": 2}, {"after_releases": True},
                                   {"most_files": 9}, []])
def test_wrong_values_are_refused(given):
    with pytest.raises(SettingsError, match="automatic"):
        one_app(automatic=given)


def test_the_hours_need_a_zone():
    with pytest.raises(SettingsError, match="zone"):
        one_app(automatic={"enabled": True})
    one_app(automatic={"enabled": False})


@pytest.mark.parametrize("window, fits", [
    ("07:00-09:00", False), ("15:45-20:00", False), ("20:00-09:00", False), ("17:00-06:00", False),
    ("07:00-09:01", True), ("15:44-20:00", True), ("08:00-18:00", True), ("20:00-10:00", True), ("12:00-08:00", True),
    ("10:00-11:00", True)])
def test_a_window_that_leaves_no_hour_is_refused(window, fits):
    release = {"window": window, "zone": "Europe/Warsaw"}
    one_app(release=release)  # without the automation any window will do
    if fits:
        assert one_app(release=release, automatic={"enabled": True}).automatic.enabled
    else:
        with pytest.raises(SettingsError, match="no hour"):
            one_app(release=release, automatic={"enabled": True})
