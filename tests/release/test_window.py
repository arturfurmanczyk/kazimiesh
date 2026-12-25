from datetime import UTC, datetime, time

import pytest

from kazimiesh.release.window import Window, in_window

MORNING = Window(time(7), time(9), "Europe/Warsaw")


def at(month, day, hour, minute=0, second=0):
    return datetime(2026, month, day, hour, minute, second, tzinfo=UTC)


@pytest.mark.parametrize("now, open_", [
    (at(1, 15, 5, 59, 59), False), (at(1, 15, 6), True), (at(1, 15, 7, 59, 59), True), (at(1, 15, 8), False),
    (at(7, 15, 4, 59), False), (at(7, 15, 5), True), (at(7, 15, 6, 59), True), (at(7, 15, 7), False),
])
def test_the_window_follows_the_clock_of_the_application(now, open_):
    assert in_window(now, MORNING) is open_


def test_the_window_moves_on_the_day_the_clocks_change():
    # 28 and 29 March, 24 and 25 October 2026.
    assert in_window(at(3, 28, 6), MORNING) and not in_window(at(3, 28, 5), MORNING)
    assert in_window(at(3, 29, 5), MORNING) and not in_window(at(3, 29, 7), MORNING)
    assert in_window(at(10, 24, 5), MORNING) and not in_window(at(10, 24, 7), MORNING)
    assert in_window(at(10, 25, 7), MORNING) and not in_window(at(10, 25, 5), MORNING)


def test_a_window_over_midnight():
    night = Window(time(23), time(1), "UTC")
    assert [in_window(at(1, 15, hour), night) for hour in (22, 23, 0, 1)] == [False, True, True, False]


def test_a_time_without_a_zone_is_refused():
    with pytest.raises(ValueError):
        in_window(datetime(2026, 1, 15, 7), MORNING)


@pytest.mark.parametrize("wrong", [
    (time(7), time(7), "UTC"), (time(7), time(9), "Nowhere/City"), (time(7), time(9), "../UTC"),
    (time(7, tzinfo=UTC), time(9), "UTC"),
])
def test_an_unclear_window_is_refused(wrong):
    with pytest.raises(ValueError):
        Window(*wrong)
