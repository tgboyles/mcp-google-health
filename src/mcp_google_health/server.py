"""The MCP server and its tools."""
import asyncio
import logging
import re
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal

import httpx
import uvicorn
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, Field

from . import account, foods as food_list
from .account import (
    DistanceUnit, GlucoseUnit, HeightUnit, SwimUnit, TemperatureUnit, WaterUnit, WeightUnit)
from .analysis import LEAD_DAYS, WEIGHT_AVERAGE, WEIGHT_CHANGE, correlate
from .auth import build_auth
from .config import Config, ConfigError
from .feelings import Mood, Symptom, Valence
from .health import (
    KINDS, WRITE_ONLY, HealthClient, HealthError, UncertainWrite, day_of, end_of, interval,
    sample, start_of)
from .metrics import (
    DailyMetric, Interval, TimedMetric, check_range, minutes as as_minutes, read_days,
    read_timeline, rounded, totals)

CLOCK_SKEW = timedelta(minutes=5)
WRITABLE = {kind.data_type: name for name, kind in (KINDS | WRITE_ONLY).items() if kind.writable}
ENTRY_ID = re.compile(rf"users/[^/\s]+/dataTypes/({'|'.join(WRITABLE)})/dataPoints/[^/\s]+")
FOOD_ID = r"^users/[^/\s]+/dataTypes/food/dataPoints/[^/\s]+$"
UNIT_ID = r"^users/[^/\s]+/dataTypes/food-measurement-unit/dataPoints/[^/\s]+$"
EntryKind = Literal[tuple(KINDS)]
METRICS = ("calories", "protein_g", "carbs_g", "fat_g", "water_ml", "steps", "exercise_minutes",
           "sleep_hours", "resting_heart_rate", "weight_kg", "body_fat_pct")
Metric = Literal[(*METRICS, WEIGHT_AVERAGE, WEIGHT_CHANGE)]

INSTRUCTIONS = """\
Reads and writes the signed-in user's Google Health data.

A null value means nothing was recorded. It never means zero. Leave those days out of
averages and comparisons, and say how many days had data. Days with food logged may still
be incomplete, and today is always partial.
"""

Grams = Annotated[float, Field(ge=0, le=2000)]


class Food(BaseModel):
    name: Annotated[str, Field(
        min_length=1, max_length=200,
        description="Food and portion, such as 'Scrambled eggs (2 large)'")]
    calories: Annotated[float, Field(ge=0, le=10000, description="Total kcal for the portion")]
    protein_g: Grams
    carbs_g: Grams
    fat_g: Grams
    fiber_g: Grams | None = None
    sugar_g: Grams | None = None
    saturated_fat_g: Grams | None = None
    sodium_mg: Annotated[float, Field(ge=0, le=100000)] | None = None

    def to_api(self):
        nutrients = {
            "PROTEIN": self.protein_g,
            "DIETARY_FIBER": self.fiber_g,
            "SUGAR": self.sugar_g,
            "SATURATED_FAT": self.saturated_fat_g,
            "SODIUM": None if self.sodium_mg is None else self.sodium_mg / 1000,
        }
        return {
            "energy": {"kcal": self.calories},
            "totalCarbohydrate": {"grams": self.carbs_g},
            "totalFat": {"grams": self.fat_g},
            "nutrients": [{"nutrient": key, "quantity": {"grams": grams}}
                          for key, grams in nutrients.items() if grams is not None],
        }


def _past(name, moment):
    now = datetime.now(timezone.utc)
    if moment > now + CLOCK_SKEW:
        raise ToolError(f"{name} is in the future. The current time is {now:%Y-%m-%dT%H:%MZ}.")
    return moment.replace(microsecond=0)


async def save_meal(client, foods, meal_type, eaten_at):
    eaten_at = _past("eaten_at", eaten_at)
    names = [food.name for food in foods]
    if len(set(names)) != len(names):
        raise ToolError("Two foods have the same name. Combine them into one entry.")

    # Claude may repeat a call that timed out, so skip anything already saved.
    existing = await client.own_meal_names(eaten_at)
    results = []
    for food in foods:
        result = {"name": food.name, "status": "logged"}
        if food.name in existing:
            result["status"] = "already_logged"
        else:
            try:
                await client.create_meal(food.name, meal_type, eaten_at, food.to_api())
            except UncertainWrite as error:
                result.update(status="unconfirmed", detail=str(error))
                try:
                    if food.name in await client.own_meal_names(eaten_at):
                        result = {"name": food.name, "status": "logged"}
                except HealthError:
                    pass
            except HealthError as error:
                result.update(status="failed", detail=str(error))
        results.append(result)
    return {"eaten_at": eaten_at.isoformat(), "meal_type": meal_type, "foods": results}


async def save_entry(client, kind, start, values, same, end=None):
    """Save one entry unless this app already logged the same one. Return its status."""
    async def saved():
        return any(same(log) for log in await client.own_logs_at(kind, start))

    if await saved():
        return {"status": "already_logged"}
    try:
        name = await client.create(kind, start, values, end)
    except UncertainWrite as error:
        try:
            if await saved():
                return {"status": "logged"}
        except HealthError:
            pass
        return {"status": "unconfirmed", "detail": str(error)}
    return {"status": "logged"} | ({"id": name} if name else {})


def _matches(value, *path):
    """Return a test for whether an entry holds this number, allowing for rounding."""
    def same(log):
        for key in path:
            log = log.get(key, {})
        return isinstance(log, (int, float)) and abs(log - value) < 0.5
    return same


async def save_water(client, amount_ml, drunk_at):
    drunk_at = _past("drunk_at", drunk_at)
    return {"drunk_at": drunk_at.isoformat(), "amount_ml": amount_ml} | await save_entry(
        client, "water", drunk_at, {"amountConsumed": {"milliliters": amount_ml}},
        _matches(amount_ml, "amountConsumed", "milliliters"))


async def save_measurement(client, measured_at, weight_kg, body_fat_pct, height_cm=None):
    measured_at = _past("measured_at", measured_at)
    if weight_kg is None and body_fat_pct is None and height_cm is None:
        raise ToolError("Give a weight, a body fat percentage, or a height.")
    result = {"measured_at": measured_at.isoformat()}
    if weight_kg is not None:
        grams = round(weight_kg * 1000)
        result["weight"] = {"weight_kg": weight_kg} | await _save_or_explain(
            client, "weight", measured_at, {"weightGrams": grams}, _matches(grams, "weightGrams"))
    if body_fat_pct is not None:
        result["body_fat"] = {"body_fat_pct": body_fat_pct} | await _save_or_explain(
            client, "body_fat", measured_at, {"percentage": body_fat_pct},
            lambda log: abs(log.get("percentage", -1) - body_fat_pct) < 0.05)
    if height_cm is not None:
        millimeters = round(height_cm * 10)
        result["height"] = {"height_cm": height_cm} | await _save_or_explain(
            client, "height", measured_at, {"heightMillimeters": str(millimeters)},
            lambda log: int(log.get("heightMillimeters", -1)) == millimeters)
    return result


async def _save_or_explain(client, *args):
    # One rejected measurement must not hide that the other was saved.
    try:
        return await save_entry(client, *args)
    except HealthError as error:
        return {"status": "failed", "detail": str(error)}


def _exercise_name(exercise_type):
    return exercise_type.replace("_", " ").capitalize()


async def save_exercise(client, exercise_type, started_at, minutes, calories, distance_km,
                        name, notes):
    started_at = started_at.replace(microsecond=0)
    ended_at = started_at + timedelta(seconds=round(minutes * 60))
    _past("The end of the exercise", ended_at)
    summary = {}
    if calories is not None:
        summary["caloriesKcal"] = calories
    if distance_km is not None:
        summary["distanceMillimeters"] = round(distance_km * 1_000_000)
    values = {"exerciseType": exercise_type, "metricsSummary": summary,
              "displayName": name or _exercise_name(exercise_type),
              "activeDuration": f"{round(minutes * 60)}s"}
    if notes:
        values["notes"] = notes
    return {"exercise_type": exercise_type, "started_at": started_at.isoformat(),
            "minutes": minutes} | await save_entry(
        client, "exercise", started_at, values,
        lambda log: log.get("exerciseType") == exercise_type, ended_at)


def _asleep(fell_asleep_at, woke_at):
    if not timedelta(minutes=1) <= woke_at - fell_asleep_at <= timedelta(hours=24):
        raise ToolError("woke_at must be 1 minute to 24 hours after fell_asleep_at.")
    # Google totals sleep from its stages, so record the whole period as asleep.
    stage = interval(fell_asleep_at, woke_at)["interval"] | {"type": "ASLEEP"}
    return {"type": "CLASSIC", "stages": [stage]}


async def save_sleep(client, fell_asleep_at, woke_at):
    fell_asleep_at = fell_asleep_at.replace(microsecond=0)
    woke_at = _past("woke_at", woke_at)
    values = _asleep(fell_asleep_at, woke_at)
    return {"fell_asleep_at": fell_asleep_at.isoformat(), "woke_at": woke_at.isoformat(),
            "hours": _hours(woke_at - fell_asleep_at)} | await save_entry(
        client, "sleep", fell_asleep_at, values,
        lambda log: end_of(log) == woke_at, woke_at)


async def save_found_food(client, food_id, unit_id, amount, meal_type, eaten_at):
    eaten_at = _past("eaten_at", eaten_at)

    def same(log):
        # Google may return the user's number in place of "me".
        return log.get("food", "").rsplit("/", 1)[-1] == food_id.rsplit("/", 1)[-1]

    return {"eaten_at": eaten_at.isoformat(), "meal_type": meal_type} | await save_entry(
        client, "meal", eaten_at, {
            "food": food_id, "mealType": meal_type,
            "serving": {"amount": amount, "foodMeasurementUnit": unit_id}}, same)


async def save_feeling(client, kind, felt_at, values):
    """Save moods or symptoms, which cannot be read back to check for repeats."""
    felt_at = _past("felt_at", felt_at)
    result = {"felt_at": felt_at.isoformat()}
    try:
        return result | {"status": "logged", "id": await client.create(kind, felt_at, values)}
    except UncertainWrite as error:
        return result | {"status": "unconfirmed", "detail": str(error)}


FIELDS = {
    "meal": {"time", "meal_type", "servings"},
    "water": {"time", "amount_ml"},
    "weight": {"time", "weight_kg"},
    "body_fat": {"time", "body_fat_pct"},
    "height": {"time", "height_cm"},
    "exercise": {"time", "minutes", "exercise_type", "calories", "distance_km", "name", "notes"},
    "sleep": {"time", "woke_at"},
}


async def change_entry(client, name, changes):
    """Change some fields of one entry this app added and keep the rest."""
    match = ENTRY_ID.fullmatch(name)
    kind = WRITABLE.get(match[1]) if match else None
    if kind in WRITE_ONLY:
        raise ToolError("Moods and symptoms cannot be edited here. "
                        "Delete the entry and log it again.")
    if not kind:
        raise ToolError("Not an entry ID from list_entries. Nothing was changed.")
    changes = {field: value for field, value in changes.items() if value is not None}
    if not changes:
        raise ToolError("Give at least one field to change.")
    if wrong := sorted(changes.keys() - FIELDS[kind]):
        raise ToolError(f"A {kind} entry has no {', '.join(wrong)}. It can change "
                        f"{', '.join(sorted(FIELDS[kind]))}.")

    log = await client.entry(kind, name)
    if kind == "meal" and "food" not in log:
        raise ToolError("Google does not allow edits to foods logged by name. "
                        "Delete the entry and log it again.")
    _apply(kind, log, changes)
    try:
        await client.replace(kind, name, log)
    except UncertainWrite as error:
        return {"id": name, "status": "unconfirmed", "detail": str(error)}
    return {"id": name, "status": "updated"}


def _apply(kind, log, changes):
    start = changes.get("time", start_of(log)).replace(microsecond=0)
    if "interval" in log:
        end = start + (end_of(log) - start_of(log))
        if "minutes" in changes:
            length = timedelta(seconds=round(changes["minutes"] * 60))
            end = start + length
            log["activeDuration"] = f"{int(length.total_seconds())}s"
        if kind == "sleep":
            # Moving one end of the night leaves the other where it was.
            end = changes.get("woke_at", end_of(log)).replace(microsecond=0)
            log.update(_asleep(start, end))
        _past("The end of the entry", end)
        log.update(interval(start, end))
    else:
        log.update(sample(_past("time", start)))

    if "amount_ml" in changes:
        log["amountConsumed"] = {"milliliters": changes["amount_ml"]}
    if "weight_kg" in changes:
        log["weightGrams"] = round(changes["weight_kg"] * 1000)
    if "body_fat_pct" in changes:
        log["percentage"] = changes["body_fat_pct"]
    if "height_cm" in changes:
        log["heightMillimeters"] = str(round(changes["height_cm"] * 10))
    if "meal_type" in changes:
        log["mealType"] = changes["meal_type"]
    if "servings" in changes:
        log["serving"] = log.get("serving", {}) | {"amount": changes["servings"]}
        # Google works these out again from the food and the new amount.
        for field in ("energy", "energyFromFat", "totalCarbohydrate", "totalFat", "nutrients",
                      "foodDisplayName"):
            log.pop(field, None)
    if kind == "exercise":
        _apply_exercise(log, changes)


def _apply_exercise(log, changes):
    if "exercise_type" in changes:
        if log.get("displayName") == _exercise_name(log.get("exerciseType", "")):
            log["displayName"] = _exercise_name(changes["exercise_type"])
        log["exerciseType"] = changes["exercise_type"]
    if "name" in changes:
        log["displayName"] = changes["name"]
    if "notes" in changes:
        log["notes"] = changes["notes"]
    summary = log.setdefault("metricsSummary", {})
    if "calories" in changes:
        summary["caloriesKcal"] = changes["calories"]
    if "distance_km" in changes:
        summary["distanceMillimeters"] = round(changes["distance_km"] * 1_000_000)
    if changes.keys() & {"minutes", "distance_km"}:
        # Out of date once the length or distance changes.
        summary.pop("averageSpeedMillimetersPerSecond", None)
        summary.pop("averagePaceSecondsPerMeter", None)


def _hours(length):
    return round(length.total_seconds() / 3600, 2)


def _time_asleep(log):
    minutes = int(log.get("summary", {}).get("minutesAsleep") or 0)
    return timedelta(minutes=minutes) if minutes else end_of(log) - start_of(log)


def _time_active(log):
    if log.get("activeDuration"):
        return timedelta(seconds=float(log["activeDuration"].rstrip("s")))
    return end_of(log) - start_of(log)


def _describe(kind, log, details=False):
    if kind == "resting_heart_rate":
        return {"date": day_of(log).isoformat(), "bpm": int(log["beatsPerMinute"])}
    entry = {"time": start_of(log).isoformat()}
    if kind == "meal":
        return entry | {
            "name": log.get("foodDisplayName"), "meal_type": log.get("mealType"),
            "calories": rounded(log.get("energy", {}).get("kcal"), 0),
            **food_list.nutrition(log)}
    if kind == "water":
        return entry | {
            "amount_ml": rounded(log.get("amountConsumed", {}).get("milliliters"), 0)}
    if kind == "weight":
        return entry | {"weight_kg": rounded(log["weightGrams"] / 1000, 2)}
    if kind == "body_fat":
        return entry | {"body_fat_pct": rounded(log["percentage"])}
    if kind == "height":
        return entry | {"height_cm": rounded(int(log["heightMillimeters"]) / 10)}
    if kind == "blood_glucose":
        return entry | {
            "mg_dl": rounded(log.get("bloodGlucoseMilligramsPerDeciliter")),
            "timing": log.get("measurementTiming"), "meal_type": log.get("mealType"),
            "source": log.get("measurementSource"), "notes": log.get("notes")}
    if kind == "core_temperature":
        return entry | {"celsius": rounded(log.get("temperatureCelsius"), 2),
                        "location": log.get("measurementLocation")}
    if kind == "mindfulness":
        heart = log.get("heartRateSummary", {})
        paused = sum((datetime.fromisoformat(p["endTime"]) - datetime.fromisoformat(p["startTime"])
                      for p in log.get("pauseIntervals", [])), timedelta())
        length = end_of(log) - start_of(log) - paused
        return entry | {"minutes": round(length.total_seconds() / 60, 1), "heart_rate": {
            part: _whole(heart.get(f"{part}BeatsPerMinute"))
            for part in ("start", "average", "end")}}
    if kind == "heart_rate_alert":
        return entry | {
            "ended_at": end_of(log).isoformat(), "type": log.get("notificationType"),
            "limit_bpm": _whole(log.get("thresholdBeatsPerMinute")),
            "bpm": _whole(log.get("triggerValueBeatsPerMinute"))}
    if kind == "irregular_rhythm_alert":
        windows = log.get("alertWindows", [])
        return entry | {"ended_at": end_of(log).isoformat(), "windows_checked": len(windows),
                        "windows_irregular": sum(bool(w.get("positive")) for w in windows)}
    if kind == "ecg":
        return entry | {"result": log.get("resultClassification"),
                        "average_bpm": _whole(log.get("beatsPerMinuteAvg"))}
    if kind == "sleep":
        stages = log.get("summary", {}).get("stagesSummary", [])
        return entry | {
            "woke_at": end_of(log).isoformat(), "hours_asleep": _hours(_time_asleep(log)),
            "main_sleep": log.get("metadata", {}).get("mainSleep"),
            "stage_minutes": {s["type"]: int(s.get("minutes", 0)) for s in stages}}
    summary = log.get("metricsSummary", {})
    entry |= {
        "exercise_type": log.get("exerciseType"), "name": log.get("displayName"),
        "minutes": round(_time_active(log).total_seconds() / 60, 1), **_workout(summary)}
    return entry | _workout_details(log) if details else entry


def _whole(value):
    return None if value is None else round(float(value))


def _workout(summary):
    distance = summary.get("distanceMillimeters")
    return {"calories": rounded(summary.get("caloriesKcal"), 0),
            "distance_km": None if distance is None else rounded(distance / 1_000_000, 2),
            "average_heart_rate": _whole(summary.get("averageHeartRateBeatsPerMinute"))}


def _workout_details(log):
    summary = log.get("metricsSummary", {})
    form = summary.get("mobilityMetrics", {})
    elevation = summary.get("elevationGainMillimeters")
    details = {
        "steps": _whole(summary.get("steps")),
        "pace_seconds_per_km": _pace(summary),
        "elevation_gain_m": None if elevation is None else rounded(elevation / 1000),
        "active_zone_minutes": _whole(summary.get("activeZoneMinutes")),
        "heart_rate_zone_minutes": {
            zone.removesuffix("Time"): as_minutes(length)
            for zone, length in summary.get("heartRateZoneDurations", {}).items()},
        "run_vo2_max": rounded(summary.get("runVo2Max")),
        "swim_lengths": summary.get("totalSwimLengths"),
        "running_form": {
            "cadence_steps_per_minute": rounded(form.get("avgCadenceStepsPerMinute")),
            "stride_length_mm": _whole(form.get("avgStrideLengthMillimeters")),
            "vertical_oscillation_mm": _whole(form.get("avgVerticalOscillationMillimeters")),
            "vertical_ratio": rounded(form.get("avgVerticalRatio"), 2),
            "ground_contact": form.get("avgGroundContactTimeDuration")} if form else None,
        "notes": log.get("notes")}
    splits = log.get("splitSummaries") or log.get("splits") or []
    return details | {"splits": [{
        "time": datetime.fromisoformat(split["startTime"]).astimezone(
            start_of(log).tzinfo).isoformat(),
        "type": split.get("splitType"), "minutes": as_minutes(split.get("activeDuration")),
        "pace_seconds_per_km": _pace(split.get("metricsSummary", {})),
        **_workout(split.get("metricsSummary", {}))} for split in splits]}


def _pace(summary):
    pace = summary.get("averagePaceSecondsPerMeter")
    return None if pace is None else round(pace * 1000)


async def find_entries(client, kind, start_date, end_date, own=False, details=False):
    check_range(start_date, end_date)
    if own and not KINDS[kind].writable:
        raise ToolError(f"This connector cannot add {kind} entries.")
    entries = []
    for name, log in await client.entries(kind, start_date, end_date, own):
        entries.append(({"id": name} if own else {}) | _describe(kind, log, details))
    return {"entries": entries}


async def remove_entries(client, ids):
    groups = {}
    for name in dict.fromkeys(ids):
        match = ENTRY_ID.fullmatch(name)
        if not match:
            raise ToolError(f"Not an entry ID from list_entries: {name}. Nothing was deleted.")
        groups.setdefault(match[1], []).append(name)
    results = []
    for data_type, names in groups.items():
        outcome = {"status": "deleted"}
        try:
            await client.delete(data_type, names)
        except UncertainWrite as error:
            outcome = {"status": "unconfirmed", "detail": str(error)}
        except HealthError as error:
            outcome = {"status": "failed", "detail": str(error)}
        results += [{"id": name, **outcome} for name in names]
    return {"entries": results}


async def daily_rows(client, start_date, end_date):
    def total(data_type):
        return totals(client, data_type, start_date, end_date)

    async def added_up(kind, moment_of, length_of):
        days = {}
        for _, log in await client.entries(kind, start_date, end_date):
            day = moment_of(log).date()
            days[day] = days.get(day, timedelta()) + length_of(log)
        return days

    async def heart_rates():
        found = await client.entries("resting_heart_rate", start_date, end_date)
        return {day_of(log): int(log["beatsPerMinute"]) for _, log in found}

    steps, food, water, weight, fat, exercise, sleep, resting = await asyncio.gather(
        total("steps"), total("nutrition-log"), total("hydration-log"), total("weight"),
        total("body-fat"), added_up("exercise", start_of, _time_active),
        added_up("sleep", end_of, _time_asleep), heart_rates())

    rows = []
    for index in range((end_date - start_date).days + 1):
        day = start_date + timedelta(days=index)
        eaten = food.get(day, {})
        protein = next((n.get("quantity", {}).get("gramsSum") for n in eaten.get("nutrients", [])
                        if n.get("nutrient") == "PROTEIN"), None)
        count = steps.get(day, {}).get("countSum")
        grams = weight.get(day, {}).get("weightGramsAvg")
        rows.append({
            "date": day.isoformat(),
            "calories": rounded(eaten.get("energy", {}).get("kcalSum"), 0),
            "protein_g": rounded(protein),
            "carbs_g": rounded(eaten.get("totalCarbohydrate", {}).get("gramsSum")),
            "fat_g": rounded(eaten.get("totalFat", {}).get("gramsSum")),
            "water_ml": rounded(
                water.get(day, {}).get("amountConsumed", {}).get("millilitersSum"), 0),
            "steps": None if count is None else int(count),
            "exercise_minutes": round(exercise[day].total_seconds() / 60) if day in exercise
            else None,
            "sleep_hours": _hours(sleep[day]) if day in sleep else None,
            "resting_heart_rate": resting.get(day),
            "weight_kg": None if grams is None else rounded(grams / 1000, 2),
            "body_fat_pct": rounded(fat.get(day, {}).get("bodyFatPercentageAvg")),
        })
    return rows


async def summarize_days(client, start_date, end_date):
    check_range(start_date, end_date)
    rows = await daily_rows(client, start_date, end_date)
    counted = [m for m in METRICS if m not in ("protein_g", "carbs_g", "fat_g")]
    return {"days": rows, "days_with_data": {
        key: sum(row[key] is not None for row in rows) for key in counted}}


async def relate(client, x, y, start_date, end_date, lag_days):
    check_range(start_date, end_date)
    if x == y:
        raise ToolError("Choose two different metrics.")
    lead = LEAD_DAYS if {x, y} & {WEIGHT_AVERAGE, WEIGHT_CHANGE} else 0
    rows = await daily_rows(client, start_date - timedelta(days=lead), end_date)
    return correlate(rows, x, y, start_date, end_date, lag_days)


def build_server(auth, transport=None):
    http = None

    @asynccontextmanager
    async def lifespan(_):
        nonlocal http
        async with httpx.AsyncClient(timeout=30, transport=transport) as http:
            yield

    mcp = FastMCP("Google Health", instructions=INSTRUCTIONS, auth=auth,
                  lifespan=lifespan, mask_error_details=True)

    def client():
        access = get_access_token()
        if access is None:
            raise ToolError("Not signed in.")
        return HealthClient(access.token, http)

    @mcp.tool(annotations=ToolAnnotations(
        title="Log a meal", readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False))
    async def log_meal(
        foods: Annotated[list[Food], Field(min_length=1, max_length=30)],
        meal_type: Literal["BREAKFAST", "LUNCH", "DINNER", "SNACK"],
        eaten_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
    ) -> dict:
        """Add a meal the user ate to Google Health, one entry per food.

        Estimate nutrition from the user's description and tell them it is an estimate.
        Foods logged this way cannot be edited, only deleted, so ask first if a portion is
        unclear enough to change the result much. To retry, repeat the same names and eaten_at
        so nothing is logged twice.
        Report any food whose status is failed or unconfirmed.
        """
        try:
            return await save_meal(client(), foods, meal_type, eaten_at)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Log water", readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False))
    async def log_water(
        amount_ml: Annotated[float, Field(gt=0, le=5000, description="Convert to mL first")],
        drunk_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
    ) -> dict:
        """Add water the user drank to Google Health.

        To retry, repeat the same amount and drunk_at so nothing is logged twice.
        Report a status of unconfirmed. Log drinks with calories using log_meal.
        """
        try:
            return await save_water(client(), amount_ml, drunk_at)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Log weight, body fat or height", readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False))
    async def log_measurement(
        measured_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
        weight_kg: Annotated[float, Field(
            ge=2, le=500, description="Convert to kg first")] | None = None,
        body_fat_pct: Annotated[float, Field(ge=1, le=80)] | None = None,
        height_cm: Annotated[float, Field(
            ge=30, le=280, description="Convert to cm first")] | None = None,
    ) -> dict:
        """Add a weight, body fat percentage or height to Google Health, or several at once.

        To retry, repeat the same values and measured_at so nothing is logged twice.
        Report any status of failed or unconfirmed.
        """
        try:
            return await save_measurement(
                client(), measured_at, weight_kg, body_fat_pct, height_cm)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Log exercise", readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False))
    async def log_exercise(
        exercise_type: Annotated[str, Field(
            pattern=r"^[A-Z][A-Z0-9_]*$", max_length=60,
            description="Google Health type, such as WALKING, RUNNING, HIKING, BIKING, "
                        "SWIMMING, YOGA, PILATES, STRENGTH_TRAINING, HIIT, ELLIPTICAL, ROWING, "
                        "TENNIS or DANCING. Use OTHER with a name if none fits.")],
        started_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
        minutes: Annotated[float, Field(ge=1, le=1440)],
        calories: Annotated[float, Field(ge=0, le=20000)] | None = None,
        distance_km: Annotated[float, Field(ge=0, le=1000)] | None = None,
        name: Annotated[str, Field(
            max_length=100, description="Only used with OTHER")] | None = None,
        notes: Annotated[str, Field(max_length=500)] | None = None,
    ) -> dict:
        """Add a workout the user did to Google Health.

        Trackers record many workouts on their own, so check list_entries first and do not add
        one that is already there. Give calories or distance only if the user did. To retry,
        repeat the same type and started_at. Report a status of unconfirmed.
        """
        try:
            return await save_exercise(client(), exercise_type, started_at, minutes, calories,
                                       distance_km, name, notes)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Log sleep", readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False))
    async def log_sleep(
        fell_asleep_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-30T23:00:00-05:00")],
        woke_at: Annotated[AwareDatetime, Field(description="Same format")],
    ) -> dict:
        """Add a night of sleep or a nap to Google Health, counted as asleep throughout.

        Trackers record sleep on their own, so check list_entries first and do not add sleep
        that is already there. To retry, repeat the same times. Report a status of unconfirmed.
        """
        try:
            return await save_sleep(client(), fell_asleep_at, woke_at)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Search foods", readOnlyHint=True, openWorldHint=False))
    async def search_foods(
        query: Annotated[str, Field(
            min_length=2, max_length=100, pattern=r"\S",
            description="Words in the name or brand, such as 'greek yogurt'")],
    ) -> dict:
        """Find foods in Google's food list, with nutrition for one serving.

        Every word must match, so use few words. If searched_whole_list is false, a missing food
        may still exist. Log a result with log_found_food. If nothing fits, use log_meal.
        """
        try:
            return await food_list.search(client(), query)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Log a food from search", readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False))
    async def log_found_food(
        food_id: Annotated[str, Field(pattern=FOOD_ID, description="From search_foods")],
        unit_id: Annotated[str, Field(
            pattern=UNIT_ID, description="A unit_id listed for that food")],
        amount: Annotated[float, Field(gt=0, le=10000, description="How many of that unit")],
        meal_type: Literal["BREAKFAST", "LUNCH", "DINNER", "SNACK"],
        eaten_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
    ) -> dict:
        """Add a food from search_foods to Google Health. Google fills in the nutrition.

        To retry, repeat the same food and eaten_at so nothing is logged twice. A second
        helping at the same time counts as a repeat, so give the total amount.
        """
        try:
            return await save_found_food(client(), food_id, unit_id, amount, meal_type, eaten_at)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Log mood", readOnlyHint=False, destructiveHint=False,
        idempotentHint=False, openWorldHint=False))
    async def log_mood(
        moods: Annotated[list[Mood], Field(min_length=1, max_length=10)],
        felt_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
        valence: Annotated[Valence, Field(
            description="How it felt overall. Give it only if the user made it clear.")]
        | None = None,
    ) -> dict:
        """Add how the user felt to Google Health.

        Google does not let apps read moods back, so keep the ID in case the user wants to
        delete it. A repeated call logs the mood twice. If the status is unconfirmed, ask the
        user to look in the Google Health app before trying again.
        """
        try:
            return await save_feeling(client(), "mood", felt_at, {
                "moods": moods, **({"valences": [valence]} if valence else {})})
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Log symptoms", readOnlyHint=False, destructiveHint=False,
        idempotentHint=False, openWorldHint=False))
    async def log_symptoms(
        symptoms: Annotated[list[Symptom], Field(min_length=1, max_length=20)],
        felt_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
    ) -> dict:
        """Add symptoms the user had to Google Health.

        Google does not let apps read symptoms back, so keep the ID in case the user wants to
        delete it. A repeated call logs them twice. If the status is unconfirmed, ask the user
        to look in the Google Health app before trying again.
        """
        try:
            return await save_feeling(client(), "symptoms", felt_at, {"symptoms": symptoms})
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="List entries", readOnlyHint=True, openWorldHint=False))
    async def list_entries(
        kind: EntryKind,
        start_date: Annotated[date, Field(description="First day, in the user's local time")],
        end_date: Annotated[date, Field(description="Last day, included")],
        added_by: Annotated[Literal["anyone", "this_connector"], Field(
            description="Use this_connector to get the IDs update_entry and delete_entries "
                        "need")] = "anyone",
        details: Annotated[bool, Field(
            description="For exercise, add splits, pace, elevation, heart rate zones, running "
                        "form and notes")] = False,
    ) -> dict:
        """List individual entries, such as each meal, workout, night of sleep, weigh-in or alert.

        By default this covers every source, including trackers and the Google Health app.
        Only entries this connector added can be edited or deleted, and only those have IDs.
        Sleep is listed on the day the user woke up. Use get_daily_summary or get_daily_metrics
        for daily totals. Report ECG results and alerts as Google gives them and do not diagnose.
        No irregular rhythm alerts may mean the checks are off, which get_profile shows.
        """
        try:
            return await find_entries(
                client(), kind, start_date, end_date, added_by == "this_connector", details)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Compare two metrics", readOnlyHint=True, openWorldHint=False))
    async def analyze_relationship(
        x: Annotated[Metric, Field(description="The possible cause, such as steps")],
        y: Annotated[Metric, Field(description="The possible effect, such as sleep_hours")],
        start_date: Annotated[date, Field(description="First day, in the user's local time")],
        end_date: Annotated[date, Field(
            description="Last day, included. Use yesterday or earlier, as today is partial.")],
        lag_days: Annotated[int, Field(
            ge=0, le=30, description="Compare x with y this many days later")] = 0,
    ) -> dict:
        """Calculate how strongly two daily metrics move together, from -1 to 1.

        Days missing either value are skipped, never counted as zero. For weight, prefer
        weight_kg_7day_avg, which smooths daily swings, or weight_kg_7day_change, which suits
        questions about what makes weight rise or fall. Tell the user how many days were
        compared, that a correlation does not show cause, and that days with only some food
        logged distort the result. Trying many metrics or lags will turn up some strong
        numbers by chance.
        """
        try:
            return await relate(client(), x, y, start_date, end_date, lag_days)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Update an entry", readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=False))
    async def update_entry(
        id: Annotated[str, Field(description="ID from list_entries with added_by this_connector")],
        time: Annotated[AwareDatetime, Field(
            description="New start or measurement time, with UTC offset")] | None = None,
        amount_ml: Annotated[float, Field(gt=0, le=5000)] | None = None,
        weight_kg: Annotated[float, Field(ge=2, le=500)] | None = None,
        body_fat_pct: Annotated[float, Field(ge=1, le=80)] | None = None,
        height_cm: Annotated[float, Field(ge=30, le=280)] | None = None,
        exercise_type: Annotated[str, Field(
            pattern=r"^[A-Z][A-Z0-9_]*$", max_length=60)] | None = None,
        minutes: Annotated[float, Field(ge=1, le=1440)] | None = None,
        calories: Annotated[float, Field(
            ge=0, le=20000, description="Burned in an exercise")] | None = None,
        distance_km: Annotated[float, Field(ge=0, le=1000)] | None = None,
        name: Annotated[str, Field(min_length=1, max_length=100)] | None = None,
        notes: Annotated[str, Field(max_length=500)] | None = None,
        woke_at: Annotated[AwareDatetime, Field(
            description="For sleep. Use time for when the user fell asleep.")] | None = None,
        meal_type: Literal["BREAKFAST", "LUNCH", "DINNER", "SNACK"] | None = None,
        servings: Annotated[float, Field(
            gt=0, le=10000,
            description="New amount, in the unit it was logged with")] | None = None,
    ) -> dict:
        """Change an entry this connector added. Fields left out stay as they are.

        Works for water, weight, body fat, height, exercise, sleep and foods logged with
        log_found_food. Foods logged with log_meal cannot be edited, so delete those and log
        them again. The old values are not kept. An unconfirmed change is safe to repeat.
        """
        try:
            return await change_entry(client(), id, {
                "time": time, "amount_ml": amount_ml, "weight_kg": weight_kg,
                "body_fat_pct": body_fat_pct, "height_cm": height_cm,
                "exercise_type": exercise_type, "minutes": minutes, "calories": calories,
                "distance_km": distance_km, "name": name, "notes": notes, "woke_at": woke_at,
                "meal_type": meal_type, "servings": servings})
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Delete entries", readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=False))
    async def delete_entries(
        ids: Annotated[list[str], Field(
            min_length=1, max_length=50,
            description="IDs from list_entries with added_by this_connector, or from log_mood "
                        "or log_symptoms")],
    ) -> dict:
        """Permanently delete entries this connector added.

        This cannot be undone. Delete only entries the user asked to remove, and confirm
        first if it is unclear which ones they mean. To correct an entry, use update_entry
        where it can. If a status is unconfirmed, call list_entries to see what remains.
        """
        try:
            return await remove_entries(client(), ids)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Get daily summary", readOnlyHint=True, openWorldHint=False))
    async def get_daily_summary(
        start_date: Annotated[date, Field(description="First day, in the user's local time")],
        end_date: Annotated[date, Field(description="Last day, included")],
    ) -> dict:
        """Get food, water, steps, exercise, sleep, resting heart rate and weight for each day.

        Covers up to 366 days. Null means nothing was recorded, not zero. Sleep counts toward
        the day the user woke up and includes naps.
        """
        try:
            return await summarize_days(client(), start_date, end_date)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Get daily metrics", readOnlyHint=True, openWorldHint=False))
    async def get_daily_metrics(
        metrics: Annotated[list[DailyMetric], Field(min_length=1, max_length=8)],
        start_date: Annotated[date, Field(description="First day, in the user's local time")],
        end_date: Annotated[date, Field(description="Last day, included")],
    ) -> dict:
        """Get activity, heart, recovery, breathing, temperature or running metrics for each day.

        Covers up to 366 days. Null means nothing was recorded, not zero. Many metrics need a
        watch or tracker that measures them. Overnight metrics count toward the day the user
        woke up. Use get_daily_summary for food, water, sleep and weight.
        """
        try:
            return await read_days(client(), metrics, start_date, end_date)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Get a metric through the day", readOnlyHint=True, openWorldHint=False))
    async def get_timeline(
        metric: TimedMetric,
        start: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
        end: Annotated[AwareDatetime, Field(description="Same format, not included")],
        interval: Annotated[Interval, Field(
            description="Length of each period, or each_reading for raw readings")] = "hour",
    ) -> dict:
        """Get one metric through the day, such as heart rate by hour or steps by minute.

        Covers up to 14 days and 1,500 points. Periods without data are left out. These have
        only single readings, so use each_reading: heart_rate_variability_ms,
        oxygen_saturation_pct, breaths_per_minute, skin_temperature, activity_level and vo2_max.
        """
        try:
            return await read_timeline(client(), metric, start, end, interval)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Get profile and settings", readOnlyHint=True, openWorldHint=False))
    async def get_profile() -> dict:
        """Get the user's age, time zone, language, preferred units and stride length.

        Also shows whether irregular heart rhythm checks are on. Use the preferred units when
        you report results.
        """
        try:
            return await account.read(client())
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Update settings", readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=False))
    async def update_settings(
        distance_unit: DistanceUnit | None = None,
        weight_unit: WeightUnit | None = None,
        height_unit: HeightUnit | None = None,
        water_unit: WaterUnit | None = None,
        glucose_unit: GlucoseUnit | None = None,
        temperature_unit: TemperatureUnit | None = None,
        swim_unit: SwimUnit | None = None,
        walking_stride_cm: Annotated[float, Field(ge=10, le=300)] | None = None,
        running_stride_cm: Annotated[float, Field(ge=10, le=400)] | None = None,
    ) -> dict:
        """Change the units or stride lengths in the user's Google Health account.

        This changes what the Google Health app shows, so do it only when the user asks. Never
        use it to convert units in an answer. Google does not let apps change the time zone,
        language or age. Report any status of failed or unconfirmed.
        """
        try:
            return await account.change(client(), {
                "distance": distance_unit, "weight": weight_unit, "height": height_unit,
                "water": water_unit, "glucose": glucose_unit, "temperature": temperature_unit,
                "swim": swim_unit}, walking_stride_cm, running_stride_cm)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="List devices", readOnlyHint=True, openWorldHint=False))
    async def list_devices() -> dict:
        """List the user's paired trackers and scales, with battery level and last sync."""
        try:
            return await account.devices(client())
        except HealthError as error:
            raise ToolError(str(error)) from None

    return mcp


def build_app(config, store=None, transport=None):
    mcp = build_server(build_auth(config, store), transport)
    return mcp.http_app(path="/mcp", stateless_http=True, json_response=True)


def main():
    logging.basicConfig(level=logging.INFO)
    # Request URLs can contain sign-in codes and health query details.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    try:
        config = Config.from_env()
    except (ConfigError, ValueError) as error:
        sys.exit(f"Configuration error: {error}")
    host = "127.0.0.1" if config.public_url.startswith("http://localhost") else "0.0.0.0"
    uvicorn.run(build_app(config), host=host, port=config.port,
                access_log=False, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
