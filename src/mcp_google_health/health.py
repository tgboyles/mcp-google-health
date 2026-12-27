"""Client for the parts of the Google Health API this server uses."""
import asyncio
from datetime import date, datetime, timedelta, timezone

import httpx

API = "https://health.googleapis.com/v4/"
SELF_SOURCES = "users/me/dataSourceFamilies/self-sources"
ENTRY_TYPES = {"meal": "nutrition-log", "water": "hydration-log"}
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

    async def _own_points(self, data_type, filter):
        """Return the entries this app added that match a filter."""
        params = {"filter": filter, "dataSourceFamily": SELF_SOURCES}
        points = []
        while True:
            page = await self._read(
                "GET", f"users/me/dataTypes/{data_type}/dataPoints", params=params)
            points += page.get("dataPoints", [])
            if not page.get("nextPageToken"):
                return points
            params["pageToken"] = page["nextPageToken"]

    async def _own_points_on(self, data_type, start: date, end: date):
        # Meals and water can only be filtered by local time. The API rejects start_time.
        field = data_type.replace("-", "_") + ".interval.civil_start_time"
        return await self._own_points(
            data_type, f'{field} >= "{start}" AND {field} < "{end + timedelta(days=1)}"')

    async def _own_logs_at(self, data_type, key, moment: datetime):
        """Return this app's entries at exactly this moment, whatever their UTC offset."""
        day = timedelta(days=1)
        points = await self._own_points_on(data_type, moment.date() - day, moment.date() + day)
        logs = [point[key] for point in points if key in point]
        return [log for log in logs
                if datetime.fromisoformat(log["interval"]["startTime"]) == moment]

    async def own_meal_names(self, eaten_at: datetime):
        """Return the names of foods this app already logged at exactly this time."""
        logs = await self._own_logs_at("nutrition-log", "nutritionLog", eaten_at)
        return {log.get("foodDisplayName") for log in logs}

    async def own_water_amounts(self, drunk_at: datetime):
        """Return the amounts in mL this app already logged at exactly this time."""
        logs = await self._own_logs_at("hydration-log", "hydrationLog", drunk_at)
        return {log.get("amountConsumed", {}).get("milliliters") for log in logs}

    async def own_entries(self, kind, start: date, end: date):
        """Return entries this app added from start through end, in the user's local time."""
        return await self._own_points_on(ENTRY_TYPES[kind], start, end)

    async def create_meal(self, name, meal_type, eaten_at: datetime, nutrition):
        """Log one food."""
        await self._create("nutrition-log", "nutritionLog", eaten_at, {
            "foodDisplayName": name, "mealType": meal_type, **nutrition})

    async def create_water(self, amount_ml, drunk_at: datetime):
        await self._create("hydration-log", "hydrationLog", drunk_at, {
            "amountConsumed": {"milliliters": amount_ml}})

    async def _create(self, data_type, field, moment: datetime, values):
        """Add one entry.

        Sent once only. The API ignores client IDs, so repeating a request that
        timed out could log the entry twice.
        """
        offset = f"{int(moment.utcoffset().total_seconds())}s"
        interval = {"startTime": _utc(moment), "startUtcOffset": offset,
                    "endTime": _utc(moment + timedelta(seconds=1)), "endUtcOffset": offset}
        await self._write(f"users/me/dataTypes/{data_type}/dataPoints",
                          {field: {"interval": interval, **values}})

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
