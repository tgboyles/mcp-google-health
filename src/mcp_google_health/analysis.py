"""Correlation between two daily metrics."""
import math
import statistics
from datetime import date, timedelta

MIN_PAIRS = 10
AVERAGE_DAYS = 7
MIN_WEIGH_INS = 3
WEIGHT_AVERAGE = "weight_kg_7day_avg"
WEIGHT_CHANGE = "weight_kg_7day_change"
# Days of weight needed before the first day, to fill the averages.
LEAD_DAYS = 2 * AVERAGE_DAYS - 1


def _weight_average(weights, day):
    window = [weights.get(day - timedelta(days=back)) for back in range(AVERAGE_DAYS)]
    known = [value for value in window if value is not None]
    return statistics.fmean(known) if len(known) >= MIN_WEIGH_INS else None


def daily_values(rows, metric):
    """Return {date: value or None}, computing the smoothed weight metrics."""
    if metric not in (WEIGHT_AVERAGE, WEIGHT_CHANGE):
        return {date.fromisoformat(row["date"]): row[metric] for row in rows}
    weights = daily_values(rows, "weight_kg")
    averages = {day: _weight_average(weights, day) for day in weights}
    if metric == WEIGHT_AVERAGE:
        return averages
    changes = {}
    for day, average in averages.items():
        before = averages.get(day - timedelta(days=AVERAGE_DAYS))
        changes[day] = None if None in (average, before) else average - before
    return changes


def correlate(rows, x, y, start_date, end_date, lag_days):
    """Compare x on each day with y lag_days later, skipping days missing either."""
    xs, ys = daily_values(rows, x), daily_values(rows, y)
    pairs, days = [], (end_date - start_date).days + 1 - lag_days
    for index in range(days):
        day = start_date + timedelta(days=index)
        pair = xs.get(day), ys.get(day + timedelta(days=lag_days))
        if None not in pair:
            pairs.append(pair)
    result = {"x": x, "y": y, "lag_days": lag_days, "days_compared": len(pairs),
              "days_skipped": max(days, 0) - len(pairs)}
    if len(pairs) < MIN_PAIRS:
        return result | {"correlation": None,
                         "reason": f"Needs at least {MIN_PAIRS} days with both values."}
    left, right = zip(*pairs)
    if len(set(left)) == 1 or len(set(right)) == 1:
        return result | {"correlation": None, "reason": "One of the values never changes."}
    r = statistics.correlation(left, right)
    result |= {"correlation": round(r, 2),
               "rank_correlation": round(
                   statistics.correlation(left, right, method="ranked"), 2)}
    # Averaged days overlap, so a range computed from them would look far too certain.
    if not {x, y} & {WEIGHT_AVERAGE, WEIGHT_CHANGE} and abs(r) < 1:
        spread = 1.96 / math.sqrt(len(pairs) - 3)
        result["approximate_95_percent_range"] = [
            round(math.tanh(math.atanh(r) + sign * spread), 2) for sign in (-1, 1)]
    return result
