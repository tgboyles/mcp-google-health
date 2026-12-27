"""The MCP server and its tools."""
import asyncio
import logging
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

from .auth import build_auth
from .config import Config, ConfigError
from .health import HealthClient, HealthError, UncertainWrite

MAX_DAYS = 366
CHUNK_DAYS = 90
CLOCK_SKEW = timedelta(minutes=5)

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


async def save_meal(client, foods, meal_type, eaten_at):
    eaten_at = eaten_at.replace(microsecond=0)
    now = datetime.now(timezone.utc)
    if eaten_at > now + CLOCK_SKEW:
        raise ToolError(f"eaten_at is in the future. The current time is {now:%Y-%m-%dT%H:%MZ}.")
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


def _rounded(value, digits=1):
    return None if value is None else round(float(value), digits)


async def summarize_days(client, start_date, end_date):
    if end_date < start_date:
        raise ToolError("end_date is before start_date.")
    if (end_date - start_date).days >= MAX_DAYS:
        raise ToolError(f"Request at most {MAX_DAYS} days at a time.")

    async def fetch(data_type):
        days, start = {}, start_date
        while start <= end_date:
            end = min(start + timedelta(days=CHUNK_DAYS - 1), end_date)
            days.update(await client.daily_rollup(data_type, start, end))
            start = end + timedelta(days=1)
        return days

    steps, food, weight = await asyncio.gather(
        fetch("steps"), fetch("nutrition-log"), fetch("weight"))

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
            "steps": None if count is None else int(count),
            "weight_kg": None if grams is None else _rounded(grams / 1000, 2),
        })
    return {
        "days": rows,
        "days_with_data": {key: sum(row[key] is not None for row in rows)
                           for key in ("calories", "steps", "weight_kg")},
    }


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
        Entries cannot be edited, so ask first if a portion is unclear enough to change the
        result much. To retry, repeat the same names and eaten_at so nothing is logged twice.
        Report any food whose status is failed or unconfirmed.
        """
        try:
            return await save_meal(client(), foods, meal_type, eaten_at)
        except HealthError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(annotations=ToolAnnotations(
        title="Get daily summary", readOnlyHint=True, openWorldHint=False))
    async def get_daily_summary(
        start_date: Annotated[date, Field(description="First day, in the user's local time")],
        end_date: Annotated[date, Field(description="Last day, included")],
    ) -> dict:
        """Get calories, protein, carbs, fat, steps and average weight for each day.

        Covers up to 366 days. Null means nothing was recorded, not zero.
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
