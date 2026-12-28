"""Metrics, editing, foods, feelings and account tools, against Google's documented rules."""
import json
import re
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastmcp.exceptions import ToolError

from mcp_google_health import account, foods
from mcp_google_health.health import KINDS, HealthClient, HealthError
from mcp_google_health.metrics import METRICS, read_days, read_timeline
from mcp_google_health.server import (
    change_entry, find_entries, remove_entries, save_feeling, save_found_food, save_measurement)

EASTERN = timezone(timedelta(hours=-5))
NOON = datetime(2026, 1, 31, 12, 0, tzinfo=EASTERN)
DAY = date(2026, 1, 31)
WHEN = {"startTime": "2026-01-31T17:00:00Z", "startUtcOffset": "-18000s",
        "endTime": "2026-01-31T17:30:00Z", "endUtcOffset": "-18000s"}
SAMPLE = {"physicalTime": "2026-01-31T17:00:00Z", "utcOffset": "-18000s"}
TYPES = "users/me/dataTypes/"

# What Google's data type table says each type supports. "r" is both rollups.
SUPPORTED = {name: set(ops.split()) for ops, names in {
    "list reconcile r": "active-energy-burned active-minutes active-zone-minutes altitude distance "
                        "heart-rate run-vo2-max running-vertical-oscillation sedentary-period "
                        "speed step-cadence steps stride-length swim-lengths-data "
                        "time-in-heart-rate-zone",
    "list reconcile": "activity-level daily-heart-rate-variability daily-heart-rate-zones "
                      "daily-oxygen-saturation daily-respiratory-rate daily-resting-heart-rate "
                      "daily-sleep-temperature-derivations daily-vo2-max heart-rate-variability "
                      "oxygen-saturation respiratory-rate-sleep-summary vo2-max",
    "list get reconcile r": "blood-glucose core-body-temperature mindfulness-session",
    "r": "calories-in-heart-rate-zone total-calories",
    "reconcile r": "floors",
    "list": "electrocardiogram irregular-rhythm-notification skin-temperature-sensors",
    "list get": "food heart-rate-notification",
    "create update batchDelete": "moods symptoms",
    "list get reconcile create update batchDelete": "exercise height sleep",
    "list get reconcile r create update batchDelete": "body-fat hydration-log nutrition-log weight",
}.items() for name in names.split()}
BETA = {"heart-rate-notification", "mindfulness-session", "running-vertical-oscillation",
        "skin-temperature-sensors", "speed", "step-cadence", "stride-length"}
SHORT = {"calories-in-heart-rate-zone", "heart-rate", "active-minutes", "total-calories"}
SAMPLES = {"blood-glucose", "body-fat", "core-body-temperature", "heart-rate", "height",
           "heart-rate-variability", "oxygen-saturation", "respiratory-rate-sleep-summary",
           "run-vo2-max", "running-vertical-oscillation", "skin-temperature-sensors", "speed",
           "step-cadence", "stride-length", "vo2-max", "weight"}


def camel(name):
    return re.sub("-(.)", lambda m: m[1].upper(), name)


class StrictHealth:
    """Refuse any request Google's documentation says it would refuse."""

    def __init__(self):
        self.values, self.saved, self.requests, self.reply = {}, {}, [], None
        self.account = {}

    def __call__(self, request):
        self.requests.append(request)
        version, path = request.url.path.removeprefix("/").split("/", 1)
        body = json.loads(request.content) if request.content else None
        if "/dataTypes/" not in path:
            return self.user(request, path.removeprefix("users/me/"), body)
        kind, rest = path.split("/dataTypes/")[1].split("/", 1)
        assert version == ("v4beta" if kind in BETA else "v4")
        allowed = SUPPORTED[kind]
        name, _, method = rest.partition(":")
        if method in ("dailyRollUp", "rollUp"):
            assert "r" in allowed
            return self.rollup(kind, method, body)
        if request.method == "GET" and name == "dataPoints":
            assert (method or "list") in allowed
            if kind != "food":
                self.check_filter(kind, method, request.url.params)
            return self.page(kind, method, request)
        if request.method == "GET":
            assert "get" in allowed
            return httpx.Response(200, json=self.saved[path])
        if self.reply:
            return self.reply(request)
        if request.method == "PATCH":
            assert "update" in allowed and body["name"] == path and not request.url.params
            self.saved[path] = body
            return httpx.Response(200, json={"done": True})
        operation = method or "create"
        assert operation in allowed
        result = {"done": True}
        if operation == "create":
            result["response"] = {"name": f"users/123/dataTypes/{kind}/dataPoints/new", **body}
        return httpx.Response(200, json=result)

    @staticmethod
    def check_filter(kind, method, params):
        name = kind.replace("-", "_")
        if kind == "electrocardiogram":
            assert re.fullmatch(name + r'\.interval\.start_time >= "[-\d]{10}T[\d:]{8}Z"',
                                params["filter"])
            return
        field = ("date" if kind.startswith("daily-") else
                 "interval.civil_end_time" if kind == "sleep" else
                 "sample_time.civil_time" if kind in SAMPLES else "interval.civil_start_time")
        clock = "" if field == "date" else r"(T\d\d:\d\d:\d\d)?"
        when = rf'"(\d{{4}}-\d\d-\d\d{clock})"'
        field = re.escape(f"{name}.{field}")
        match = re.fullmatch(f"{field} >= {when} AND {field} < {when}", params["filter"])
        assert match, params["filter"]

    def page(self, kind, method, request):
        points = self.values.get(kind, [])
        key = "dataPointName" if method == "reconcile" else "name"
        start = int(request.url.params.get("pageToken", 0))
        body = {"dataPoints": [{key: f"{TYPES}{kind}/dataPoints/{start + n}", camel(kind): value}
                               for n, value in enumerate(points[start:start + 2])]}
        if start + 2 < len(points):
            body["nextPageToken"] = str(start + 2)
        return httpx.Response(200, json=body)

    def rollup(self, kind, method, body):
        value = self.values.get(kind)
        if method == "dailyRollUp":
            start, end = (date(**body["range"][k]["date"]) for k in ("start", "end"))
            when = {"civilStartTime": {"date": {"year": 2026, "month": 1, "day": 31}}}
            inside = start <= DAY < end
        else:
            start, end = (datetime.fromisoformat(body["range"][k])
                          for k in ("startTime", "endTime"))
            assert re.fullmatch(r"\d+s", body["windowSize"])
            when, inside = {"startTime": WHEN["startTime"]}, True
        assert timedelta() < end - start <= timedelta(days=14 if kind in SHORT else 90)
        points = [{**when, camel(kind): value}] if value and inside else []
        return httpx.Response(200, json={"rollupDataPoints": points})

    def user(self, request, resource, body):
        if request.method == "PATCH":
            assert resource in ("settings", "profile")
            assert request.url.params["updateMask"] == ",".join(body)
            if self.reply:
                return self.reply(request)
            return httpx.Response(200, json=body)
        reply = self.account.get(resource, {})
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    @property
    def changes(self):
        return [json.loads(r.content) for r in self.requests if r.method in ("POST", "PATCH")]


@pytest.fixture
def fake():
    return StrictHealth()


@pytest.fixture
async def client(fake):
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        yield HealthClient("token", http, backoff=0)


def time_out(request):
    raise httpx.ReadTimeout("slow", request=request)


# Metrics

async def test_every_daily_metric_follows_googles_rules(client, fake):
    names = [name for name, m in METRICS.items() if m.daily or m.total]
    result = await read_days(client, names, date(2025, 2, 1), DAY)
    assert len(result["days"]) == 365
    assert set(result["days_with_data"].values()) == {0}
    assert all(value is None for day in result["days"] for k, value in day.items() if k != "date")


async def test_every_timed_metric_follows_googles_rules(client, fake):
    for name, metric in METRICS.items():
        if metric.total:
            await read_timeline(client, name, NOON - timedelta(days=14), NOON, "hour")
        if metric.reading:
            await read_timeline(client, name, NOON - timedelta(days=14), NOON, "each_reading")


async def test_daily_values_and_units(client, fake):
    today = {"year": 2026, "month": 1, "day": 31}
    fake.values = {
        "distance": {"millimetersSum": "5250000"},
        "heart-rate": {"beatsPerMinuteAvg": 71.6, "beatsPerMinuteMin": 48,
                       "beatsPerMinuteMax": 150},
        "time-in-heart-rate-zone": {"timeInHeartRateZones": [
            {"heartRateZone": "PEAK", "duration": "90s"}]},
        "sedentary-period": {"durationSum": "36000s"},
        "daily-oxygen-saturation": [{"date": today, "averagePercentage": 96.44}]}
    result = await read_days(client, ["distance_km", "heart_rate", "heart_rate_zone_minutes",
                                      "sedentary_minutes", "oxygen_saturation_pct"],
                             DAY - timedelta(days=1), DAY)
    assert result["days"][0]["distance_km"] is None
    assert result["days"][1] == {
        "date": "2026-01-31", "distance_km": 5.25,
        "heart_rate": {"average": 72, "min": 48, "max": 150},
        "heart_rate_zone_minutes": {"peak": 1.5}, "sedentary_minutes": 600,
        "oxygen_saturation_pct": {"average": 96.4, "lower": None, "upper": None}}
    assert result["days_with_data"]["distance_km"] == 1


async def test_timeline_uses_the_users_clock(client, fake):
    fake.values = {"steps": {"countSum": "340"},
                   "swim-lengths-data": [
                       {"interval": WHEN, "swimStrokeType": "FREESTYLE", "strokeCount": "18"}]}
    hourly = await read_timeline(client, "steps", NOON, NOON + timedelta(hours=2), "hour")
    assert hourly["periods"] == [{"start": "2026-01-31T12:00:00-05:00", "value": 340}]
    assert fake.changes[0] == {"range": {"startTime": "2026-01-31T17:00:00Z",
                                         "endTime": "2026-01-31T19:00:00Z"}, "windowSize": "3600s"}
    lengths = await read_timeline(client, "swim_strokes", NOON, NOON + timedelta(hours=1),
                                  "each_reading")
    assert lengths["readings"] == [{
        "time": "2026-01-31T12:00:00-05:00", "end": "2026-01-31T12:30:00-05:00",
        "value": {"stroke": "FREESTYLE", "strokes": 18}}]
    assert '>= "2026-01-31T12:00:00"' in fake.requests[-1].url.params["filter"]


async def test_timeline_refuses_what_it_cannot_answer(client, fake):
    hour, day = timedelta(hours=1), timedelta(days=1)
    for args, message in (
            (("steps", NOON, NOON, "hour"), "after start"),
            (("steps", NOON, NOON + 15 * day, "hour"), "14 days"),
            (("steps", NOON, NOON + 2 * day, "minute"), "too many points"),
            (("steps", NOON, NOON + hour, "each_reading"), "no single readings"),
            (("vo2_max", NOON, NOON + hour, "hour"), "Use each_reading")):
        with pytest.raises(ToolError, match=message):
            await read_timeline(client, *args)
    assert fake.requests == []
    fake.values["heart-rate"] = [{"sampleTime": SAMPLE, "beatsPerMinute": "60"}] * 1502
    with pytest.raises(ToolError, match="more than 1500 readings"):
        await read_timeline(client, "heart_rate", NOON, NOON + day, "each_reading")


# Listing

async def test_every_kind_of_entry_can_be_listed(client, fake):
    for kind, details in KINDS.items():
        assert (await find_entries(client, kind, DAY, DAY))["entries"] == []
        if details.writable:
            await find_entries(client, kind, DAY, DAY, own=True)


async def test_alerts_and_ecgs(client, fake):
    fake.values = {
        "electrocardiogram": [
            {"interval": WHEN, "resultClassification": "NORMAL_SINUS_RHYTHM",
             "beatsPerMinuteAvg": "64", "waveformSamples": [1, 2, 3]},
            {"interval": WHEN | {"startTime": "2026-02-01T05:00:00Z"}}],
        "irregular-rhythm-notification": [
            {"interval": WHEN, "alertWindows": [{"positive": True}, {}]}],
        "heart-rate-notification": [
            {"interval": WHEN, "notificationType": "HIGH", "thresholdBeatsPerMinute": "120",
             "triggerValueBeatsPerMinute": "131"}],
        "mindfulness-session": [
            {"interval": WHEN, "heartRateSummary": {"averageBeatsPerMinute": "58"},
             "pauseIntervals": [{"startTime": "2026-01-31T17:10:00Z",
                                 "endTime": "2026-01-31T17:15:00Z"}]}]}
    noon = "2026-01-31T12:00:00-05:00"

    async def only(kind):
        entries = (await find_entries(client, kind, DAY, DAY))["entries"]
        assert len(entries) == 1
        return entries[0]
    # The second ECG falls on the next local day, and the raw trace is left out.
    assert await only("ecg") == {"time": noon, "result": "NORMAL_SINUS_RHYTHM", "average_bpm": 64}
    alert = await only("irregular_rhythm_alert")
    assert (alert["windows_checked"], alert["windows_irregular"]) == (2, 1)
    assert (await only("heart_rate_alert"))["bpm"] == 131
    session = await only("mindfulness")
    assert session["minutes"] == 25 and session["heart_rate"]["average"] == 58


async def test_workout_details_only_when_asked(client, fake):
    summary = {"averagePaceSecondsPerMeter": 0.33, "elevationGainMillimeters": 12000,
               "heartRateZoneDurations": {"peakTime": "120s"}, "steps": "900"}
    fake.values["exercise"] = [{
        "interval": WHEN, "exerciseType": "RUNNING", "metricsSummary": summary,
        "splitSummaries": [{"startTime": WHEN["startTime"], "splitType": "DISTANCE",
                            "activeDuration": "330s", "metricsSummary": summary}]}]
    plain = (await find_entries(client, "exercise", DAY, DAY))["entries"][0]
    assert "splits" not in plain
    full = (await find_entries(client, "exercise", DAY, DAY, details=True))["entries"][0]
    assert full["pace_seconds_per_km"] == 330 and full["elevation_gain_m"] == 12
    assert full["heart_rate_zone_minutes"] == {"peak": 2}
    assert full["splits"][0]["minutes"] == 5.5
    assert full["splits"][0]["time"] == "2026-01-31T12:00:00-05:00"


# Editing

def store(fake, kind, log):
    name = f"{TYPES}{kind}/dataPoints/a1"
    fake.saved[name] = {"name": name, "dataSource": {"platform": "GOOGLE_WEB_API"},
                        camel(kind): log}
    return name


async def test_edits_keep_what_was_not_changed(client, fake):
    name = store(fake, "weight", {
        "sampleTime": SAMPLE | {"civilTime": {"date": {}}}, "weightGrams": 80000, "notes": "am"})
    assert (await change_entry(client, name, {"weight_kg": 79.5, "time": None}))[
        "status"] == "updated"
    assert fake.changes == [{"name": name, "weight": {
        "sampleTime": SAMPLE, "weightGrams": 79500, "notes": "am"}}]


async def test_edit_water_time_and_height(client, fake):
    end = WHEN | {"endTime": "2026-01-31T17:00:01Z"}
    water = store(fake, "hydration-log", {"interval": end, "amountConsumed": {"milliliters": 250}})
    await change_entry(client, water, {"time": NOON - timedelta(hours=2)})
    sent = fake.changes[0]["hydrationLog"]
    assert sent["interval"]["startTime"] == "2026-01-31T15:00:00Z"
    assert sent["interval"]["endTime"] == "2026-01-31T15:00:01Z"
    assert sent["amountConsumed"] == {"milliliters": 250}
    height = store(fake, "height", {"sampleTime": SAMPLE, "heightMillimeters": "1800"})
    await change_entry(client, height, {"height_cm": 181})
    assert fake.changes[1]["height"]["heightMillimeters"] == "1810"


async def test_edit_exercise(client, fake):
    name = store(fake, "exercise", {
        "interval": WHEN, "exerciseType": "WALKING", "displayName": "Walking",
        "activeDuration": "1800s", "updateTime": "x",
        "metricsSummary": {"caloriesKcal": 150, "averagePaceSecondsPerMeter": 1}})
    await change_entry(client, name, {"exercise_type": "TRAIL_RUN", "minutes": 45})
    sent = fake.changes[0]["exercise"]
    assert sent["displayName"] == "Trail run" and sent["activeDuration"] == "2700s"
    assert sent["interval"]["startTime"] == WHEN["startTime"]
    assert sent["interval"]["endTime"] == "2026-01-31T17:45:00Z"
    assert sent["metricsSummary"] == {"caloriesKcal": 150} and "updateTime" not in sent


async def test_edit_sleep_moves_one_end(client, fake):
    name = store(fake, "sleep", {"interval": WHEN, "type": "CLASSIC", "stages": [],
                                 "summary": {"minutesAsleep": "30"}, "metadata": {"nap": True}})
    await change_entry(client, name, {"time": NOON - timedelta(hours=1)})
    sent = fake.changes[0]["sleep"]
    assert sent["interval"]["startTime"] == "2026-01-31T16:00:00Z"
    assert sent["interval"]["endTime"] == WHEN["endTime"]
    assert sent["stages"] == [sent["interval"] | {"type": "ASLEEP"}]
    assert "summary" not in sent
    with pytest.raises(ToolError, match="24 hours"):
        await change_entry(client, name, {"woke_at": NOON - timedelta(hours=3)})


async def test_only_foods_from_search_can_be_edited(client, fake):
    log = {"interval": WHEN, "foodDisplayName": "Apple", "energy": {"kcal": 95}}
    name = store(fake, "nutrition-log", log)
    with pytest.raises(ToolError, match="Delete the entry"):
        await change_entry(client, name, {"servings": 2})
    assert fake.changes == []
    store(fake, "nutrition-log", log | {
        "food": "users/1/dataTypes/food/dataPoints/9",
        "serving": {"amount": 1, "foodMeasurementUnit": "u",
                    "foodMeasurementUnitDisplayName": "x"}})
    await change_entry(client, name, {"servings": 2})
    # Stale nutrition is left out so Google works it out again.
    assert fake.changes[0]["nutritionLog"] == {
        "interval": WHEN, "food": "users/1/dataTypes/food/dataPoints/9",
        "serving": {"amount": 2, "foodMeasurementUnit": "u"}}


async def test_bad_edits_change_nothing(client, fake):
    name = store(fake, "weight", {"sampleTime": SAMPLE, "weightGrams": 80000})
    future = datetime.now(timezone.utc) + timedelta(days=1)
    for entry, changes, message in (
            (name, {}, "at least one"), (name, {"amount_ml": 5}, "has no amount_ml"),
            (name, {"time": future}, "in the future"),
            (TYPES + "steps/dataPoints/1", {"weight_kg": 5}, "Not an entry ID"),
            (TYPES + "moods/dataPoints/1", {"notes": "x"}, "cannot be edited")):
        with pytest.raises(ToolError, match=message):
            await change_entry(client, entry, changes)
    assert fake.changes == []
    fake.reply = time_out
    assert (await change_entry(client, name, {"weight_kg": 70}))["status"] == "unconfirmed"
    fake.reply = lambda r: httpx.Response(403, json={"error": {"message": "not yours"}})
    with pytest.raises(HealthError, match="not yours"):
        await change_entry(client, name, {"weight_kg": 70})


# Foods

UNIT = TYPES + "food-measurement-unit/dataPoints/"


async def test_search_reads_every_page(client, fake):
    serving = {"foodMeasurementUnit": UNIT + "1", "foodMeasurementUnitDisplayName": "cup",
               "amount": 1}
    fake.values["food"] = [
        {"displayName": "Greek Yogurt, Honey", "defaultServing": serving},
        {"displayName": "Bread", "defaultServing": serving},
        {"displayName": "Yogurt", "brand": "Greek Co", "energyAvg": {"kcal": 130.4},
         "defaultServing": serving, "servings": [serving, serving | {
             "foodMeasurementUnit": UNIT + "2", "foodMeasurementUnitDisplayName": "gram"}],
         "nutrients": [{"nutrient": "SODIUM", "quantity": {"grams": 0.06}}]}]
    result = await foods.search(client, "greek YOGURT")
    assert [f["name"] for f in result["foods"]] == ["Yogurt", "Greek Yogurt, Honey"]
    best = result["foods"][0]
    assert best["per_serving"]["calories"] == 130 and best["per_serving"]["sodium_mg"] == 60
    assert [s["unit"] for s in best["other_servings"]] == ["gram"]
    assert result["searched_whole_list"] is True
    assert (await foods.search(client, "pizza"))["foods"] == []


async def test_search_admits_when_it_stopped_early(client, fake, monkeypatch):
    monkeypatch.setattr(foods, "MAX_PAGES", 1)
    fake.values["food"] = [{"displayName": "Apple"}] * 3
    assert (await foods.search(client, "apple"))["searched_whole_list"] is False


async def test_found_food_is_logged_once(client, fake):
    food = TYPES + "food/dataPoints/9"

    async def log():
        return await save_found_food(client, food, UNIT + "1", 1.5, "LUNCH", NOON)
    assert (await log())["status"] == "logged"
    sent = fake.changes[0]["nutritionLog"]
    assert sent["food"] == food
    assert sent["serving"] == {"amount": 1.5, "foodMeasurementUnit": UNIT + "1"}
    fake.values["nutrition-log"] = [sent | {"food": "users/123/dataTypes/food/dataPoints/9"}]
    assert (await log())["status"] == "already_logged"


# Moods, symptoms and height

async def test_feelings_return_an_id_that_can_be_deleted(client, fake):
    result = await save_feeling(client, "mood", NOON, {"moods": ["CALM"]})
    assert result["status"] == "logged"
    assert fake.changes[0] == {"moods": {"sampleTime": SAMPLE, "moods": ["CALM"]}}
    assert (await remove_entries(client, [result["id"]]))["entries"][0]["status"] == "deleted"
    fake.reply = time_out
    before = len(fake.requests)
    assert (await save_feeling(client, "symptoms", NOON, {"symptoms": ["COUGH"]}))[
        "status"] == "unconfirmed"
    assert len(fake.requests) == before + 1


async def test_height(client, fake):
    result = await save_measurement(client, NOON, None, None, 180.5)
    assert result["height"]["status"] == "logged"
    assert fake.changes[0]["height"]["heightMillimeters"] == "1805"


# Account

async def test_profile_and_settings(client, fake):
    fake.account = {
        "profile": {"name": "users/123/profile", "age": 40,
                    "autoWalkingStrideLengthMm": 755},
        "settings": {"timeZone": "America/New_York", "distanceUnit": "DISTANCE_UNIT_MILES"},
        "irnProfile": httpx.Response(404, json={"error": {"message": "none"}})}
    result = await account.read(client)
    assert "123" not in json.dumps(result)
    assert result["age"] == 40 and result["time_zone"] == "America/New_York"
    assert result["units"]["distance"] == "MILES" and result["units"]["weight"] is None
    assert result["stride_length_cm"]["walking_automatic"] == 75.5
    assert "none" in result["irregular_rhythm_checks"]["unavailable"]
    fake.account["profile"] = httpx.Response(403, json={"error": {"message": "no"}})
    with pytest.raises(HealthError):
        await account.read(client)


async def test_settings_change_only_what_was_given(client, fake):
    result = await account.change(client, {"weight": "POUNDS", "swim": None}, 76.2, None)
    assert result == {"units": {"status": "updated"}, "stride_length": {"status": "updated"}}
    assert fake.changes == [{"weightUnit": "WEIGHT_UNIT_POUNDS"},
                            {"userConfiguredWalkingStrideLengthMm": 762}]
    with pytest.raises(ToolError, match="at least one"):
        await account.change(client, {"weight": None}, None, None)
    fake.reply = time_out
    assert (await account.change(client, {"weight": "STONE"}, None, None))[
        "units"]["status"] == "unconfirmed"


async def test_devices_hide_the_hardware_address(client, fake):
    fake.account["pairedDevices"] = {"pairedDevices": [
        {"deviceVersion": "Charge 6", "batteryLevel": 80, "macAddress": "AA:BB"}]}
    result = await account.devices(client)
    assert result["devices"][0]["battery_pct"] == 80 and "AA:BB" not in json.dumps(result)
