import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastmcp.exceptions import ToolError

from mcp_google_health.health import HealthClient, HealthError
from mcp_google_health.server import Food, relate, save_meal, summarize_days

EATEN = datetime(2026, 1, 31, 8, 0, tzinfo=timezone(timedelta(hours=-5)))
EGGS = Food(name="Eggs (2)", calories=140, protein_g=12, carbs_g=1, fat_g=10, sodium_mg=140)
TOAST = Food(name="Toast (1 slice)", calories=80, protein_g=3, carbs_g=15, fat_g=1)


class FakeHealth:
    """Google Health, holding meals in memory."""

    def __init__(self):
        self.meals, self.creates, self.ranges = [], 0, []
        self.on_create = None
        self.rollups, self.sessions = {}, {}
        self.fail_reads = []

    def __call__(self, request):
        assert request.headers["Authorization"] == "Bearer token"
        creating = request.method == "POST" and request.url.path.endswith("dataPoints")
        if self.fail_reads and not creating:
            return httpx.Response(self.fail_reads.pop(0), json={"error": {"message": "busy"}})
        if request.url.path.endswith(":dailyRollUp"):
            return self.rollup(request)
        if request.method == "GET":
            if request.url.path.endswith(":reconcile"):
                kind = request.url.path.split("/")[-2]
                return httpx.Response(200, json={"dataPoints": self.sessions.get(kind, [])})
            query = parse_qs(urlparse(str(request.url)).query)
            assert query["dataSourceFamily"] == ["users/me/dataSourceFamilies/self-sources"]
            # Google rejects start_time for this data type.
            assert query["filter"] == [
                'nutrition_log.interval.civil_start_time >= "2026-01-30" AND '
                'nutrition_log.interval.civil_start_time < "2026-02-02"']
            return httpx.Response(
                200, json={"dataPoints": [{"nutritionLog": m} for m in self.meals]})
        self.creates += 1
        meal = json.loads(request.content)["nutritionLog"]
        if self.on_create:
            return self.on_create(self, meal, request)
        self.meals.append(meal)
        return httpx.Response(200, json={"done": True, "response": {"name": "n"}})

    def rollup(self, request):
        body = json.loads(request.content)
        kind = request.url.path.split("/dataTypes/")[1].split("/")[0]
        start, end = (date(**body["range"][k]["date"]) for k in ("start", "end"))
        assert (end - start).days <= 90
        self.ranges.append((kind, start, end))
        points = [p for d, p in self.rollups.get(kind, {}).items() if start <= d < end]
        page = int(body.get("pageToken", 0))
        reply = {"rollupDataPoints": points[page:page + 1]}
        if page + 1 < len(points):
            reply["nextPageToken"] = str(page + 1)
        return httpx.Response(200, json=reply)


def point(day, **value):
    return {"civilStartTime": {"date": {"year": day.year, "month": day.month, "day": day.day}},
            **value}


@pytest.fixture
def fake():
    return FakeHealth()


@pytest.fixture
async def client(fake):
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        yield HealthClient("token", http, backoff=0)


def statuses(result):
    return [f["status"] for f in result["foods"]]


async def test_logs_each_food(client, fake):
    result = await save_meal(client, [EGGS, TOAST], "BREAKFAST", EATEN)
    assert statuses(result) == ["logged", "logged"]
    meal = fake.meals[0]
    assert meal["interval"] == {
        "startTime": "2026-01-31T13:00:00Z", "startUtcOffset": "-18000s",
        "endTime": "2026-01-31T13:00:01Z", "endUtcOffset": "-18000s"}
    assert meal["mealType"] == "BREAKFAST" and meal["energy"] == {"kcal": 140}
    assert {"nutrient": "SODIUM", "quantity": {"grams": 0.14}} in meal["nutrients"]
    assert "SUGAR" not in str(meal)


async def test_repeating_a_call_logs_nothing_twice(client, fake):
    await save_meal(client, [EGGS], "BREAKFAST", EATEN)
    result = await save_meal(client, [EGGS, TOAST], "BREAKFAST", EATEN)
    assert statuses(result) == ["already_logged", "logged"]
    assert len(fake.meals) == 2


async def test_repeat_is_matched_by_moment_not_offset(client, fake):
    await save_meal(client, [EGGS], "BREAKFAST", EATEN)
    same = await save_meal(client, [EGGS], "BREAKFAST", EATEN.astimezone(timezone.utc))
    later = await save_meal(client, [EGGS], "BREAKFAST", EATEN + timedelta(minutes=1))
    assert statuses(same) == ["already_logged"] and statuses(later) == ["logged"]


async def test_timeout_after_saving_is_found_and_not_resent(client, fake):
    def save_then_time_out(fake, meal, request):
        fake.meals.append(meal)
        raise httpx.ReadTimeout("slow", request=request)
    fake.on_create = save_then_time_out
    assert statuses(await save_meal(client, [EGGS], "BREAKFAST", EATEN)) == ["logged"]
    assert fake.creates == 1


async def test_unsaved_server_error_is_unconfirmed_and_not_resent(client, fake):
    fake.on_create = lambda *a: httpx.Response(504, json={"error": {"message": "late"}})
    assert statuses(await save_meal(client, [EGGS], "BREAKFAST", EATEN)) == ["unconfirmed"]
    assert fake.creates == 1


async def test_one_rejected_food_does_not_hide_the_others(client, fake):
    def reject_eggs(fake, meal, request):
        if "Eggs" in meal["foodDisplayName"]:
            return httpx.Response(400, json={"error": {"message": "bad"}})
        return httpx.Response(200, json={"done": True})
    fake.on_create = reject_eggs
    result = await save_meal(client, [EGGS, TOAST], "BREAKFAST", EATEN)
    assert statuses(result) == ["failed", "logged"]
    assert "bad" in result["foods"][0]["detail"]


async def test_nothing_is_written_if_the_duplicate_check_fails(client, fake):
    fake.fail_reads = [400]
    with pytest.raises(HealthError):
        await save_meal(client, [EGGS], "BREAKFAST", EATEN)
    assert fake.creates == 0


async def test_rejects_future_and_repeated_foods(client, fake):
    with pytest.raises(ToolError, match="future"):
        await save_meal(client, [EGGS], "LUNCH", datetime.now(timezone.utc) + timedelta(hours=1))
    with pytest.raises(ToolError, match="same name"):
        await save_meal(client, [EGGS, EGGS], "LUNCH", EATEN)
    assert fake.creates == 0


async def test_summary_keeps_missing_days_null_and_zero_as_zero(client, fake):
    first, second = date(2026, 3, 1), date(2026, 3, 2)
    fake.rollups = {
        "steps": {second: point(second, steps={"countSum": "0"}),
                  first: point(first, steps={"countSum": "3822"})},
        "nutrition-log": {first: point(first, nutritionLog={
            "energy": {"kcalSum": 1850.4}, "totalCarbohydrate": {"gramsSum": 200},
            "totalFat": {"gramsSum": 70.26},
            "nutrients": [{"nutrient": "PROTEIN", "quantity": {"gramsSum": 90}}]})},
        "hydration-log": {first: point(first, hydrationLog={
            "amountConsumed": {"millilitersSum": 750}})},
        "weight": {second: point(second, weight={"weightGramsAvg": 80123})},
        "body-fat": {second: point(second, bodyFat={"bodyFatPercentageAvg": 21.46})},
    }
    def interval(start, end):
        return {"startTime": start, "startUtcOffset": "-18000s",
                "endTime": end, "endUtcOffset": "-18000s"}
    fake.sessions = {
        # Woke on March 2 local time, then napped. One has a total from Google, one does not.
        "sleep": [
            {"sleep": {"interval": interval("2026-03-02T04:00:00Z", "2026-03-02T12:00:00Z"),
                       "summary": {"minutesAsleep": "420"}}},
            {"sleep": {"interval": interval("2026-03-02T19:00:00Z", "2026-03-02T19:30:00Z")}}],
        # 9 PM on March 1 local time is already March 2 in UTC.
        "exercise": [{"exercise": {
            "interval": interval("2026-03-02T02:00:00Z", "2026-03-02T03:00:00Z"),
            "activeDuration": "2700s"}}],
        "daily-resting-heart-rate": [{"dailyRestingHeartRate": {
            "date": {"year": 2026, "month": 3, "day": 1}, "beatsPerMinute": "58"}}]}
    result = await summarize_days(client, first, date(2026, 3, 3))
    new = ("exercise_minutes", "sleep_hours", "resting_heart_rate", "body_fat_pct")
    assert [[row.pop(key) for key in new] for row in result["days"]] == [
        [45, None, 58, None], [None, 7.5, None, 21.5], [None, None, None, None]]
    assert result["days"] == [
        {"date": "2026-03-01", "calories": 1850, "protein_g": 90, "carbs_g": 200,
         "fat_g": 70.3, "water_ml": 750, "steps": 3822, "weight_kg": None},
        {"date": "2026-03-02", "calories": None, "protein_g": None, "carbs_g": None,
         "fat_g": None, "water_ml": None, "steps": 0, "weight_kg": 80.12},
        {"date": "2026-03-03", "calories": None, "protein_g": None, "carbs_g": None,
         "fat_g": None, "water_ml": None, "steps": None, "weight_kg": None}]
    assert result["days_with_data"] == {
        "calories": 1, "water_ml": 1, "steps": 2, "exercise_minutes": 1, "sleep_hours": 1,
        "resting_heart_rate": 1, "weight_kg": 1, "body_fat_pct": 1}


async def test_long_ranges_are_split_without_gaps(client, fake):
    await summarize_days(client, date(2026, 1, 1), date(2026, 7, 31))
    steps = sorted(r[1:] for r in fake.ranges if r[0] == "steps")
    assert steps[0][0] == date(2026, 1, 1) and steps[-1][1] == date(2026, 8, 1)
    assert all(a[1] == b[0] for a, b in zip(steps, steps[1:]))


async def test_reads_retry_then_give_up(client, fake):
    fake.fail_reads = [503, 429]
    await client.daily_rollup("steps", date(2026, 1, 1), date(2026, 1, 2))
    fake.fail_reads = [503] * 3
    with pytest.raises(HealthError, match="503"):
        await client.daily_rollup("steps", date(2026, 1, 1), date(2026, 1, 2))


async def test_bad_ranges(client):
    with pytest.raises(ToolError, match="before"):
        await summarize_days(client, date(2026, 1, 2), date(2026, 1, 1))
    with pytest.raises(ToolError, match="at most"):
        await summarize_days(client, date(2025, 1, 1), date(2026, 1, 2))


async def test_relationship_reads_earlier_weights_to_fill_the_average(client, fake):
    first = date(2026, 3, 1)
    days = [first + timedelta(days=n) for n in range(-13, 14)]
    fake.rollups = {
        "steps": {d: point(d, steps={"countSum": str(1000 + 7 * n)}) for n, d in enumerate(days)},
        "weight": {d: point(d, weight={"weightGramsAvg": 80000 - 100 * n})
                   for n, d in enumerate(days)}}
    result = await relate(client, "steps", "weight_kg_7day_avg", first, days[-1], 0)
    assert (result["correlation"], result["days_compared"]) == (-1, 14)
    with pytest.raises(ToolError, match="different"):
        await relate(client, "steps", "steps", first, days[-1], 0)
