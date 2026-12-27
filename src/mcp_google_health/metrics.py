"""Reading any metric by day or through the day."""
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from fastmcp.exceptions import ToolError

from .health import day_of, end_of, start_of

MAX_DAYS = 366
MAX_POINTS = 1500
MAX_TIMELINE = timedelta(days=14)  # Google's limit for heart rate, calories and active minutes
INTERVALS = {"minute": 60, "5_minutes": 300, "15_minutes": 900, "hour": 3600}
Interval = Literal[(*INTERVALS, "each_reading")]


def rounded(value, digits=1):
    return None if value is None else round(float(value), digits)


def check_range(start_date, end_date):
    if end_date < start_date:
        raise ToolError("end_date is before start_date.")
    if (end_date - start_date).days >= MAX_DAYS:
        raise ToolError(f"Request at most {MAX_DAYS} days at a time.")


def seconds(duration):
    return float(duration.rstrip("s"))


def minutes(duration):
    return None if duration is None else round(seconds(duration) / 60, 1)


def number(field, scale=1.0, digits=1):
    """Return a function that reads one number and converts its unit."""
    def shape(value):
        found = value.get(field)
        return None if found is None else rounded(float(found) * scale, digits)
    return shape


def whole(field):
    def shape(value):
        return None if value.get(field) is None else round(float(value[field]))
    return shape


def group(**shapes):
    """Return a function that reads several values into one object."""
    return lambda value: {name: shape(value) for name, shape in shapes.items()}


def spread(field, digits=1):
    return group(average=number(field + "Avg", 1, digits), min=number(field + "Min", 1, digits),
                 max=number(field + "Max", 1, digits))


def by_name(items, name, shape):
    """Return a function that turns a list such as heart rate zones into {name: value}."""
    return lambda value: {item[name].lower(): shape(item)
                          for item in value.get(items, []) if item.get(name)}


def _sleep_breathing(value):
    stats = {"all_sleep": "fullSleepStats", "light": "lightSleepStats",
             "deep": "deepSleepStats", "rem": "remSleepStats"}
    return {name: rounded(value.get(field, {}).get("breathsPerMinute"))
            for name, field in stats.items()}


def _skin_temperature(value):
    return [{"location": sensor.get("metadata", {}).get("measurementLocation"),
             "sensor": sensor.get("metadata", {}).get("sensorType"),
             "celsius": rounded(sensor.get("temperatureCelsius"), 2)}
            for sensor in value.get("sensorData", [])]


@dataclass(frozen=True)
class Metric:
    """Where Google keeps a metric, and how to read each form it comes in.

    `total` reads a sum or average over a period. `daily` names a type Google
    calculates once a day. `reading` reads one raw record.
    """
    data_type: str | None = None
    total: Callable | None = None
    daily: tuple[str, Callable] | None = None
    reading: Callable | None = None
    record: Literal["interval", "sample"] = "interval"
    max_days: int = 90
    merged: bool = True
    beta: bool = False


METRICS = {
    "steps": Metric("steps", whole("countSum")),
    "distance_km": Metric("distance", number("millimetersSum", 1e-6, 2)),
    "floors": Metric("floors", whole("countSum")),
    "altitude_gain_m": Metric("altitude", number("gainMillimetersSum", 1e-3)),
    "active_calories": Metric("active-energy-burned", whole("kcalSum")),
    "total_calories_burned": Metric("total-calories", whole("kcalSum"), max_days=14),
    "active_minutes": Metric("active-minutes", by_name(
        "activeMinutesRollupByActivityLevel", "activityLevel", whole("activeMinutesSum")),
        max_days=14),
    "active_zone_minutes": Metric("active-zone-minutes", group(
        fat_burn=whole("sumInFatBurnHeartZone"), cardio=whole("sumInCardioHeartZone"),
        peak=whole("sumInPeakHeartZone"))),
    "activity_level": Metric("activity-level", reading=lambda v: v.get("activityLevelType")),
    "sedentary_minutes": Metric("sedentary-period", lambda v: minutes(v.get("durationSum"))),
    "heart_rate": Metric("heart-rate", spread("beatsPerMinute", 0), record="sample",
                         reading=whole("beatsPerMinute"), max_days=14),
    "heart_rate_zone_minutes": Metric("time-in-heart-rate-zone", by_name(
        "timeInHeartRateZones", "heartRateZone", lambda v: minutes(v.get("duration")))),
    "heart_rate_zone_calories": Metric("calories-in-heart-rate-zone", by_name(
        "caloriesInHeartRateZones", "heartRateZone", whole("kcal")), max_days=14),
    "heart_rate_zone_limits": Metric(daily=("daily-heart-rate-zones", by_name(
        "heartRateZones", "heartRateZoneType",
        group(min_bpm=whole("minBeatsPerMinute"), max_bpm=whole("maxBeatsPerMinute"))))),
    "resting_heart_rate": Metric(daily=("daily-resting-heart-rate", whole("beatsPerMinute"))),
    "heart_rate_variability_ms": Metric(
        "heart-rate-variability", record="sample",
        daily=("daily-heart-rate-variability", group(
            average=number("averageHeartRateVariabilityMilliseconds"),
            deep_sleep_rmssd=number("deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds"))),
        reading=group(rmssd=number("rootMeanSquareOfSuccessiveDifferencesMilliseconds"),
                      sdnn=number("standardDeviationMilliseconds"))),
    "oxygen_saturation_pct": Metric(
        "oxygen-saturation", record="sample", reading=number("percentage"),
        daily=("daily-oxygen-saturation", group(
            average=number("averagePercentage"), lower=number("lowerBoundPercentage"),
            upper=number("upperBoundPercentage")))),
    "breaths_per_minute": Metric(
        "respiratory-rate-sleep-summary", record="sample", reading=_sleep_breathing,
        daily=("daily-respiratory-rate", number("breathsPerMinute"))),
    "sleep_temperature_c": Metric(daily=("daily-sleep-temperature-derivations", group(
        night=number("nightlyTemperatureCelsius", 1, 2),
        baseline=number("baselineTemperatureCelsius", 1, 2)))),
    "skin_temperature": Metric("skin-temperature-sensors", record="sample",
                               reading=_skin_temperature, merged=False, beta=True),
    "core_temperature_c": Metric("core-body-temperature", spread("temperatureCelsius", 2),
                                 record="sample", reading=number("temperatureCelsius", 1, 2)),
    "blood_glucose_mg_dl": Metric(
        "blood-glucose", number("bloodGlucoseMilligramsPerDeciliterAvg"), record="sample",
        reading=number("bloodGlucoseMilligramsPerDeciliter")),
    "vo2_max": Metric(
        "vo2-max", record="sample", reading=number("vo2Max"),
        daily=("daily-vo2-max", group(
            vo2_max=number("vo2Max"), fitness_level=lambda v: v.get("cardioFitnessLevel"),
            estimated=lambda v: v.get("estimated")))),
    "run_vo2_max": Metric("run-vo2-max", spread("rate"), record="sample",
                          reading=number("runVo2Max")),
    "swim_strokes": Metric("swim-lengths-data", whole("strokeCountSum"), reading=group(
        stroke=lambda v: v.get("swimStrokeType"), strokes=whole("strokeCount"))),
    "speed_kmh": Metric("speed", number("millimetersPerSecondAvg", 0.0036), record="sample",
                        reading=number("millimetersPerSecond", 0.0036), beta=True),
    "step_cadence": Metric("step-cadence", number("stepsPerMinuteAvg"), record="sample",
                           reading=whole("stepsPerMinute"), beta=True),
    "stride_length_cm": Metric("stride-length", number("millimetersAvg", 0.1), record="sample",
                               reading=number("millimeters", 0.1), beta=True),
    "vertical_oscillation_mm": Metric(
        "running-vertical-oscillation", number("millimetersAvg"), record="sample",
        reading=number("millimeters"), beta=True),
    "mindfulness_sessions": Metric("mindfulness-session", whole("sessionCount"), beta=True),
}
DailyMetric = Literal[tuple(name for name, m in METRICS.items() if m.daily or m.total)]
TimedMetric = Literal[tuple(name for name, m in METRICS.items() if m.total or m.reading)]


async def totals(client, data_type, start_date, end_date, max_days=90, beta=False):
    """Return {date: value}, split into requests no longer than Google allows."""
    starts = range(0, (end_date - start_date).days + 1, max_days)
    chunks = await asyncio.gather(*(client.daily_rollup(
        data_type, start_date + timedelta(days=n),
        min(start_date + timedelta(days=n + max_days - 1), end_date), beta) for n in starts))
    return {day: value for chunk in chunks for day, value in chunk.items()}


async def _by_day(client, metric, start_date, end_date):
    if metric.daily:
        data_type, shape = metric.daily
        found = await client.points(data_type, "date", start_date, end_date + timedelta(days=1))
        return {day_of(value): shape(value) for _, value in found}
    found = await totals(
        client, metric.data_type, start_date, end_date, metric.max_days, metric.beta)
    return {day: metric.total(value) for day, value in found.items()}


async def read_days(client, names, start_date: date, end_date: date):
    check_range(start_date, end_date)
    names = list(dict.fromkeys(names))
    columns = dict(zip(names, await asyncio.gather(*(
        _by_day(client, METRICS[name], start_date, end_date) for name in names))))
    days = [start_date + timedelta(days=n) for n in range((end_date - start_date).days + 1)]
    return {
        "days": [{"date": day.isoformat(), **{n: columns[n].get(day) for n in names}}
                 for day in days],
        "days_with_data": {n: sum(columns[n].get(day) is not None for day in days)
                           for n in names}}


async def read_timeline(client, name, start, end, interval):
    metric = METRICS[name]
    start, end = start.replace(microsecond=0), end.replace(microsecond=0)
    if end <= start:
        raise ToolError("end must be after start.")
    if end - start > MAX_TIMELINE:
        raise ToolError(f"Request at most {MAX_TIMELINE.days} days at a time.")

    if interval == "each_reading":
        if not metric.reading:
            raise ToolError(f"{name} has no single readings. Choose a longer interval.")
        return {"metric": name, "readings": await _readings(client, metric, start, end)}
    if not metric.total:
        raise ToolError(f"Google keeps {name} only as single readings. Use each_reading.")
    window = INTERVALS[interval]
    if (end - start).total_seconds() / window > MAX_POINTS:
        raise ToolError("That is too many points. Use a longer interval or a shorter period.")
    found = await client.rollup(metric.data_type, start, end, window, metric.beta)
    return {"metric": name, "interval": interval, "periods": [
        {"start": moment.astimezone(start.tzinfo).isoformat(), "value": metric.total(value)}
        for moment, value in sorted(found, key=lambda item: item[0])]}


async def _readings(client, metric, start, end):
    field = "sample_time.civil_time" if metric.record == "sample" else "interval.civil_start_time"
    # Google filters these by the local clock where each reading was taken.
    found = await client.points(
        metric.data_type, field, start.replace(tzinfo=None), end.replace(tzinfo=None),
        merged=metric.merged, beta=metric.beta, limit=MAX_POINTS)
    if len(found) > MAX_POINTS:
        raise ToolError(f"That period has more than {MAX_POINTS} readings. Ask for a shorter "
                        "period, or a longer interval if this metric has one.")
    readings = []
    for _, value in sorted(found, key=lambda item: start_of(item[1])):
        reading = {"time": start_of(value).isoformat(), "value": metric.reading(value)}
        if metric.record == "interval":
            reading["end"] = end_of(value).isoformat()
        readings.append(reading)
    return readings
