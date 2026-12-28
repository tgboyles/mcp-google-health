"""Logging, listing and deleting, against a small stand-in for Google Health."""
import json
import re
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastmcp.exceptions import ToolError

from mcp_google_health.health import HealthClient, HealthError
from mcp_google_health.server import (
    find_entries, remove_entries, save_exercise, save_measurement, save_sleep, save_water)

DRUNK = datetime(2026, 1, 31, 8, 0, tzinfo=timezone(timedelta(hours=-5)))
PREFIX = "users/me/dataTypes/"
MEAL, WATER = PREFIX + "nutrition-log/dataPoints/a1", PREFIX + "hydration-log/dataPoints/b2"


class FakeHealth:
    def __init__(self):
        self.points, self.requests, self.reply = [], [], None

    def __call__(self, request):
        self.requests.append(request)
        if request.method == "GET":
            self.check_rules(request)
            page = int(request.url.params.get("pageToken", 0))
            body = {"dataPoints": self.points[page:page + 1]}
            if page + 1 < len(self.points):
                body["nextPageToken"] = str(page + 1)
            return httpx.Response(200, json=body)
        if self.reply:
            return self.reply(request)
        if request.url.path.endswith("/dataPoints"):
            self.points.append(json.loads(request.content))
        return httpx.Response(200, json={"done": True})

    @staticmethod
    def check_rules(request):
        """Apply the limits in Google's documentation, which reject anything else."""
        kind, method = request.url.path.split("/dataTypes/")[1].split("/")
        field = {"sleep": "interval.civil_end_time", "weight": "sample_time.civil_time",
                 "body-fat": "sample_time.civil_time", "daily-resting-heart-rate": "date",
                 }.get(kind, "interval.civil_start_time")
        field, day = re.escape(f"{kind.replace('-', '_')}.{field}"), r'"\d{4}-\d\d-\d\d"'
        assert re.fullmatch(f"{field} >= {day} AND {field} < {day}", request.url.params["filter"])
        source = request.url.params.get("dataSourceFamily")
        assert source in (None, "users/me/dataSourceFamilies/self-sources")
        assert not (kind == "sleep" and source and method != "dataPoints:reconcile")

    @property
    def writes(self):
        return [r for r in self.requests if r.method == "POST"]


@pytest.fixture
def fake():
    return FakeHealth()


@pytest.fixture
async def client(fake):
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        yield HealthClient("token", http, backoff=0)


def time_out(request):
    raise httpx.ReadTimeout("slow", request=request)


async def test_water_is_logged_once(client, fake):
    assert (await save_water(client, 500, DRUNK))["status"] == "logged"
    assert (await save_water(client, 500, DRUNK))["status"] == "already_logged"
    assert len(fake.writes) == 1
    assert fake.writes[0].url.path.endswith("/hydration-log/dataPoints")
    assert fake.points[0]["hydrationLog"] == {
        "interval": {"startTime": "2026-01-31T13:00:00Z", "startUtcOffset": "-18000s",
                     "endTime": "2026-01-31T13:00:01Z", "endUtcOffset": "-18000s"},
        "amountConsumed": {"milliliters": 500}}


async def test_unconfirmed_water_is_not_resent(client, fake):
    fake.reply = time_out
    assert (await save_water(client, 500, DRUNK))["status"] == "unconfirmed"
    assert len(fake.writes) == 1


async def test_rejected_and_future_water_raise(client, fake):
    with pytest.raises(ToolError, match="drunk_at is in the future"):
        await save_water(client, 500, datetime.now(timezone.utc) + timedelta(hours=1))
    assert fake.writes == []
    fake.reply = lambda r: httpx.Response(400, json={"error": {"message": "bad"}})
    with pytest.raises(HealthError, match="bad"):
        await save_water(client, 500, DRUNK)


async def test_lists_every_page_in_local_time(client, fake):
    interval = {"startTime": "2026-02-01T03:00:00Z", "startUtcOffset": "-18000s"}
    fake.points = [
        {"name": f"{MEAL}{n}", "nutritionLog": {
            "interval": interval, "foodDisplayName": f"Food {n}", "mealType": "SNACK",
            "energy": {"kcal": 99.6}}} for n in range(2)]
    result = await find_entries(client, "meal", date(2026, 1, 31), date(2026, 1, 31), own=True)
    assert result["entries"][1] == {
        "id": f"{MEAL}1", "time": "2026-01-31T22:00:00-05:00", "name": "Food 1",
        "meal_type": "SNACK", "calories": 100, "protein_g": None, "carbs_g": None, "fat_g": None,
        "fiber_g": None, "sugar_g": None, "saturated_fat_g": None, "sodium_mg": None}
    assert fake.requests[0].url.params["filter"] == (
        'nutrition_log.interval.civil_start_time >= "2026-01-31" AND '
        'nutrition_log.interval.civil_start_time < "2026-02-01"')


async def test_lists_water(client, fake):
    await save_water(client, 500, DRUNK)
    fake.points[0]["name"] = WATER
    result = await find_entries(client, "water", date(2026, 1, 31), date(2026, 1, 31), own=True)
    assert result["entries"] == [
        {"id": WATER, "time": "2026-01-31T08:00:00-05:00", "amount_ml": 500}]


async def test_deletes_each_type_separately(client, fake):
    result = await remove_entries(client, [MEAL, WATER, MEAL])
    assert [e["status"] for e in result["entries"]] == ["deleted", "deleted"]
    sent = {r.url.path.split("/dataTypes/")[1]: json.loads(r.content) for r in fake.writes}
    assert sent == {"nutrition-log/dataPoints:batchDelete": {"names": [MEAL]},
                    "hydration-log/dataPoints:batchDelete": {"names": [WATER]}}


@pytest.mark.parametrize("bad", [
    "", "a1", PREFIX + "steps/dataPoints/a1", PREFIX + "nutrition-log/dataPoints/",
    MEAL + "/x", MEAL + "\n"])
async def test_one_bad_id_stops_the_whole_delete(client, fake, bad):
    with pytest.raises(ToolError, match="Nothing was deleted"):
        await remove_entries(client, [MEAL, bad])
    assert fake.requests == []


async def test_delete_never_claims_unconfirmed_success(client, fake):
    fake.reply = time_out
    assert (await remove_entries(client, [MEAL]))["entries"][0]["status"] == "unconfirmed"
    fake.reply = lambda r: httpx.Response(200, json={"done": False})
    assert (await remove_entries(client, [MEAL]))["entries"][0]["status"] == "unconfirmed"
    fake.reply = lambda r: httpx.Response(403, json={"error": {"message": "not yours"}})
    entry = (await remove_entries(client, [MEAL]))["entries"][0]
    assert entry["status"] == "failed" and "not yours" in entry["detail"]


WOKE = DRUNK
ASLEEP = WOKE - timedelta(hours=8)
DAY = date(2026, 1, 31)


async def test_measurements_are_logged_once_each(client, fake):
    first = await save_measurement(client, DRUNK, 80.55, 21.4)
    again = await save_measurement(client, DRUNK, 80.55, 21.4)
    assert [first[k]["status"] for k in ("weight", "body_fat")] == ["logged"] * 2
    assert [again[k]["status"] for k in ("weight", "body_fat")] == ["already_logged"] * 2
    when = {"physicalTime": "2026-01-31T13:00:00Z", "utcOffset": "-18000s"}
    assert fake.points == [{"weight": {"sampleTime": when, "weightGrams": 80550}},
                           {"bodyFat": {"sampleTime": when, "percentage": 21.4}}]


async def test_one_rejected_measurement_does_not_hide_the_other(client, fake):
    fake.reply = lambda r: (
        httpx.Response(400, json={"error": {"message": "bad"}}) if "body-fat" in r.url.path
        else httpx.Response(200, json={"done": True}))
    result = await save_measurement(client, DRUNK, 80, 21)
    assert result["weight"]["status"] == "logged" and result["body_fat"]["status"] == "failed"
    with pytest.raises(ToolError, match="Give a weight"):
        await save_measurement(client, DRUNK, None, None)


async def test_exercise(client, fake):
    async def log(kind="WALKING", start=DRUNK):
        return (await save_exercise(client, kind, start, 45, None, 3.2, None, None))["status"]
    assert [await log(), await log(), await log("YOGA")] == ["logged", "already_logged", "logged"]
    assert fake.points[0]["exercise"] == {
        "interval": {"startTime": "2026-01-31T13:00:00Z", "startUtcOffset": "-18000s",
                     "endTime": "2026-01-31T13:45:00Z", "endUtcOffset": "-18000s"},
        "exerciseType": "WALKING", "displayName": "Walking", "activeDuration": "2700s",
        "metricsSummary": {"distanceMillimeters": 3200000}}
    listed = (await find_entries(client, "exercise", DAY, DAY))["entries"][0]
    assert "id" not in listed
    assert (listed["minutes"], listed["distance_km"], listed["calories"]) == (45, 3.2, None)
    with pytest.raises(ToolError, match="future"):
        await log(start=datetime.now(timezone.utc) - timedelta(minutes=10))


async def test_sleep(client, fake):
    assert (await save_sleep(client, ASLEEP, WOKE))["status"] == "logged"
    assert (await save_sleep(client, ASLEEP, WOKE))["status"] == "already_logged"
    sleep = fake.points[0]["sleep"]
    assert sleep["interval"]["endTime"] == "2026-01-31T13:00:00Z"
    assert sleep["type"] == "CLASSIC" and sleep["stages"][0]["type"] == "ASLEEP"
    # The merged endpoint names its ID field differently.
    fake.points[0]["dataPointName"] = PREFIX + "sleep/dataPoints/c3"
    listed = (await find_entries(client, "sleep", DAY, DAY, own=True))["entries"][0]
    assert listed["id"].endswith("/c3") and listed["hours_asleep"] == 8
    for start, end in ((WOKE, ASLEEP), (WOKE - timedelta(hours=25), WOKE)):
        with pytest.raises(ToolError, match="24 hours"):
            await save_sleep(client, start, end)


async def test_resting_heart_rate_is_read_only(client, fake):
    fake.points = [{"dailyRestingHeartRate": {
        "date": {"year": 2026, "month": 1, "day": 31}, "beatsPerMinute": "58"}}]
    result = await find_entries(client, "resting_heart_rate", DAY, DAY)
    assert result["entries"] == [{"date": "2026-01-31", "bpm": 58}]
    with pytest.raises(ToolError, match="cannot add"):
        await find_entries(client, "resting_heart_rate", DAY, DAY, own=True)
