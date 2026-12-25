import importlib.util
import traceback
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import kazimiesh.demo
from kazimiesh.core.export import DailyCount, ErrorCount, parse_export
from kazimiesh.core.settings import load_settings
from kazimiesh.demo.data import demo_export

DEMO = Path(kazimiesh.demo.__file__).parent
TODAY = date(2026, 1, 31)
FIRST = TODAY - timedelta(days=35)
DAYS = [FIRST + timedelta(days=n) for n in range(35)]


def shop_module(name):
    spec = importlib.util.spec_from_file_location(f"demo_shop_{name}", DEMO / "app" / "shop" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ac9_export_is_valid():
    export = parse_export(demo_export(TODAY))
    assert export.rejected == ()
    assert export.header.service_name == "demo-shop"
    assert export.header.service_version == "1.4.0"
    assert export.header.generated_at == datetime(2026, 1, 31, 2, tzinfo=timezone.utc)
    assert export.header.first_day == date(2025, 12, 27)
    assert export.header.last_day == date(2026, 1, 30)
    assert {row.day for row in export.rows} == set(DAYS)


def test_days_and_version_can_be_chosen():
    export = parse_export(demo_export(TODAY, days=3, version="2.0.0"))
    assert export.rejected == ()
    assert export.header.service_version == "2.0.0"
    assert (export.header.first_day, export.header.last_day) == (date(2026, 1, 28), date(2026, 1, 30))


def test_same_input_same_text():
    assert demo_export(TODAY) == demo_export(TODAY)


def test_counts_of_known_problems():
    rows = parse_export(demo_export(TODAY)).rows
    calls = Counter()
    errors = Counter()
    for row in rows:
        assert row.hour is None
        if isinstance(row, DailyCount):
            calls[row.day, row.operation, row.channel, row.error_type, row.distinct_items] += row.count
        else:
            assert isinstance(row, ErrorCount)
            assert (row.level, row.error_type, row.module) == ("error", "KeyError", "shop")
            assert row.code_location.startswith("shop/cart.py:")
            errors[row.day] += row.count

    expected = Counter()
    for index, day in enumerate(DAYS):
        expected[day, "search.query", "web", None, None] = 230
        expected[day, "search.query", "web", "internal_error", None] = 20 if index >= 21 else 10
        expected[day, "account.open", "web", None, None] = 90
        expected[day, "account.open", "web", "forbidden", None] = 10
        expected[day, "thumbnail.make", "job", None, 12] = 360
        expected[day, "cart.add", "web", None, None] = 400
    assert calls == expected
    # No errors on the 10th and 20th day, which are still days with calls.
    assert errors == {day: 3 for index, day in enumerate(DAYS) if index not in (9, 19)}


def test_error_location_points_to_the_failing_line():
    cart = shop_module("cart")
    with pytest.raises(KeyError) as error:
        cart.total([{"price": 100, "quantity": 1}])
    line = traceback.extract_tb(error.value.__traceback__)[-1].lineno
    locations = {
        row.code_location for row in parse_export(demo_export(TODAY)).rows if isinstance(row, ErrorCount)
    }
    assert locations == {f"shop/cart.py:{line}"}


def test_bugs_are_real():
    search = shop_module("search")
    with pytest.raises(IndexError):
        search.search("lamp", lambda query: [])

    thumbnails = shop_module("thumbnails")
    done = set()
    made = []
    thumbnails.run(["a.jpg"], done, made.append)
    thumbnails.run(["a.jpg"], done, made.append)
    assert made == ["a.jpg", "a.jpg"]


def test_shop_works_with_complete_data():
    cart = shop_module("cart")
    basket = []
    cart.add(basket, {"price": 200, "discount": 10}, 2)
    assert cart.total(basket) == 360

    hits = [{"name": "lamp", "score": 8}, {"name": "rug", "score": 1}]
    assert shop_module("search").search(" Lamp ", lambda query: hits) == hits[:1]


def test_settings_load():
    settings = load_settings((DEMO / "settings.yaml").read_text(encoding="utf-8"))
    (app,) = settings.apps
    assert app.id == "demo-shop"
    assert app.expected_codes == ("forbidden",)
    assert (DEMO / app.code_path / "shop" / "cart.py").is_file()
