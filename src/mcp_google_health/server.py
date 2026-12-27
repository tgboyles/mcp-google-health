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

from .analysis import LEAD_DAYS, WEIGHT_AVERAGE, WEIGHT_CHANGE, correlate
from .auth import build_auth
from .config import Config, ConfigError
from .health import KINDS, HealthClient, HealthError, UncertainWrite, end_of, start_of

MAX_DAYS = 366
CHUNK_DAYS = 90
CLOCK_SKEW = timedelta(minutes=5)
WRITABLE_TYPES = "|".join(kind.data_type for kind in KINDS.values() if kind.writable)
ENTRY_ID = re.compile(rf"users/[^/\s]+/dataTypes/({WRITABLE_TYPES})/dataPoints/[^/\s]+")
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


def _check_range(start_date, end_date):
    if end_date < start_date:
        raise ToolError("end_date is before start_date.")
    if (end_date - start_date).days >= MAX_DAYS:
        raise ToolError(f"Request at most {MAX_DAYS} days at a time.")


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
        await client.create(kind, start, values, end)
    except UncertainWrite as error:
        try:
            if await saved():
                return {"status": "logged"}
        except HealthError:
            pass
        return {"status": "unconfirmed", "detail": str(error)}
    return {"status": "logged"}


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


async def save_measurement(client, measured_at, weight_kg, body_fat_pct):
    measured_at = _past("measured_at", measured_at)
    if weight_kg is None and body_fat_pct is None:
        raise ToolError("Give a weight, a body fat percentage, or both.")
    result = {"measured_at": measured_at.isoformat()}
    if weight_kg is not None:
        grams = round(weight_kg * 1000)
        result["weight"] = {"weight_kg": weight_kg} | await _save_or_explain(
            client, "weight", measured_at, {"weightGrams": grams}, _matches(grams, "weightGrams"))
    if body_fat_pct is not None:
        result["body_fat"] = {"body_fat_pct": body_fat_pct} | await _save_or_explain(
            client, "body_fat", measured_at, {"percentage": body_fat_pct},
            lambda log: abs(log.get("percentage", -1) - body_fat_pct) < 0.05)
    return result


async def _save_or_explain(client, *args):
    # One rejected measurement must not hide that the other was saved.
    try:
        return await save_entry(client, *args)
    except HealthError as error:
        return {"status": "failed", "detail": str(error)}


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
              "displayName": name or exercise_type.replace("_", " ").capitalize(),
              "activeDuration": f"{round(minutes * 60)}s"}
    if notes:
        values["notes"] = notes
    return {"exercise_type": exercise_type, "started_at": started_at.isoformat(),
            "minutes": minutes} | await save_entry(
        client, "exercise", started_at, values,
        lambda log: log.get("exerciseType") == exercise_type, ended_at)


async def save_sleep(client, fell_asleep_at, woke_at):
    fell_asleep_at = fell_asleep_at.replace(microsecond=0)
    woke_at = _past("woke_at", woke_at)
    if not timedelta(minutes=1) <= woke_at - fell_asleep_at <= timedelta(hours=24):
        raise ToolError("woke_at must be 1 minute to 24 hours after fell_asleep_at.")
    # Google totals sleep from its stages, so record the whole period as asleep.
    stage = {"startTime": fell_asleep_at.isoformat(), "endTime": woke_at.isoformat(),
             "startUtcOffset": f"{int(fell_asleep_at.utcoffset().total_seconds())}s",
             "endUtcOffset": f"{int(woke_at.utcoffset().total_seconds())}s", "type": "ASLEEP"}
    return {"fell_asleep_at": fell_asleep_at.isoformat(), "woke_at": woke_at.isoformat(),
            "hours": _hours(woke_at - fell_asleep_at)} | await save_entry(
        client, "sleep", fell_asleep_at, {"type": "CLASSIC", "stages": [stage]},
        lambda log: end_of(log) == woke_at, woke_at)


def _hours(length):
    return round(length.total_seconds() / 3600, 2)


def _time_asleep(log):
    minutes = int(log.get("summary", {}).get("minutesAsleep") or 0)
    return timedelta(minutes=minutes) if minutes else end_of(log) - start_of(log)


def _time_active(log):
    if log.get("activeDuration"):
        return timedelta(seconds=float(log["activeDuration"].rstrip("s")))
    return end_of(log) - start_of(log)


def _day(value):
    return date(value["year"], value["month"], value["day"])


def _describe(kind, log):
    if kind == "resting_heart_rate":
        return {"date": _day(log["date"]).isoformat(), "bpm": int(log["beatsPerMinute"])}
    entry = {"time": start_of(log).isoformat()}
    if kind == "meal":
        protein = next((n.get("quantity", {}).get("grams") for n in log.get("nutrients", [])
                        if n.get("nutrient") == "PROTEIN"), None)
        return entry | {
            "name": log.get("foodDisplayName"), "meal_type": log.get("mealType"),
            "calories": _rounded(log.get("energy", {}).get("kcal"), 0),
            "protein_g": _rounded(protein),
            "carbs_g": _rounded(log.get("totalCarbohydrate", {}).get("grams")),
            "fat_g": _rounded(log.get("totalFat", {}).get("grams"))}
    if kind == "water":
        return entry | {
            "amount_ml": _rounded(log.get("amountConsumed", {}).get("milliliters"), 0)}
    if kind == "weight":
        return entry | {"weight_kg": _rounded(log["weightGrams"] / 1000, 2)}
    if kind == "body_fat":
        return entry | {"body_fat_pct": _rounded(log["percentage"])}
    if kind == "sleep":
        stages = log.get("summary", {}).get("stagesSummary", [])
        return entry | {
            "woke_at": end_of(log).isoformat(), "hours_asleep": _hours(_time_asleep(log)),
            "main_sleep": log.get("metadata", {}).get("mainSleep"),
            "stage_minutes": {s["type"]: int(s.get("minutes", 0)) for s in stages}}
    summary = log.get("metricsSummary", {})
    distance = summary.get("distanceMillimeters")
    heart_rate = summary.get("averageHeartRateBeatsPerMinute")
    return entry | {
        "exercise_type": log.get("exerciseType"), "name": log.get("displayName"),
        "minutes": round(_time_active(log).total_seconds() / 60, 1),
        "calories": _rounded(summary.get("caloriesKcal"), 0),
        "distance_km": None if distance is None else _rounded(distance / 1_000_000, 2),
        "average_heart_rate": None if heart_rate is None else int(heart_rate)}


async def find_entries(client, kind, start_date, end_date, own=False):
    _check_range(start_date, end_date)
    if own and not KINDS[kind].writable:
        raise ToolError(f"This connector cannot add {kind} entries.")
    entries = []
    for name, log in await client.entries(kind, start_date, end_date, own):
        entries.append(({"id": name} if own else {}) | _describe(kind, log))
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


def _rounded(value, digits=1):
    return None if value is None else round(float(value), digits)


async def daily_rows(client, start_date, end_date):
    async def totals(data_type):
        starts = range(0, (end_date - start_date).days + 1, CHUNK_DAYS)
        chunks = await asyncio.gather(*(client.daily_rollup(
            data_type, start_date + timedelta(days=n),
            min(start_date + timedelta(days=n + CHUNK_DAYS - 1), end_date)) for n in starts))
        return {day: value for chunk in chunks for day, value in chunk.items()}

    async def added_up(kind, day_of, length_of):
        days = {}
        for _, log in await client.entries(kind, start_date, end_date):
            day = day_of(log).date()
            days[day] = days.get(day, timedelta()) + length_of(log)
        return days

    async def heart_rates():
        found = await client.entries("resting_heart_rate", start_date, end_date)
        return {_day(log["date"]): int(log["beatsPerMinute"]) for _, log in found}

    steps, food, water, weight, fat, exercise, sleep, resting = await asyncio.gather(
        totals("steps"), totals("nutrition-log"), totals("hydration-log"), totals("weight"),
        totals("body-fat"), added_up("exercise", start_of, _time_active),
        added_up("sleep", end_of, _time_asleep), heart_rates())

    rows = []
    for index in range((end_date - start_date).days + 1):
        day = start_date + timedelta(days=index)
        eaten = food.get(day, {})
        protein = next((n.get("quantity", {}).get("gramsSum")
                        for n in eaten.get("nutrients", []) if n.get("nutrient") == "PROTEIN"), None)
        count = steps.get(day, {}).get("countSum")
        grams = weight.get(day, {}).get("weightGramsAvg")
        rows.append({
            "date": day.isoformat(),
            "calories": _rounded(eaten.get("energy", {}).get("kcalSum"), 0),
            "protein_g": _rounded(protein),
            "carbs_g": _rounded(eaten.get("totalCarbohydrate", {}).get("gramsSum")),
            "fat_g": _rounded(eaten.get("totalFat", {}).get("gramsSum")),
            "water_ml": _rounded(
                water.get(day, {}).get("amountConsumed", {}).get("millilitersSum"), 0),
            "steps": None if count is None else int(count),
            "exercise_minutes": round(exercise[day].total_seconds() / 60) if day in exercise
            else None,
            "sleep_hours": _hours(sleep[day]) if day in sleep else None,
            "resting_heart_rate": resting.get(day),
            "weight_kg": None if grams is None else _rounded(grams / 1000, 2),
            "body_fat_pct": _rounded(fat.get(day, {}).get("bodyFatPercentageAvg")),
        })
    return rows


async def summarize_days(client, start_date, end_date):
    _check_range(start_date, end_date)
    rows = await daily_rows(client, start_date, end_date)
    counted = [m for m in METRICS if m not in ("protein_g", "carbs_g", "fat_g")]
    return {"days": rows, "days_with_data": {
        key: sum(row[key] is not None for row in rows) for key in counted}}


async def relate(client, x, y, start_date, end_date, lag_days):
    _check_range(start_date, end_date)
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
        Entries cannot be edited, only deleted, so ask first if a portion is unclear enough to change the
        result much. To retry, repeat the same names and eaten_at so nothing is logged twice.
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
        title="Log weight or body fat", readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False))
    async def log_measurement(
        measured_at: Annotated[AwareDatetime, Field(
            description="Local time with UTC offset, such as 2026-01-31T08:00:00-05:00")],
        weight_kg: Annotated[float, Field(
            ge=2, le=500, description="Convert to kg first")] | None = None,
        body_fat_pct: Annotated[float, Field(ge=1, le=80)] | None = None,
    ) -> dict:
        """Add a weight, a body fat percentage, or both to Google Health.

        To retry, repeat the same values and measured_at so nothing is logged twice.
        Report any status of failed or unconfirmed.
        """
        try:
            return await save_measurement(client(), measured_at, weight_kg, body_fat_pct)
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
        name: Annotated[str, Field(max_length=100, description="Only used with OTHER")] | None = None,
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
        title="List entries", readOnlyHint=True, openWorldHint=False))
    async def list_entries(
        kind: EntryKind,
        start_date: Annotated[date, Field(description="First day, in the user's local time")],
        end_date: Annotated[date, Field(description="Last day, included")],
        added_by: Annotated[Literal["anyone", "this_connector"], Field(
            description="Use this_connector to get the IDs delete_entries needs")] = "anyone",
    ) -> dict:
        """List individual entries, such as each meal, workout, night of sleep or weigh-in.

        By default this covers every source, including trackers and the Google Health app.
        Only entries this connector added can be deleted, and only those have IDs. Sleep is
        listed on the day the user woke up. Use get_daily_summary for daily totals.
        """
        try:
            return await find_entries(
                client(), kind, start_date, end_date, added_by == "this_connector")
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
        title="Delete entries", readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=False))
    async def delete_entries(
        ids: Annotated[list[str], Field(
            min_length=1, max_length=50, description="IDs from list_entries with added_by this_connector")],
    ) -> dict:
        """Permanently delete entries this connector added.

        This cannot be undone. Delete only entries the user asked to remove, and confirm
        first if it is unclear which ones they mean. To correct an entry, delete it and log
        it again. If a status is unconfirmed, call list_entries to see what remains.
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
