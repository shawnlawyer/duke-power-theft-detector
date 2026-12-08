"""Weather for one day at a home, from United States government sources only.

Every source here is open data that may be used for any purpose, with no fee and no key:

- where the home is     U.S. Census Bureau geocoder (street addresses)
- a published day       NOAA NCEI daily summaries, from the nearest official weather station
- the last few days     National Weather Service station observations, until NCEI publishes the day

What comes back is what a named station recorded. Nothing is estimated, filled in or carried over
from another day: when no station has the day, the answer says so.

The host module is passed in as `api`, as with the other helper modules. All requests go through
api.fetch_public_json so tests can stand in for the outside services.
"""
from __future__ import annotations

import math
import re
import time
from datetime import date, timedelta
from urllib.parse import quote, urlencode

CENSUS_GEOCODER_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
NCEI_SEARCH_URL = "https://www.ncei.noaa.gov/access/services/search/v1/data"
NCEI_DATA_URL = "https://www.ncei.noaa.gov/access/services/data/v1"
NWS_API_URL = "https://api.weather.gov"

SEARCH_BOX_DEGREES = 0.6          # About 40 miles north-south around the home.
MAX_STATION_MILES = 40.0
STATIONS_PER_REQUEST = 5
RECENT_DAYS = 6                   # The Weather Service keeps seven days of observations.
SETTLED_AFTER_DAYS = 10           # A daily record this old is no longer being corrected, so it can be kept.
MIN_RECENT_HOURS = 4              # Fewer hours of readings than this is not enough to describe a day.
STATION_LIST_TTL_SECONDS = 6 * 3600

DAILY_NOTE = "Recorded at {name} (station {id}), {miles} miles from the service address. Source: NOAA daily summaries."
ONCE_A_DAY_NOTE = " This station is read once a day, so its high and low can include part of the day before."
RECENT_NOTE = (
    "Early readings from {name} (station {id}), {miles} miles from the service address, covering {hours} hours of the day."
    " Source: National Weather Service. NOAA publishes the checked daily record a few days later."
)

_station_lists: dict[tuple, tuple[float, list[dict]]] = {}
_unsaved_locations: dict[str, tuple[float, dict]] = {}


# --- Where the home is ----------------------------------------------------------------------------

ZIP_IN_TEXT = re.compile(r"\b(\d{5})(?:-\d{4})?\b")


def locate(api, address: str | None, zip_code: str | None) -> dict | None:
    """Coordinates for a US service address.

    The Census geocoder answers for street addresses and its answer may be saved. When it does not
    know the address, the map service the utility lookup already uses is asked instead; that answer
    is used but not saved ("save": False), because that service's free use does not allow keeping it.
    """
    address_text = (address or "").strip()
    zip_text = (zip_code or "").strip()[:5]
    if not zip_text:
        found = ZIP_IN_TEXT.findall(address_text)       # Older profiles kept the ZIP code in the address line.
        zip_text = found[-1] if found else ""
    if not address_text and not zip_text:
        return None
    failure: Exception | None = None
    if address_text:
        try:
            found = _census(api, address_text if zip_text in address_text else f"{address_text} {zip_text}".strip())
            if found is not None:
                return found
        except Exception as exc:
            failure = exc
            api.log_handled_exception("weather.address_lookup_failed", exc)
    if zip_text:
        key = f"{address_text.lower()}|{zip_text}"
        kept = _unsaved_locations.get(key)
        if kept is not None and time.monotonic() - kept[0] < STATION_LIST_TTL_SECONDS:
            return kept[1]
        try:
            match = api.geocode_electric_service_location(zip_text, address_text or None)
        except Exception as exc:
            api.log_handled_exception("weather.zip_lookup_failed", exc)
            raise
        if match is not None:
            found = {"latitude": float(match["latitude"]), "longitude": float(match["longitude"]),
                     "weather_location": f"ZIP {zip_text}", "save": False}
            _unsaved_locations[key] = (time.monotonic(), found)
            return found
    if failure is not None:
        raise failure
    return None


def _census(api, one_line_address: str) -> dict | None:
    params = urlencode({"address": one_line_address, "benchmark": "Public_AR_Current", "format": "json"})
    payload = api.fetch_public_json(f"{CENSUS_GEOCODER_URL}?{params}")
    matches = ((payload.get("result") or {}).get("addressMatches")) or []
    for match in matches:
        coordinates = match.get("coordinates") or {}
        if coordinates.get("x") is None or coordinates.get("y") is None:
            continue
        parts = match.get("addressComponents") or {}
        city = str(parts.get("city") or "").strip().title()
        state = str(parts.get("state") or "").strip().upper()
        return {
            "latitude": float(coordinates["y"]), "longitude": float(coordinates["x"]),
            "weather_location": ", ".join(part for part in (city, state) if part) or "Service address", "save": True,
        }
    return None


# --- Stations -------------------------------------------------------------------------------------

def miles_between(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    lat_1, lat_2 = math.radians(lat_a), math.radians(lat_b)
    half = math.sin((lat_2 - lat_1) / 2) ** 2 + math.cos(lat_1) * math.cos(lat_2) * math.sin(math.radians(lon_b - lon_a) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(half))


def stations_near(api, latitude: float, longitude: float, day: date) -> list[dict]:
    """Stations with temperature records around that day, the most suitable first.

    Stations read by instrument through the calendar day (ids beginning USW) come before volunteer
    stations read once a day, then nearest first. Nothing farther than MAX_STATION_MILES is offered.
    """
    key = (round(latitude, 2), round(longitude, 2), day.year, day.month)
    kept = _station_lists.get(key)
    if kept is not None and time.monotonic() - kept[0] < STATION_LIST_TTL_SECONDS:
        return kept[1]
    width = SEARCH_BOX_DEGREES / max(0.2, math.cos(math.radians(latitude)))
    box = f"{latitude + SEARCH_BOX_DEGREES:.3f},{longitude - width:.3f},{latitude - SEARCH_BOX_DEGREES:.3f},{longitude + width:.3f}"
    params = urlencode({
        "dataset": "daily-summaries", "bbox": box, "dataTypes": "TMAX", "limit": 100,
        "startDate": day.replace(day=1).isoformat(), "endDate": day.isoformat(),
    })
    payload = api.fetch_public_json(f"{NCEI_SEARCH_URL}?{params}")
    stations = []
    for result in payload.get("results") or []:
        listed = (result.get("stations") or [{}])[0]
        station_id = str(listed.get("id") or str(result.get("name") or "").removesuffix(".csv")).strip()
        centroid = result.get("centroid") or ((result.get("location") or {}).get("coordinates")) or []
        if not re.fullmatch(r"[A-Z0-9]{11}", station_id) or len(centroid) != 2:
            continue
        miles = miles_between(latitude, longitude, float(centroid[1]), float(centroid[0]))
        if miles > MAX_STATION_MILES:
            continue
        stations.append({
            "id": station_id, "name": _station_name(str(listed.get("name") or station_id)),
            "miles": round(miles, 1), "calendar_day": station_id.startswith("USW"),
        })
    stations.sort(key=lambda station: (not station["calendar_day"], station["miles"], station["id"]))
    _station_lists[key] = (time.monotonic(), stations)
    return stations


def _station_name(raw: str) -> str:
    """"ASHEVILLE REGIONAL AIRPORT, NC US" -> "Asheville Regional Airport, NC"."""
    name, _, region = raw.partition(",")
    state = region.strip().split(" ")[0] if region.strip() else ""
    return ", ".join(part for part in (name.strip().title(), state.upper()) if part)


# --- A published day ------------------------------------------------------------------------------

def _number(value) -> float | None:
    try:
        text = str(value).strip()
        return float(text) if text else None
    except (TypeError, ValueError):
        return None


def daily_record(api, latitude: float, longitude: float, day: date) -> dict | None:
    """The day as the nearest suitable station recorded it, or None when none of them has it."""
    stations = stations_near(api, latitude, longitude, day)[:STATIONS_PER_REQUEST]
    if not stations:
        return None
    params = urlencode({
        "dataset": "daily-summaries", "stations": ",".join(station["id"] for station in stations),
        "startDate": day.isoformat(), "endDate": day.isoformat(), "units": "standard", "format": "json",
    })
    rows = api.fetch_public_json(f"{NCEI_DATA_URL}?{params}")
    if not isinstance(rows, list):
        return None
    by_station = {str(row.get("STATION") or ""): row for row in rows if isinstance(row, dict) and str(row.get("DATE") or "")[:10] == day.isoformat()}
    for station in stations:
        row = by_station.get(station["id"])
        if row is None:
            continue
        high, low = _number(row.get("TMAX")), _number(row.get("TMIN"))
        if high is None or low is None or high < low:
            continue                                     # A day without both, or with them crossed, describes nothing.
        rain, snow = _number(row.get("PRCP")), _number(row.get("SNOW"))
        note = DAILY_NOTE.format(name=station["name"], id=station["id"], miles=station["miles"])
        return {
            "available": True, "date": day.isoformat(),
            "location_name": f"{station['name']} ({station['miles']} mi away)",
            "summary": {
                "high_temp_f": round(high, 1), "low_temp_f": round(low, 1), "high_apparent_f": None,
                "precipitation_in": None if rain is None else round(rain, 2),
                "snow_in": None if snow is None else round(snow, 1),
                "max_wind_mph": _number(row.get("WSF2")), "average_wind_mph": _number(row.get("AWND")),
                "conditions": _daily_conditions(row, rain, snow),
            },
            "hourly": [], "source": "station_daily",
            "source_note": note + ("" if station["calendar_day"] else ONCE_A_DAY_NOTE),
            "station": {"id": station["id"], "name": station["name"], "miles": station["miles"]},
        }
    return None


def _daily_conditions(row: dict, rain: float | None, snow: float | None) -> str:
    def seen(code: str) -> bool:
        return bool(str(row.get(code) or "").strip())

    if seen("WT03"):
        return "Thunderstorm"
    if (snow or 0) > 0 or seen("WT18"):
        return "Snow"
    if seen("WT04") or seen("WT06"):
        return "Freezing rain or ice"
    if (rain or 0) >= 0.01:
        return "Rain"
    if seen("WT01") or seen("WT02"):
        return "Fog"
    if rain is None:
        return "Rain not reported"
    return "No rain or snow"


# --- The last few days ----------------------------------------------------------------------------

def _measure(reading, kind: str) -> float | None:
    """One Weather Service measurement in the unit this app shows, whatever unit it arrived in."""
    if not isinstance(reading, dict) or reading.get("value") is None:
        return None
    value = _number(reading.get("value"))
    if value is None:
        return None
    unit = str(reading.get("unitCode") or "").split(":")[-1]
    if kind == "temperature":
        if unit == "degF":
            return value
        if unit == "K":
            return (value - 273.15) * 9 / 5 + 32
        return value * 9 / 5 + 32 if unit == "degC" else None
    if kind == "speed":
        factor = {"km_h-1": 0.621371, "m_s-1": 2.236936, "mi_h-1": 1.0, "kn": 1.150779}.get(unit)
        return None if factor is None else value * factor
    if kind == "depth":
        factor = {"mm": 1 / 25.4, "m": 39.3701, "cm": 1 / 2.54, "in": 1.0}.get(unit)
        return None if factor is None else value * factor
    return None


def recent_record(api, latitude: float, longitude: float, day: date, tz_name: str) -> dict | None:
    """The day from a nearby station's own readings, for days NCEI has not published yet."""
    import pandas as pd                                    # Already what the app uses for local time.

    start = pd.Timestamp(day.isoformat(), tz=tz_name)
    end = pd.Timestamp((day + timedelta(days=1)).isoformat(), tz=tz_name)
    point = api.fetch_public_json(f"{NWS_API_URL}/points/{latitude:.4f},{longitude:.4f}")
    stations_url = str(((point.get("properties") or {}).get("observationStations")) or "")
    if not stations_url.startswith(f"{NWS_API_URL}/"):
        return None                                        # Only ever follow a link back to the same service.
    listing = api.fetch_public_json(stations_url)
    window = urlencode({
        "start": start.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end": end.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    for feature in (listing.get("features") or [])[:3]:
        properties = feature.get("properties") or {}
        station_id = str(properties.get("stationIdentifier") or "").strip()
        coordinates = ((feature.get("geometry") or {}).get("coordinates")) or []
        if not re.fullmatch(r"[A-Z0-9]{3,8}", station_id) or len(coordinates) != 2:
            continue
        miles = miles_between(latitude, longitude, float(coordinates[1]), float(coordinates[0]))
        if miles > MAX_STATION_MILES:
            continue
        observations = api.fetch_public_json(f"{NWS_API_URL}/stations/{quote(station_id)}/observations?{window}")
        record = _from_observations(observations, day, start, end, tz_name, {
            "id": station_id, "name": str(properties.get("name") or station_id).strip(), "miles": round(miles, 1),
        })
        if record is not None:
            return record
    return None


def _from_observations(observations: dict, day: date, start, end, tz_name: str, station: dict) -> dict | None:
    import pandas as pd

    by_hour: dict[int, dict] = {}
    temperatures: list[float] = []
    winds: list[float] = []
    rain_by_hour: dict[int, float] = {}
    for feature in observations.get("features") or []:
        properties = feature.get("properties") or {}
        try:
            when = pd.Timestamp(str(properties.get("timestamp"))).tz_convert(tz_name)
        except Exception:
            continue
        if not (start <= when < end):
            continue
        temperature = _measure(properties.get("temperature"), "temperature")
        if temperature is None:
            continue
        wind = _measure(properties.get("windSpeed"), "speed")
        rain = _measure(properties.get("precipitationLastHour"), "depth")
        feels = _measure(properties.get("heatIndex"), "temperature")
        if feels is None:
            feels = _measure(properties.get("windChill"), "temperature")
        temperatures.append(temperature)
        if wind is not None:
            winds.append(wind)
        if rain is not None:
            # Stations that report every few minutes repeat the running hourly total; keep the largest.
            rain_by_hour[when.hour] = max(rain, rain_by_hour.get(when.hour, 0.0))
        current = by_hour.get(when.hour)
        if current is None or when > current["when"]:
            by_hour[when.hour] = {
                "when": when, "time": when.strftime("%Y-%m-%dT%H:%M"), "hour": f"{when.hour:02d}:00",
                "temperature_f": round(temperature, 1), "apparent_temperature_f": None if feels is None else round(feels, 1),
                "precipitation_in": None, "wind_mph": None if wind is None else round(wind, 1),
                "cloud_cover_pct": None, "weather_code": None,
                "weather_label": str(properties.get("textDescription") or "").strip() or "Not reported",
            }
    if len(by_hour) < MIN_RECENT_HOURS:
        return None
    rows = []
    for hour in sorted(by_hour):
        row = dict(by_hour[hour])
        row.pop("when")
        if hour in rain_by_hour:
            row["precipitation_in"] = round(rain_by_hour[hour], 2)
        rows.append(row)
    feels_like = [row["apparent_temperature_f"] for row in rows if row["apparent_temperature_f"] is not None]
    labels: dict[str, int] = {}
    for row in rows:
        labels[row["weather_label"]] = labels.get(row["weather_label"], 0) + 1
    return {
        "available": True, "date": day.isoformat(),
        "location_name": f"{station['name']} ({station['miles']} mi away)",
        "summary": {
            "high_temp_f": round(max(temperatures), 1), "low_temp_f": round(min(temperatures), 1),
            "high_apparent_f": round(max(feels_like), 1) if feels_like else None,
            "precipitation_in": round(sum(rain_by_hour.values()), 2) if rain_by_hour else None,
            "max_wind_mph": round(max(winds), 1) if winds else None,
            "conditions": max(labels, key=labels.get),
        },
        "hourly": rows, "hours_covered": len(rows), "source": "station_recent",
        "source_note": RECENT_NOTE.format(name=station["name"], id=station["id"], miles=station["miles"], hours=len(rows)),
        "station": station,
    }


# --- One day --------------------------------------------------------------------------------------

def sources_for_day(day: date, today: date) -> list[str]:
    """Which source can hold a day, most suitable first. Empty when the day has not happened."""
    age = (today - day).days
    if age < 0:
        return []
    if age < 2:
        return ["recent"]                                  # NCEI never has yesterday or today.
    if age <= RECENT_DAYS:
        return ["daily", "recent"]
    return ["daily"]


def can_keep(record: dict, day: date, today: date) -> bool:
    return record.get("source") == "station_daily" and (today - day).days >= SETTLED_AFTER_DAYS


def is_station_record(record: dict) -> bool:
    """True for a kept answer that came from here. Anything kept from an earlier weather source is looked up again."""
    return bool(record.get("available")) and record.get("source") == "station_daily" and isinstance(record.get("station"), dict)


def day_record(api, latitude: float, longitude: float, day: date, today: date, tz_name: str) -> tuple[dict | None, bool]:
    """(record or None, whether any source could not be reached)."""
    failed = False
    for source in sources_for_day(day, today):
        try:
            record = daily_record(api, latitude, longitude, day) if source == "daily" else recent_record(api, latitude, longitude, day, tz_name)
        except Exception as exc:
            failed = True
            api.log_handled_exception(f"weather.{source}_request_failed", exc)
            continue
        if record is not None:
            return record, failed
    return None, failed
