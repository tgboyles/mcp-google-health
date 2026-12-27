"""Client for the parts of the Google Health API this server uses."""
import asyncio
from datetime import date, datetime, timedelta, timezone

import httpx

API = "https://health.googleapis.com/v4/"
SELF_SOURCES = "users/me/dataSourceFamilies/self-sources"
READ_ATTEMPTS = 3
RETRY_STATUSES = {429, 503, 504}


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
        field = data_type.split("-")[0] + "".join(
            part.title() for part in data_type.split("-")[1:])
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

    async def own_meal_names(self, eaten_at: datetime):
        """Return the names of foods this app already logged at exactly this time."""
        params = {
            "filter": f'nutrition_log.interval.start_time >= "{_utc(eaten_at)}" AND '
                      f'nutrition_log.interval.start_time < '
                      f'"{_utc(eaten_at + timedelta(seconds=1))}"',
            "dataSourceFamily": SELF_SOURCES,
        }
        names = set()
        while True:
            page = await self._read(
                "GET", "users/me/dataTypes/nutrition-log/dataPoints", params=params)
            for point in page.get("dataPoints", []):
                names.add(point.get("nutritionLog", {}).get("foodDisplayName"))
            if not page.get("nextPageToken"):
                return names
            params["pageToken"] = page["nextPageToken"]

    async def create_meal(self, name, meal_type, eaten_at: datetime, nutrition):
        """Log one food.

        Sent once only. The API ignores client IDs, so repeating a request that
        timed out could log the food twice.
        """
        offset = f"{int(eaten_at.utcoffset().total_seconds())}s"
        log = {
            "interval": {
                "startTime": _utc(eaten_at), "startUtcOffset": offset,
                "endTime": _utc(eaten_at + timedelta(seconds=1)), "endUtcOffset": offset},
            "foodDisplayName": name,
            "mealType": meal_type,
            **nutrition,
        }
        try:
            response = await self._http.post(
                API + "users/me/dataTypes/nutrition-log/dataPoints",
                headers=self._headers, json={"nutritionLog": log})
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise HealthError("Could not reach Google Health.") from None
        except httpx.TransportError:
            raise UncertainWrite("Google Health did not confirm the entry.") from None
        if response.status_code >= 500:
            raise UncertainWrite(_message(response))
        if not response.is_success:
            raise HealthError(_message(response))
        operation = response.json()
        if operation.get("error"):
            raise HealthError(
                f"Google Health rejected the entry: {operation['error'].get('message')}")
        if not operation.get("done"):
            raise UncertainWrite("Google Health has not finished saving the entry.")
