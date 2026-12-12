"""Offline local daylight estimates for the light-mode lease."""

import calendar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import math
from pathlib import Path
import plistlib
import re
from struct import error as StructError
from xml.parsers.expat import ExpatError
from zoneinfo import ZoneInfo

from light_mode_contract import Source

LOCALTIME = Path('/etc/localtime')
CITY_PREFS = Path('/Library/Preferences/.GlobalPreferences.plist')
CITY_KEY = 'com.apple.TimeZonePref.Last_Selected_City'
ZONE_TAB = Path('/usr/share/zoneinfo/zone.tab')
ZONE_COORDINATES = re.compile(r'([+-][0-9]{4}(?:[0-9]{2})?)([+-][0-9]{5}(?:[0-9]{2})?)')


@dataclass(frozen=True)
class Daylight:
    day: str
    sunrise: float
    sunset: float
    source: Source


def _local_zone() -> tuple[str | None, ZoneInfo | None]:
    try:
        target = LOCALTIME.parent / LOCALTIME.readlink()
    except OSError:
        target = LOCALTIME
    parts = target.parts
    zone = '/'.join(parts[parts.index('zoneinfo') + 1:]) if 'zoneinfo' in parts else None
    try:
        # Read the selected TZif directly; a persistent caller must see zone changes.
        with target.open('rb') as file:
            return zone, ZoneInfo.from_file(file, key=zone)
    except (OSError, ValueError, StructError, AssertionError):
        return None, None


def _valid_coordinates(lat: float, lon: float) -> bool:
    # Bounded comparisons also reject NaN and infinities.
    return -90 <= lat <= 90 and -180 <= lon <= 180


def _city_coordinates(zone: str) -> tuple[float, float] | None:
    try:
        with CITY_PREFS.open('rb') as file:
            prefs = plistlib.load(file)
        city = prefs.get(CITY_KEY) if isinstance(prefs, dict) else None
        if not isinstance(city, list) or len(city) < 4 or city[3] != zone:
            return None
        if not all(isinstance(value, str) for value in city[:2]):
            return None
        lat, lon = map(float, city[:2])
    except (OSError, ValueError, ExpatError, AttributeError, TypeError, OverflowError):
        return None
    return (lat, lon) if _valid_coordinates(lat, lon) else None


def _signed_degrees(text: str, digits: int) -> float:
    degrees = int(text[1:1 + digits])
    minutes = int(text[1 + digits:3 + digits])
    seconds = int(text[3 + digits:] or '0')
    if minutes >= 60 or seconds >= 60:
        raise ValueError('Invalid zone.tab angular coordinate')
    angle = degrees + minutes / 60 + seconds / 3600
    return -angle if text[0] == '-' else angle


def _zone_coordinates(zone: str) -> tuple[float, float] | None:
    try:
        for line in ZONE_TAB.read_text(encoding='utf-8').splitlines():
            fields = line.split('\t')
            if line.startswith('#') or len(fields) < 3 or fields[2] != zone:
                continue
            match = ZONE_COORDINATES.fullmatch(fields[1])
            if match:
                lat = _signed_degrees(match[1], 2)
                lon = _signed_degrees(match[2], 3)
                if _valid_coordinates(lat, lon):
                    return lat, lon
    except (OSError, ValueError):
        pass
    return None


def _solar_times(day: date, zone: ZoneInfo | None, lat: float, lon: float) -> tuple[float, float] | None:
    # NOAA's fractional-year approximation for equation of time and solar declination.
    year_days = 365 + calendar.isleap(day.year)
    phase = math.tau * (day.timetuple().tm_yday - 1) / year_days
    c1, c2, c3 = (math.cos(i * phase) for i in (1, 2, 3))
    s1, s2, s3 = (math.sin(i * phase) for i in (1, 2, 3))
    equation = 229.18 * (0.000075 + 0.001868 * c1 - 0.032077 * s1 - 0.014615 * c2 - 0.040849 * s2)
    declination = (0.006918 - 0.399912 * c1 + 0.070257 * s1 - 0.006758 * c2
                   + 0.000907 * s2 - 0.002697 * c3 + 0.00148 * s3)
    latitude = math.radians(lat)
    # 90.833° includes atmospheric refraction and the solar disk's apparent radius.
    cos_hour = (math.cos(math.radians(90.833)) - math.sin(latitude) * math.sin(declination)) / (
        math.cos(latitude) * math.cos(declination)
    )
    if not -1 < cos_hour < 1:
        return None  # Polar day/night, or no distinct pair of events.
    half_day = timedelta(minutes=4 * math.degrees(math.acos(cos_hour)))

    solar_noon = datetime.combine(day, time(), UTC) + timedelta(minutes=720 - 4 * lon - equation)
    local_noon = datetime.combine(day, time(12), zone).astimezone(UTC)
    # Longitude and the civil date line can put the correct transit on an adjacent UTC day.
    one_day = timedelta(days=1)
    solar_noon += round((local_noon - solar_noon) / one_day) * one_day
    sunrise, sunset = solar_noon - half_day, solar_noon + half_day
    if sunrise.astimezone(zone).date() != day or sunset.astimezone(zone).date() != day:
        return None
    return sunrise.timestamp(), sunset.timestamp()


def daylight(now: float) -> Daylight:
    """Estimate today's sunrise and sunset without persisting or exposing location."""
    zone_name, zone = _local_zone()
    day = datetime.fromtimestamp(now, zone).date()
    if zone_name:
        coordinates = _city_coordinates(zone_name)
        source = Source.CITY
        if coordinates is None:
            coordinates = _zone_coordinates(zone_name)
            source = Source.ZONE
        if coordinates is not None:
            times = _solar_times(day, zone, *coordinates)
            if times is not None:
                return Daylight(day.isoformat(), *times, source)
    sunrise = datetime.combine(day, time(6), zone).timestamp()
    sunset = datetime.combine(day, time(18), zone).timestamp()
    return Daylight(day.isoformat(), sunrise, sunset, Source.CLOCK)
