"""Client for the parts of the Google Health API this server uses."""
import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx

API = "https://health.googleapis.com/"
SELF_SOURCES = "users/me/dataSourceFamilies/self-sources"
READ_ATTEMPTS = 3
RETRY_STATUSES = {429, 503, 504}
FOOD_PAGE = 1000

# Fields Google fills in. They are left out when an entry is sent back.
OUTPUT_ONLY = {"civilStartTime", "civilEndTime", "civilTime", "createTime", "updateTime",
               "summary", "shortAwakenings", "stagesStatus", "nap", "mainSleep", "processed",
               "manuallyEdited", "foodMeasurementUnitDisplayName"}


def _camel(data_type):
    first, *rest = data_type.split("-")
    return first + "".join(part.title() for part in rest)


@dataclass(frozen=True)
class Kind:
    """A type of entry, and the only time field the API lets us filter it by."""
    data_type: str
    time_field: str
    writable: bool = True
    merged: bool = True
    beta: bool = False

    @property
    def key(self):
        return _camel(self.data_type)


KINDS = {
    "meal": Kind("nutrition-log", "interval.civil_start_time"),
    "water": Kind("hydration-log", "interval.civil_start_time"),
    "exercise": Kind("exercise", "interval.civil_start_time"),
    "sleep": Kind("sleep", "interval.civil_end_time"),
    "weight": Kind("weight", "sample_time.civil_time"),
    "body_fat": Kind("body-fat", "sample_time.civil_time"),
    "resting_heart_rate": Kind("daily-resting-heart-rate", "date", writable=False),
    "height": Kind("height", "sample_time.civil_time"),
    "blood_glucose": Kind("blood-glucose", "sample_time.civil_time", writable=False),
    "core_temperature": Kind("core-body-temperature", "sample_time.civil_time", writable=False),
    "mindfulness": Kind("mindfulness-session", "interval.civil_start_time", writable=False,
                        beta=True),
    "heart_rate_alert": Kind("heart-rate-notification", "interval.civil_start_time",
                             writable=False, merged=False, beta=True),
    "irregular_rhythm_alert": Kind("irregular-rhythm-notification", "interval.civil_start_time",
                                   writable=False, merged=False),
    "ecg": Kind("electrocardiogram", "interval.start_time", writable=False, merged=False),
}
# Google lets apps add and delete these but never read them back.
WRITE_ONLY = {
    "mood": Kind("moods", "sample_time.civil_time"),
    "symptoms": Kind("symptoms", "sample_time.civil_time"),
}


class HealthError(Exception):
    """A request failed. The message is safe to show to the user."""


class UncertainWrite(HealthError):
    """A write may or may not have been saved."""


def _message(response):
    try:
        error = response.json()["error"]
        reasons = {d.get("reason") for d in error.get("details", [])}
        if "ACCOUNT_NOT_LINKED" in reasons:
            return ("This Google account is not linked to Google Health. "
                    "Set it up in the Google Health app first.")
        return f"Google Health returned {response.status_code}: {error['message']}"
    except (ValueError, KeyError, TypeError, AttributeError):
        return f"Google Health returned {response.status_code}."


def _civil(day: date):
    return {"date": {"year": day.year, "month": day.month, "day": day.day},
            "time": {"hours": 0, "minutes": 0, "seconds": 0, "nanos": 0}}


def _offset(moment: datetime):
    return f"{int(moment.utcoffset().total_seconds())}s"


def _local(moment, offset):
    zone = timezone(timedelta(seconds=float((offset or "0s").rstrip("s"))))
    return datetime.fromisoformat(moment).astimezone(zone)


def start_of(log):
    """Return when an entry started or was measured, in the user's local time."""
    if "sampleTime" in log:
        return _local(log["sampleTime"]["physicalTime"], log["sampleTime"].get("utcOffset"))
    return _local(log["interval"]["startTime"], log["interval"].get("startUtcOffset"))


def end_of(log):
    return _local(log["interval"]["endTime"], log["interval"].get("endUtcOffset"))


def day_of(value):
    """Return the date of a value Google calculates once a day."""
    return date(value["date"]["year"], value["date"]["month"], value["date"]["day"])


def _utc(moment: datetime):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sample(moment: datetime):
    return {"sampleTime": {"physicalTime": _utc(moment), "utcOffset": _offset(moment)}}


def interval(start: datetime, end: datetime):
    return {"interval": {"startTime": _utc(start), "startUtcOffset": _offset(start),
                         "endTime": _utc(end), "endUtcOffset": _offset(end)}}


def _points(data_type, beta=False):
    return f"{'v4beta' if beta else 'v4'}/users/me/dataTypes/{data_type}/dataPoints"


def _without_output(value):
    if isinstance(value, dict):
        return {k: _without_output(v) for k, v in value.items() if k not in OUTPUT_ONLY}
    if isinstance(value, list):
        return [_without_output(item) for item in value]
    return value


def _literal(moment):
    """Write a date, local time, or exact time the way Google's filters expect."""
    if not isinstance(moment, datetime):
        return moment.isoformat()
    return _utc(moment) if moment.tzinfo else moment.strftime("%Y-%m-%dT%H:%M:%S")


class HealthClient:
    def __init__(self, token, http: httpx.AsyncClient, backoff=0.5):
        self._headers = {"Authorization": f"Bearer {token}"}
        self._http = http
        self._backoff = backoff

    async def _read(self, method, path, **kwargs):
        """Send a request that is safe to repeat, retrying brief failures."""
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                response = await self._http.request(
                    method, API + path, headers=self._headers, **kwargs)
            except httpx.TransportError:
                if attempt == READ_ATTEMPTS:
                    raise HealthError("Could not reach Google Health.") from None
            else:
                if response.is_success:
                    return response.json()
                if response.status_code not in RETRY_STATUSES or attempt == READ_ATTEMPTS:
                    raise HealthError(_message(response))
            await asyncio.sleep(self._backoff * 2 ** (attempt - 1))

    async def daily_rollup(self, data_type, start: date, end: date, beta=False):
        """Return {date: value} for each recorded day from start through end."""
        body = {"range": {"start": _civil(start), "end": _civil(end + timedelta(days=1))},
                "windowSizeDays": 1}
        field = _camel(data_type)
        days = {}
        while True:
            page = await self._read(
                "POST", _points(data_type, beta) + ":dailyRollUp", json=body)
            for point in page.get("rollupDataPoints", []):
                if field in point:
                    day = date(**point["civilStartTime"]["date"])
                    days[day] = point[field]
            if not page.get("nextPageToken"):
                return days
            body["pageToken"] = page["nextPageToken"]

    async def rollup(self, data_type, start: datetime, end: datetime, seconds, beta=False):
        """Return (start, value) for each period of this many seconds that has data."""
        body = {"range": {"startTime": _utc(start), "endTime": _utc(end)},
                "windowSize": f"{seconds}s"}
        field = _camel(data_type)
        found = []
        while True:
            page = await self._read("POST", _points(data_type, beta) + ":rollUp", json=body)
            found += [(datetime.fromisoformat(point["startTime"]), point[field])
                      for point in page.get("rollupDataPoints", []) if field in point]
            if not page.get("nextPageToken"):
                return found
            body["pageToken"] = page["nextPageToken"]

    async def points(self, data_type, time_field, start, end=None, *, own=False, merged=True,
                     beta=False, limit=None):
        """Return (id, value) pairs from start until just before end.

        Stop early once there are more than `limit`.
        """
        field, key = f"{data_type.replace('-', '_')}.{time_field}", _camel(data_type)
        condition = f'{field} >= "{_literal(start)}"'
        if end is not None:
            condition += f' AND {field} < "{_literal(end)}"'
        params = {"filter": condition}
        if own:
            params["dataSourceFamily"] = SELF_SOURCES
        path = _points(data_type, beta) + (":reconcile" if merged else "")
        found = []
        while True:
            page = await self._read("GET", path, params=params)
            found += [(point.get("name") or point.get("dataPointName"), point[key])
                      for point in page.get("dataPoints", []) if key in point]
            if not page.get("nextPageToken") or (limit is not None and len(found) > limit):
                return found
            params["pageToken"] = page["nextPageToken"]

    async def entries(self, kind, start: date, end: date, own=False):
        """Return (id, entry) pairs from start through end, in the user's local time.

        Entries from every source are merged so overlapping records count once. With
        own=True, return only what this app added.
        """
        kind = KINDS[kind]
        if kind.data_type == "electrocardiogram":
            return await self._ecgs(kind, start, end)
        # Plain listing cannot filter sleep by source.
        merged = kind.merged and (not own or kind.data_type == "sleep")
        return await self.points(kind.data_type, kind.time_field, start, end + timedelta(days=1),
                                 own=own, merged=merged, beta=kind.beta)

    async def _ecgs(self, kind, start, end):
        # Google filters these only by a UTC start, so begin early and trim to local days.
        early = datetime(start.year, start.month, start.day, tzinfo=timezone.utc)
        found = await self.points(kind.data_type, kind.time_field, early - timedelta(days=1),
                                  merged=False)
        return [(name, log) for name, log in found if start <= start_of(log).date() <= end]

    async def own_logs_at(self, kind, moment: datetime):
        """Return this app's entries that start at exactly this moment, in any UTC offset."""
        day = timedelta(days=1)
        found = await self.entries(kind, moment.date() - day, moment.date() + day, own=True)
        return [log for _, log in found if start_of(log) == moment]

    async def own_meal_names(self, eaten_at: datetime):
        """Return the names of foods this app already logged at exactly this time."""
        return {log.get("foodDisplayName") for log in await self.own_logs_at("meal", eaten_at)}

    async def create_meal(self, name, meal_type, eaten_at: datetime, nutrition):
        """Log one food."""
        await self.create("meal", eaten_at, {
            "foodDisplayName": name, "mealType": meal_type, **nutrition})

    async def create(self, kind, start: datetime, values, end: datetime | None = None):
        """Add one entry and return its ID, if Google gives one.

        Sent once only. The API ignores client IDs, so repeating a request that
        timed out could log the entry twice.
        """
        kind = (KINDS | WRITE_ONLY)[kind]
        when = (sample(start) if kind.time_field.startswith("sample_time")
                else interval(start, end or start + timedelta(seconds=1)))
        saved = await self._write("POST", _points(kind.data_type), {kind.key: {**when, **values}})
        return saved.get("name")

    async def entry(self, kind, name):
        """Return one entry by ID, without the fields Google fills in."""
        point = await self._read("GET", f"v4/{name}")
        return _without_output(point[KINDS[kind].key])

    async def replace(self, kind, name, log):
        """Overwrite one entry this app added."""
        await self._write("PATCH", f"v4/{name}", {"name": name, KINDS[kind].key: log})

    async def delete(self, data_type, names):
        """Permanently delete entries of one type by resource name."""
        await self._write("POST", _points(data_type) + ":batchDelete", {"names": names})

    async def foods(self, max_pages):
        """Yield pages of (id, food) from Google's food list, then None if it was cut short."""
        params = {"pageSize": FOOD_PAGE}
        for _ in range(max_pages):
            page = await self._read("GET", _points("food"), params=params)
            yield [(point["name"], point["food"])
                   for point in page.get("dataPoints", []) if "food" in point]
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]
        yield None

    async def about_user(self, resource):
        """Return the user's profile, settings, or irregular rhythm profile."""
        return await self._read("GET", f"v4/users/me/{resource}")

    async def change_user(self, resource, values):
        """Change only the given fields of the user's profile or settings."""
        await self._write("PATCH", f"v4/users/me/{resource}", values,
                          params={"updateMask": ",".join(values)}, operation=False)

    async def devices(self):
        params, found = {"pageSize": 100}, []
        while True:
            page = await self._read("GET", "v4/users/me/pairedDevices", params=params)
            found += page.get("pairedDevices", [])
            if not page.get("nextPageToken"):
                return found
            params["pageToken"] = page["nextPageToken"]

    async def _write(self, method, path, body, params=None, operation=True):
        """Send a change once, raise unless Google confirms it, and return the result."""
        try:
            response = await self._http.request(
                method, API + path, headers=self._headers, json=body, params=params)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise HealthError("Could not reach Google Health.") from None
        except httpx.TransportError:
            raise UncertainWrite("Google Health did not confirm the change.") from None
        if response.status_code >= 500:
            raise UncertainWrite(_message(response))
        if not response.is_success:
            raise HealthError(_message(response))
        result = response.json()
        if not operation:
            return result
        if result.get("error"):
            raise HealthError(
                f"Google Health rejected the change: {result['error'].get('message')}")
        if not result.get("done"):
            raise UncertainWrite("Google Health has not finished saving the change.")
        return result.get("response") or {}
