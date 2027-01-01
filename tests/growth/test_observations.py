from datetime import date

import pytest

from kazimiesh.core.db import connect
from kazimiesh.core.observations import Observation, ObservationKind
from kazimiesh.core.profiles import MetricOf, PathOf, Profile
from kazimiesh.growth.observations import MAX_OBSERVATIONS, SqliteObservations, accept

D1, D2, D3 = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
PROFILE = Profile(
    "demo", "Demo shop", "goal", None, None,
    paths=(PathOf("buy", "demo-shop", ("product", "cart")), PathOf("read", "demo-site", ("home", "post"))),
    actions=(("demo-shop", "add-to-cart"), ("demo-site", "subscribe")),
    metrics=(MetricOf("load-time", "demo-shop", "lower", ("home",)),),
    feedback=("idea",), sensitive_paths={},
)


def step(path, name, day=D1, count=5, device="phone"):
    return Observation(ObservationKind.STEP_COUNT, day, path, step=name, device=device, count=count)


def action(name, day=D1):
    return Observation(ObservationKind.ACTION_COUNT, day, name, device="phone", count=2, succeeded=1)


def metric(name, area=None, day=D1):
    return Observation(ObservationKind.METRIC, day, name, area=area, device="phone", value=1.0)


CHECK = Observation(ObservationKind.CHECK_RESULT, D1, "buy", hour=1, step="cart", outcome="ok")
FEEDBACK = Observation(ObservationKind.FEEDBACK_COUNT, D1, "idea", count=1)


def test_names_of_the_profile_are_kept():
    rows = [step("buy", "cart"), action("add-to-cart"), metric("load-time"), metric("load-time", "home"), FEEDBACK]
    assert accept("demo-shop", PROFILE, rows) == (rows, {})


def test_names_outside_the_profile_are_refused_and_counted():
    kept, refused = accept("demo-shop", PROFILE, [step("buy", "cart"), step("buy", "secret"), step("sell", "cart")])
    assert len(kept) == 1 and refused == {"unknown_name": 2}


@pytest.mark.parametrize("row", [
    step("read", "home"), action("subscribe"), action("buy-now"), metric("other"), metric("load-time", "cart"),
    Observation(ObservationKind.FEEDBACK_COUNT, D1, "complaint", count=1),
])
def test_what_belongs_elsewhere_or_nowhere_is_refused(row):
    assert accept("demo-shop", PROFILE, [row]) == ([], {"unknown_name": 1})


def test_the_checks_of_a_robot_are_refused_under_a_reason_of_their_own():
    # No profile names them yet, and that says nothing about a renamed button or step.
    assert accept("demo-shop", PROFILE, [CHECK]) == ([], {"not_kept_yet": 1})


def test_without_a_profile_nothing_is_kept():
    assert accept("demo-shop", None, [step("buy", "cart")]) == ([], {"no_profile": 1})
    assert accept("demo-shop", None, []) == ([], {})


def test_the_limit_of_one_export():
    assert MAX_OBSERVATIONS == 5_000


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "db")
    yield connection
    connection.close()


def kinds_left(conn):
    return [row[0] for row in conn.execute("SELECT kind FROM observations ORDER BY id")]


def test_a_source_replaces_only_its_own_days(conn):
    store = SqliteObservations(conn)
    store.save("demo-shop", "robot", D1, D1, [CHECK])
    store.save("demo-shop", "app", D1, D1, [step("buy", "cart")])
    store.save("demo-shop", "app", D1, D1, [])
    assert kinds_left(conn) == ["check_result"]


def test_a_saved_day_is_covered_also_without_rows(conn):
    store = SqliteObservations(conn)
    store.save("demo-shop", "app", D1, D2, [step("buy", "cart", D2)])
    assert store.covered("demo-shop", D1, D3) == [D1, D2]
    assert store.covered("demo-shop", D2, D3) == [D2]
    assert store.covered("other-app", D1, D3) == []


def test_a_day_of_two_sources_is_covered_once(conn):
    store = SqliteObservations(conn)
    store.save("demo-shop", "app", D1, D1, [])
    store.save("demo-shop", "robot", D1, D2, [])
    assert store.covered("demo-shop", D1, D3) == [D1, D2]
    assert store.covered("demo-shop", D1, D3, source="app") == [D1]


def test_rows_come_back_as_they_were(conn):
    store = SqliteObservations(conn)
    wanted = [step("buy", "cart", D1), step("buy", "product", D2, device="computer")]
    store.save("demo-shop", "app", D1, D2, [*wanted, step("other", "cart"), action("add-to-cart"), CHECK])
    assert store.rows("demo-shop", ObservationKind.STEP_COUNT, "buy", D1, D3) == wanted
    assert store.rows("demo-shop", ObservationKind.STEP_COUNT, "buy", D2, D3) == wanted[1:]
    assert store.rows("demo-shop", ObservationKind.CHECK_RESULT, "buy", D1, D3) == [CHECK]
    assert store.rows("demo-shop", ObservationKind.STEP_COUNT, "buy", D1, D3, source="robot") == []
