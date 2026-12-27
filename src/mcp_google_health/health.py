"""Client for the parts of the Google Health API this server uses."""
import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx

API = "https://health.googleapis.com/v4/"
SELF_SOURCES = "users/me/dataSourceFamilies/self-sources"
READ_ATTEMPTS = 3
RETRY_STATUSES = {429, 503, 504}


def _camel(data_type):
    first, *rest = data_type.split("-")
    return first + "".join(part.title() for part in rest)


@dataclass(frozen=True)
class Kind:
    """A type of entry, and the only time field the API lets us filter it by."""
    data_type: str
    time_field: str
    writable: bool = True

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


def _utc(moment: datetime):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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

    async def daily_rollup(self, data_type, start: date, end: date):
        """Return {date: value} for each recorded day from start through end."""
        body = {"range": {"start": _civil(start), "end": _civil(end + timedelta(days=1))},
                "windowSizeDays": 1}
        field = _camel(data_type)
        days = {}
        while True:
            page = await self._read(
                "POST", f"users/me/dataTypes/{data_type}/dataPoints:dailyRollUp", json=body)
            for point in page.get("rollupDataPoints", []):
                if field in point:
                    day = date(**point["civilStartTime"]["date"])
                    days[day] = point[field]
            if not page.get("nextPageToken"):
                return days
            body["pageToken"] = page["nextPageToken"]

    async def entries(self, kind, start: date, end: date, own=False):
        """Return (id, entry) pairs from start through end, in the user's local time.

        Entries from every source are merged so overlapping records count once. With
        own=True, return only what this app added.
        """
        kind = KINDS[kind]
        field = f"{kind.data_type.replace('-', '_')}.{kind.time_field}"
        params = {"filter": f'{field} >= "{start}" AND {field} < "{end + timedelta(days=1)}"'}
        path = f"users/me/dataTypes/{kind.data_type}/dataPoints"
        if own:
            params["dataSourceFamily"] = SELF_SOURCES
        # Plain listing cannot filter sleep by source.
        if not own or kind.data_type == "sleep":
            path += ":reconcile"
        found = []
        while True:
            page = await self._read("GET", path, params=params)
            found += [(point.get("name") or point.get("dataPointName"), point[kind.key])
                      for point in page.get("dataPoints", []) if kind.key in point]
            if not page.get("nextPageToken"):
                return found
            params["pageToken"] = page["nextPageToken"]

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
        """Add one entry.

        Sent once only. The API ignores client IDs, so repeating a request that
        timed out could log the entry twice.
        """
        kind = KINDS[kind]
        if kind.time_field.startswith("sample_time"):
            when = {"sampleTime": {"physicalTime": _utc(start), "utcOffset": _offset(start)}}
        else:
            end = end or start + timedelta(seconds=1)
            when = {"interval": {"startTime": _utc(start), "startUtcOffset": _offset(start),
                                 "endTime": _utc(end), "endUtcOffset": _offset(end)}}
        await self._write(f"users/me/dataTypes/{kind.data_type}/dataPoints",
                          {kind.key: {**when, **values}})

    async def delete(self, data_type, names):
        """Permanently delete entries of one type by resource name."""
        await self._write(f"users/me/dataTypes/{data_type}/dataPoints:batchDelete",
                          {"names": names})

    async def _write(self, path, body):
        """Send a change once and raise unless Google confirms it."""
        try:
            response = await self._http.post(API + path, headers=self._headers, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise HealthError("Could not reach Google Health.") from None
        except httpx.TransportError:
            raise UncertainWrite("Google Health did not confirm the change.") from None
        if response.status_code >= 500:
            raise UncertainWrite(_message(response))
        if not response.is_success:
            raise HealthError(_message(response))
        operation = response.json()
        if operation.get("error"):
            raise HealthError(
                f"Google Health rejected the change: {operation['error'].get('message')}")
        if not operation.get("done"):
            raise UncertainWrite("Google Health has not finished saving the change.")
