from decimal import Decimal

import pytest

from kazimiesh.core.profiles import MetricOf, PathOf, with_profiles
from kazimiesh.core.settings import SettingsError, load_settings
from kazimiesh.growth.types import Expected, Measure, MeasureKind

SETTINGS = load_settings("""
apps:
  - {id: demo-shop, name: Demo shop, project: demo, source: {host: demo.invalid, user: reader}, code_path: code,
     sensitive_paths: [shop/vat/*]}
  - {id: demo-site, name: Demo site, project: demo}
  - {id: other-app, name: Other, source: {host: demo.invalid, user: reader}, code_path: other}
""")

DEMO = """
name: Demo shop
goal: More visitors finish an order, at least 5 of 100.
target: {app: demo-shop, path: buy, from: product, to: order, value: 0.05}
paths:
  buy: {app: demo-shop, steps: [product, cart, order]}
actions: {demo-shop: [add-to-cart]}
metrics:
  load-time: {app: demo-shop, better: lower, areas: [home, product]}
feedback: [idea, problem]
sensitive_paths: {demo-shop: ["shop/coupons.py"]}
monthly_limit_usd: 2
"""


def test_a_profile_is_read_whole():
    profile = with_profiles(SETTINGS, {"demo": DEMO}).profiles["demo"]
    assert (profile.id, profile.name, profile.target_app) == ("demo", "Demo shop", "demo-shop")
    assert profile.target == Expected(Measure(MeasureKind.STEP_SHARE, "buy", "product", "order"), 0.05, 28)
    assert profile.paths == (PathOf("buy", "demo-shop", ("product", "cart", "order")),)
    assert profile.actions == (("demo-shop", "add-to-cart"),)
    assert profile.metrics == (MetricOf("load-time", "demo-shop", "lower", ("home", "product")),)
    assert profile.feedback == ("idea", "problem")
    assert profile.sensitive_paths == {"demo-shop": ("shop/coupons.py",)}
    assert profile.monthly_limit_usd == Decimal("2")


def test_a_profile_needs_only_a_name_and_a_goal():
    profile = with_profiles(SETTINGS, {"demo": "{name: D, goal: g}"}).profiles["demo"]
    assert (profile.target, profile.target_app, profile.paths, profile.actions) == (None, None, (), ())
    assert profile.monthly_limit_usd == Decimal("3")


def test_a_profile_only_adds_sensitive_paths():
    app = with_profiles(SETTINGS, {"demo": DEMO}).apps[0]
    assert set(SETTINGS.apps[0].sensitive_paths) < set(app.sensitive_paths)
    assert "shop/coupons.py" in app.sensitive_paths


def test_the_profile_of_an_app_is_that_of_its_project():
    settings = with_profiles(SETTINGS, {"demo": DEMO})
    assert settings.profile_of("demo-shop") is settings.profile_of("demo-site") is settings.profiles["demo"]
    assert settings.profile_of("other-app") is None and settings.profile_of("nobody") is None
    assert SETTINGS.profiles == {} and SETTINGS.profile_of("demo-shop") is None


@pytest.mark.parametrize("change, message", [
    ("monthly_limit_usd: 3.01", "monthly_limit_usd"),       # higher than the shared limit
    ("closed_paths: []", "unknown key"),                    # cannot loosen anything
    ("actions: {other-app: [x]}", "actions"),               # a part of another project
    ("paths: {buy: {app: other-app, steps: [a, b]}}", "paths.buy.app"),
    ("metrics: {m: {app: other-app, better: lower}}", "metrics.m.app"),
    ("sensitive_paths: {other-app: [x]}", "sensitive_paths"),
    ("target: {app: other-app, path: buy, from: product, to: order, value: 0.05}", "target.app"),
    ("target: {app: demo-shop, path: sell, from: product, to: order, value: 0.05}", "target.path"),
    ("target: {app: demo-shop, path: buy, from: order, to: product, value: 0.05}", "target"),
    ("target: {app: demo-shop, path: buy, from: product, to: order, value: 1.5}", "target.value"),
    ("paths: {Buy Now: {app: demo-shop, steps: [a, b]}}", "paths"),
    ("paths: {buy: {app: demo-shop, steps: [a]}}", "paths.buy.steps"),
    ("paths: {buy: {app: demo-shop, steps: [a, a]}}", "paths.buy.steps"),
    ("paths: {buy: {app: demo-shop, steps: [a, B]}}", "paths.buy.steps"),
    ("actions: {demo-shop: [Add To Cart]}", "actions"),
    ("metrics: {m: {app: demo-shop, better: faster}}", "metrics.m.better"),
    ("metrics: {m: {app: demo-shop, better: lower, areas: [Home]}}", "metrics.m.areas"),
    ("feedback: [Idea]", "feedback"),
    ("name: ''", "name"),
])
def test_a_profile_cannot_loosen_or_reach_out(change, message):
    key = change.split(":")[0]
    lines, skipping = [], False
    for line in DEMO.strip().splitlines():  # the change takes the place of that key and what is under it
        if not line.startswith(" "):
            skipping = line.startswith(key + ":")
        if not skipping:
            lines.append(line)
    text = "\n".join([*lines, change])
    with pytest.raises(SettingsError, match=message) as error:
        with_profiles(SETTINGS, {"demo": text})
    assert "profiles/demo.yaml" in str(error.value)


@pytest.mark.parametrize("texts", [{"gone": DEMO}, {"Not A Name": DEMO}])
def test_a_profile_without_a_project_is_refused(texts):
    with pytest.raises(SettingsError, match="profiles"):
        with_profiles(SETTINGS, texts)


@pytest.mark.parametrize("text", ["name: [", "just words", "name: a\nname: b\ngoal: g"])
def test_a_refusal_never_quotes_the_file(text):
    with pytest.raises(SettingsError) as error:
        with_profiles(SETTINGS, {"demo": text})
    assert "words" not in str(error.value) and "[" not in str(error.value)


SITE = """
name: Demo shop
goal: The site loads fast.
metrics:
  load-time: {app: demo-shop, better: lower}
  visits: {app: demo-site, better: higher}
"""


@pytest.mark.parametrize("value", [0, 2, 2.5])
def test_a_target_can_be_a_metric_of_a_part(value):
    text = SITE + f"target: {{app: demo-site, metric: visits, value: {value}}}"
    profile = with_profiles(SETTINGS, {"demo": text}).profiles["demo"]
    assert profile.target == Expected(Measure(MeasureKind.METRIC, "visits"), float(value), 28)
    assert type(profile.target.target) is float and profile.target_app == "demo-site"


@pytest.mark.parametrize("target, message", [
    ("{app: demo-site, metric: load-time, value: 2}", "target.metric"),  # of another application
    ("{app: demo-site, metric: speed, value: 2}", "target.metric"),
    ("{app: demo-site, metric: [visits], value: 2}", "target.metric"),
    ("{app: other-app, metric: visits, value: 2}", "target.app"),
    ("{app: demo-site, metric: visits}", "missing key value"),
    ("{app: demo-site, metric: visits, value: -1}", "target.value"),
    ("{app: demo-site, metric: visits, value: .inf}", "target.value"),
    ("{app: demo-site, metric: visits, value: .nan}", "target.value"),
    ("{app: demo-site, metric: visits, value: true}", "target.value"),
    ("{app: demo-site, metric: visits, value: " + "9" * 400 + "}", "target.value"),
    ("{app: demo-site, metric: visits, value: 2, path: buy}", "unknown key path"),
    ("{app: demo-site, metric: visits, value: 2, from: a, to: b}", "unknown key from"),
])
def test_a_target_of_a_metric_is_checked(target, message):
    with pytest.raises(SettingsError, match=message) as error:
        with_profiles(SETTINGS, {"demo": SITE + "target: " + target})
    assert "profiles/demo.yaml" in str(error.value)
