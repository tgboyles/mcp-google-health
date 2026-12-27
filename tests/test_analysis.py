from datetime import date, timedelta

import pytest

from mcp_google_health.analysis import WEIGHT_AVERAGE, WEIGHT_CHANGE, correlate, daily_values

START = date(2026, 1, 1)


def rows(**metrics):
    length = len(next(iter(metrics.values())))
    return [{"date": (START + timedelta(days=n)).isoformat(),
             **{name: values[n] for name, values in metrics.items()}} for n in range(length)]


def compare(data, x="steps", y="calories", lag=0, start=START):
    return correlate(data, x, y, start, date.fromisoformat(data[-1]["date"]), lag)


def test_known_correlation():
    steps = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]
    calories = [2, 1, 4, 3, 6, 5, 8, 7, 10, 9, 12, 11]
    result = compare(rows(steps=steps, calories=calories))
    # Swapping neighbors gives squared rank differences of 12, so rho = 1 - 6*12/(12*143).
    assert result["correlation"] == result["rank_correlation"] == 0.96
    low, high = result["approximate_95_percent_range"]
    assert low < 0.96 < high <= 1


def test_missing_days_are_skipped_not_zero():
    steps = [*range(1, 13), None, 100]
    calories = [*range(1, 13), 5, None]
    result = compare(rows(steps=steps, calories=calories))
    assert result["correlation"] == 1
    assert (result["days_compared"], result["days_skipped"]) == (12, 2)


def test_lag_compares_with_later_days():
    pattern = [3, 9, 1, 7, 4, 8, 2, 6, 5, 9, 1, 3, 8, 2]
    data = rows(steps=pattern, calories=[0, 0, *pattern[:-2]])
    assert compare(data, lag=2)["correlation"] == 1
    assert compare(data, lag=2)["days_compared"] == 12
    assert compare(data)["correlation"] < 0.9


@pytest.mark.parametrize("steps, reason", [
    ([1, 2, 3], "at least"), ([5] * 12, "never changes")])
def test_no_number_without_enough_information(steps, reason):
    result = compare(rows(steps=steps, calories=list(range(len(steps)))))
    assert result["correlation"] is None and reason in result["reason"]


def test_lag_longer_than_the_range():
    result = compare(rows(steps=[1, 2], calories=[1, 2]), lag=5)
    assert (result["correlation"], result["days_compared"], result["days_skipped"]) == (None, 0, 0)


def test_weight_smoothing_needs_three_weigh_ins():
    data = rows(weight_kg=[80, None, 81, None, 82, None, None, None, 84])
    averages = list(daily_values(data, WEIGHT_AVERAGE).values())
    assert averages[:4] == [None] * 4 and averages[4] == 81
    # January 9 looks back to January 3, so the first weigh-in has dropped out.
    assert averages[8] == pytest.approx((81 + 82 + 84) / 3)


def test_weight_change_and_no_false_precision():
    data = rows(weight_kg=[80 + n * 0.1 for n in range(40)], steps=[n % 7 for n in range(40)])
    changes = daily_values(data, WEIGHT_CHANGE)
    assert changes[START + timedelta(days=8)] is None
    assert changes[START + timedelta(days=20)] == pytest.approx(0.7)
    assert "approximate_95_percent_range" not in compare(data, y=WEIGHT_AVERAGE)
