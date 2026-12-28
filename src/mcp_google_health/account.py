"""The user's profile, settings and devices."""
import asyncio
from typing import Literal

from fastmcp.exceptions import ToolError

from .health import HealthError, UncertainWrite

# The settings Google lets apps change, and its names for each choice.
UNITS = {
    "distance": ("distanceUnit", "DISTANCE_UNIT_", ("MILES", "KILOMETERS")),
    "weight": ("weightUnit", "WEIGHT_UNIT_", ("POUNDS", "STONE", "KILOGRAMS")),
    "height": ("heightUnit", "HEIGHT_UNIT_", ("INCHES", "CENTIMETERS")),
    "water": ("waterUnit", "WATER_UNIT_", ("ML", "FL_OZ", "CUP")),
    "glucose": ("glucoseUnit", "GLUCOSE_UNIT_", ("MG_DL", "MMOL_L")),
    "temperature": ("temperatureUnit", "TEMPERATURE_UNIT_", ("CELSIUS", "FAHRENHEIT")),
    "swim": ("swimUnit", "SWIM_UNIT_", ("METERS", "YARDS")),
}
DistanceUnit, WeightUnit, HeightUnit, WaterUnit, GlucoseUnit, TemperatureUnit, SwimUnit = (
    Literal[choices] for _, _, choices in UNITS.values())


def _cm(millimeters):
    return None if millimeters is None else round(millimeters / 10, 1)


def _date(value):
    return f"{value['year']:04}-{value['month']:02}-{value['day']:02}" if value else None


async def read(client):
    profile, settings, rhythm = await asyncio.gather(
        client.about_user("profile"), client.about_user("settings"),
        client.about_user("irnProfile"), return_exceptions=True)
    for result in (profile, settings):
        if isinstance(result, BaseException):
            raise result
    if isinstance(rhythm, HealthError):
        # Not offered in every country or on every device.
        checks = {"unavailable": str(rhythm)}
    elif isinstance(rhythm, BaseException):
        raise rhythm
    else:
        checks = {"set_up": rhythm.get("onboardingStatus", False),
                  "turned_on": rhythm.get("enrollmentStatus", False),
                  "last_data_checked": rhythm.get("updateTime")}
    return {
        "age": profile.get("age"), "member_since": _date(profile.get("membershipStartDate")),
        "time_zone": settings.get("timeZone"), "utc_offset": settings.get("utcOffset"),
        "language": settings.get("languageLocale"),
        "food_language": settings.get("foodLanguageCode"),
        "units": {name: settings[field].removeprefix(prefix) if field in settings else None
                  for name, (field, prefix, _) in UNITS.items()},
        "stride_length_cm": {
            "walking_set_by_user": _cm(profile.get("userConfiguredWalkingStrideLengthMm")),
            "walking_automatic": _cm(profile.get("autoWalkingStrideLengthMm")),
            "running_set_by_user": _cm(profile.get("userConfiguredRunningStrideLengthMm")),
            "running_automatic": _cm(profile.get("autoRunningStrideLengthMm"))},
        "irregular_rhythm_checks": checks}


async def change(client, units, walking_stride_cm, running_stride_cm):
    settings = {UNITS[name][0]: UNITS[name][1] + choice
                for name, choice in units.items() if choice is not None}
    strides = {"userConfiguredWalkingStrideLengthMm": walking_stride_cm,
               "userConfiguredRunningStrideLengthMm": running_stride_cm}
    profile = {field: round(cm * 10) for field, cm in strides.items() if cm is not None}
    if not settings and not profile:
        raise ToolError("Give at least one setting to change.")
    result = {}
    for name, resource, values in (("units", "settings", settings),
                                   ("stride_length", "profile", profile)):
        if not values:
            continue
        try:
            await client.change_user(resource, values)
            result[name] = {"status": "updated"}
        except UncertainWrite as error:
            result[name] = {"status": "unconfirmed", "detail": str(error)}
        except HealthError as error:
            result[name] = {"status": "failed", "detail": str(error)}
    return result


async def devices(client):
    # The hardware address is left out because it identifies the device.
    return {"devices": [{
        "name": d.get("deviceVersion"), "type": d.get("deviceType"),
        "battery_pct": d.get("batteryLevel"), "battery_status": d.get("batteryStatus"),
        "last_sync": d.get("lastSyncTime"), "features": d.get("features", []),
    } for d in await client.devices()]}
