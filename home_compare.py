"""Several homes side by side, and where they sit in relation to each other.

The table sets the same days of each home against the others. The map puts a numbered pin on each
home and gives the straight-line distance and direction between every pair, so "the house right
behind mine" can be seen and measured.

Pins come from the position saved for the service address. That position is worked out from the
street address, so it marks the address along the street, not the building or the meter.

The background is drawn from U.S. Geological Survey map tiles, which are public and need no key.
The viewer's browser fetches them; no address, account number or page address is sent with them.
If the tiles cannot be reached the pins, distances and scale are still drawn.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

MAX_HOMES = 8
TILE = 256
MAX_ZOOM = 16          # The deepest level the USGS services keep ready-made.
VIEW_W, VIEW_H = 960.0, 600.0
MIN_SPAN_M = 240.0     # Never zoom in closer than this across, however near the pins are.
LAYERS = {
    "streets": ("Streets", "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile"),
    "photo": ("Aerial photo", "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile"),
}
CREDIT = "Background: U.S. Geological Survey, The National Map"
_COMPASS = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")


def clean_layer(value: str | None) -> str:
    return value if value in LAYERS else "streets"


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Straight-line distance over the ground between two (latitude, longitude) points, in metres."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(h)))


def direction(a: tuple[float, float], b: tuple[float, float]) -> str:
    """Which way b lies from a, as one of eight compass words."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    y = math.sin(lon2 - lon1) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(lon2 - lon1)
    bearing = (math.degrees(math.atan2(y, x)) + 360) % 360
    return _COMPASS[int((bearing + 22.5) // 45) % 8]


def distance_text(metres: float) -> str:
    feet = metres * 3.28084
    if feet < 1000:
        return f"{round(feet / 10) * 10:,.0f} ft"
    miles = feet / 5280
    return f"{miles:.2f} mi" if miles < 10 else f"{miles:,.0f} mi"


def _world(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Web Mercator pixel position at a zoom level (the grid map tiles are cut on)."""
    lat = max(-85.0511, min(85.0511, lat))
    size = TILE * (2 ** zoom)
    x = (lon + 180.0) / 360.0 * size
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * size
    return x, y


def _scale_bar(metres_per_unit: float) -> dict[str, object]:
    """A round distance that fits in roughly a fifth of the map's width."""
    target_ft = metres_per_unit * VIEW_W * 0.2 * 3.28084
    for feet in (50, 100, 200, 500, 1000, 2000, 2640, 5280, 10560, 26400, 52800, 264000, 528000, 2640000):
        if feet >= target_ft:
            break
    label = f"{feet:,} ft" if feet < 2640 else f"{feet / 5280:g} mi"
    return {"units": round(feet / 3.28084 / metres_per_unit, 1), "label": label}


def build_map(homes: list[dict[str, object]], layer: str = "streets") -> dict[str, object] | None:
    """Everything the page needs to draw the map as one SVG: tiles, pins and a scale bar.

    Each home is {"n": 1, "name": ..., "latitude": ..., "longitude": ...}. Homes without a saved
    position are left off the map and listed by the caller.
    """
    placed = [home for home in homes if home.get("latitude") is not None and home.get("longitude") is not None]
    if not placed:
        return None
    layer = clean_layer(layer)
    lats = [float(home["latitude"]) for home in placed]
    lons = [float(home["longitude"]) for home in placed]
    mid_lat = (min(lats) + max(lats)) / 2

    def metres_per_px(zoom: int) -> float:
        return 156543.03392 * math.cos(math.radians(mid_lat)) / (2 ** zoom)

    # Deepest zoom at which every pin fits with room round it, without drawing a mountain of tiles.
    zoom = MAX_ZOOM
    while zoom > 3:
        points = [_world(lat, lon, zoom) for lat, lon in zip(lats, lons)]
        span_x = max(p[0] for p in points) - min(p[0] for p in points)
        span_y = max(p[1] for p in points) - min(p[1] for p in points)
        if span_x <= TILE * 3.0 and span_y <= TILE * 1.9:
            break
        zoom -= 1
    points = [_world(lat, lon, zoom) for lat, lon in zip(lats, lons)]
    span_x = max(p[0] for p in points) - min(p[0] for p in points)
    span_y = max(p[1] for p in points) - min(p[1] for p in points)
    aspect = VIEW_W / VIEW_H
    width = max(span_x * 1.5, span_y * 1.5 * aspect, MIN_SPAN_M / metres_per_px(zoom))
    height = width / aspect
    centre_x = (max(p[0] for p in points) + min(p[0] for p in points)) / 2
    centre_y = (max(p[1] for p in points) + min(p[1] for p in points)) / 2
    left, top = centre_x - width / 2, centre_y - height / 2
    unit = VIEW_W / width          # SVG units per tile pixel

    tiles = []
    limit = 2 ** zoom
    base = LAYERS[layer][1]
    for ty in range(int(math.floor(top / TILE)), int(math.floor((top + height) / TILE)) + 1):
        if not 0 <= ty < limit:
            continue
        for tx in range(int(math.floor(left / TILE)), int(math.floor((left + width) / TILE)) + 1):
            tiles.append({
                "href": f"{base}/{zoom}/{ty}/{tx % limit}",
                "x": round((tx * TILE - left) * unit, 2),
                "y": round((ty * TILE - top) * unit, 2),
                "size": round(TILE * unit + 0.5, 2),   # Half a unit of overlap hides seams between tiles.
            })

    pins = []
    for home, (px, py) in zip(placed, points):
        pins.append({
            "n": home["n"], "name": home["name"],
            "x": round((px - left) * unit, 1), "y": round((py - top) * unit, 1),
        })
    # Two homes at the same saved position would hide one another: fan them out a little.
    seen: dict[tuple[float, float], int] = {}
    for pin in pins:
        key = (round(pin["x"] / 6), round(pin["y"] / 6))
        count = seen.get(key, 0)
        seen[key] = count + 1
        if count:
            pin["x"] += 26 * count
            pin["stacked"] = True

    return {
        "layer": layer,
        "layer_label": LAYERS[layer][0],
        "width": VIEW_W, "height": VIEW_H,
        "tiles": tiles,
        "pins": pins,
        "scale": _scale_bar(metres_per_px(zoom) / unit),
        "span_text": distance_text(width * metres_per_px(zoom)),
        "credit": CREDIT,
    }


def pairs(homes: list[dict[str, object]]) -> list[dict[str, object]]:
    """Distance and direction between every two homes that have a saved position, nearest first."""
    placed = [home for home in homes if home.get("latitude") is not None and home.get("longitude") is not None]
    found = []
    for index, first in enumerate(placed):
        for second in placed[index + 1:]:
            a = (float(first["latitude"]), float(first["longitude"]))
            b = (float(second["latitude"]), float(second["longitude"]))
            metres = distance_m(a, b)
            found.append({
                "from_n": first["n"], "from_name": first["name"], "to_n": second["n"], "to_name": second["name"],
                "metres": metres, "text": distance_text(metres),
                "direction": None if metres < 5 else direction(a, b),
            })
    return sorted(found, key=lambda item: item["metres"])


def shared_range(day_lists: list[list[str]], start: str | None, end: str | None) -> tuple[str | None, str | None]:
    """The days to compare: what was asked for, else the last 30 days that every home has readings for."""
    def parse(value):
        try:
            return date.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None

    asked_start, asked_end = parse(start), parse(end)
    if asked_start and asked_end and asked_start <= asked_end:
        return asked_start.isoformat(), asked_end.isoformat()
    filled = [days for days in day_lists if days]
    if not filled:
        return None, None
    last = min(max(days) for days in filled)       # The latest day every home reaches.
    first = max(min(days) for days in filled)      # The earliest day every home has.
    if first > last:                               # No overlap at all: fall back to the most recent month on file.
        last = max(max(days) for days in filled)
        first = last
    last_day = date.fromisoformat(last)
    start_day = max(date.fromisoformat(first), last_day - timedelta(days=29))
    return start_day.isoformat(), last_day.isoformat()


def summarise(rows: list[dict[str, object]], start: str | None, end: str | None) -> dict[str, object]:
    """One home's figures over the chosen days, from the same daily rows the Daily report shows."""
    chosen = [row for row in rows if start and end and start <= str(row.get("date") or "")[:10] <= end]
    days_in_range = 0
    if start and end:
        days_in_range = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    total = sum(float(row.get("total_kwh") or 0) for row in chosen)
    peaks = [float(row["max_kw"]) for row in chosen if row.get("max_kw") is not None]
    highest = max(chosen, key=lambda row: float(row.get("total_kwh") or 0), default=None)
    return {
        "days_measured": len(chosen),
        "days_in_range": days_in_range,
        "total_kwh": round(total, 1) if chosen else None,
        "average_kwh": round(total / len(chosen), 1) if chosen else None,
        "peak_kw": round(max(peaks), 2) if peaks else None,
        "flagged_days": sum(1 for row in chosen if row.get("suspicious")),
        "highest_day": None if highest is None else str(highest.get("date"))[:10],
        "highest_kwh": None if highest is None else round(float(highest.get("total_kwh") or 0), 1),
    }
