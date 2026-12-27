"""Water, listing and deleting, against a small stand-in for Google Health."""
import json
import re
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastmcp.exceptions import ToolError

from mcp_google_health.health import HealthClient, HealthError
from mcp_google_health.server import find_entries, remove_entries, save_water

DRUNK = datetime(2026, 1, 31, 8, 0, tzinfo=timezone(timedelta(hours=-5)))
PREFIX = "users/me/dataTypes/"
MEAL, WATER = PREFIX + "nutrition-log/dataPoints/a1", PREFIX + "hydration-log/dataPoints/b2"


class FakeHealth:
    def __init__(self):
        self.points, self.requests, self.reply = [], [], None

    def __call__(self, request):
        self.requests.append(request)
        if request.method == "GET":
            assert request.url.params["dataSourceFamily"].endswith("/self-sources")
            # Google rejects start_time for these data types.
            kind = request.url.path.split("/")[-2].replace("-", "_")
            field, day = kind + r"\.interval\.civil_start_time", r'"\d{4}-\d\d-\d\d"'
            assert re.fullmatch(f"{field} >= {day} AND {field} < {day}",
                                request.url.params["filter"])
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
    result = await find_entries(client, "meal", date(2026, 1, 31), date(2026, 1, 31))
    assert result["entries"][1] == {
        "id": f"{MEAL}1", "time": "2026-01-31T22:00:00-05:00", "name": "Food 1",
        "meal_type": "SNACK", "calories": 100}
    assert fake.requests[0].url.params["filter"] == (
        'nutrition_log.interval.civil_start_time >= "2026-01-31" AND '
        'nutrition_log.interval.civil_start_time < "2026-02-01"')


async def test_lists_water(client, fake):
    await save_water(client, 500, DRUNK)
    fake.points[0]["name"] = WATER
    result = await find_entries(client, "water", date(2026, 1, 31), date(2026, 1, 31))
    assert result["entries"] == [
        {"id": WATER, "time": "2026-01-31T08:00:00-05:00", "amount_ml": 500}]


async def test_deletes_each_type_separately(client, fake):
    result = await remove_entries(client, [MEAL, WATER, MEAL])
    assert [e["status"] for e in result["entries"]] == ["deleted", "deleted"]
    sent = {r.url.path.split("/dataTypes/")[1]: json.loads(r.content) for r in fake.writes}
    assert sent == {"nutrition-log/dataPoints:batchDelete": {"names": [MEAL]},
                    "hydration-log/dataPoints:batchDelete": {"names": [WATER]}}


@pytest.mark.parametrize("bad", [
    "", "a1", PREFIX + "weight/dataPoints/a1", PREFIX + "nutrition-log/dataPoints/",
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
