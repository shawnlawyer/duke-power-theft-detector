"""Plain-language reading of one day of meter data.

Three things, all worked out from the readings and the home's own record with fixed rules:

- scale      what the day's energy amounts to: typical homes, and how long one common appliance
             would have to run without a break to use it
- ceiling    the day set against the home's equipment list: what the list uses on a typical day
             (each item's watts x the hours it really runs), and everything in use switched on at once
- patterns   what the shape of the day is consistent with (a long steady block, repeating bursts,
             a level that never drops), with the readings that show it

Nothing here says what caused the usage. A pattern is described by what was measured and by the
kinds of equipment that behave that way; whether any of them was running is not something a meter
can show. Every figure that is not from the meter names where it comes from.
"""
from __future__ import annotations

import hashlib
import statistics

import equipment_use

# U.S. Energy Information Administration, 2020 Residential Energy Consumption Survey, Table CE2.1:
# average electricity used in a year by a household that uses electricity, by number of people.
TYPICAL_SOURCE = "U.S. Energy Information Administration, 2020 Residential Energy Consumption Survey, Table CE2.1 (revised March 2024)"
TYPICAL_SOURCE_URL = "https://www.eia.gov/consumption/residential/data/2020/"
TYPICAL_ANNUAL_KWH = {1: 7184, 2: 10648, 3: 12120, 4: 13072, 5: 14336, 6: 14730}      # 6 means six or more.
TYPICAL_ANNUAL_KWH_ALL_HOMES = 10566
TYPICAL_BY_HOME = (("Single-family detached house", 12402), ("Mobile home", 12456), ("Apartment in a building of 5 or more", 6093))
# EIA, "How much electricity does an American home use?" (2022 figures, updated January 2024).
STATE_SOURCE = "U.S. Energy Information Administration, residential electricity sales per customer, 2022"
STATE_SOURCE_URL = "https://www.eia.gov/tools/faqs/faq.php?id=97&t=3"
STATE_RANGE = {"average": 10791, "highest": ("Louisiana", 14774), "lowest": ("Hawaii", 6178)}

# Common appliances a day is expressed in. Wattages are the typical figures in this app's own
# appliance list (static/appliances.json); a home's own inventory figures are used where it has them.
EVERYDAY_ITEMS = ("LED light bulb", "Refrigerator", "Space heater", "Electric stove or range", "Electric water heater", "Electric dryer")

RUN_ABOVE_QUIET_KW = 1.0       # A stretch counts once the home draws this much more than its quiet level.
STEADY_SPREAD = 0.2            # "Steady": readings in the stretch vary by no more than this share of their average.
LONG_RUN_MINUTES = 90
BURST_MINUTES = (10, 75)
BURST_KW = (2.5, 6.5)
ALWAYS_ON_RISE_KW = 0.3
MATCH_BAND = (0.65, 1.35)      # An inventory item "could draw this much" within this share of the measured draw.

CAVEAT = "These are patterns the readings fit. A meter cannot show which device was running, so none of this is a finding of cause."


def typical_daily_kwh(people) -> dict:
    """What a household of that size typically uses in a day, from the EIA survey."""
    try:
        count = int(people)
    except (TypeError, ValueError):
        count = 0
    if count < 1:
        return {"people": None, "label": "A typical U.S. home", "annual_kwh": TYPICAL_ANNUAL_KWH_ALL_HOMES,
                "daily_kwh": round(TYPICAL_ANNUAL_KWH_ALL_HOMES / 365, 1)}
    key = min(count, 6)
    label = "A typical one-person home" if key == 1 else f"A typical home of {'six or more' if key == 6 else key} people"
    return {"people": count, "label": label, "annual_kwh": TYPICAL_ANNUAL_KWH[key], "daily_kwh": round(TYPICAL_ANNUAL_KWH[key] / 365, 1)}


def _count(value: float) -> str:
    """A count a person can picture: 1,383 or 46 or 4.6, never 4.5833."""
    if value >= 20:
        return f"{round(value):,}"
    if value >= 1:
        return f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _duration(hours: float) -> str:
    """Hours a person can picture, with days alongside once it passes two days."""
    text = f"{_count(hours)} hour{'' if _count(hours) == '1' else 's'}"
    if hours >= 48:
        text += f" ({_count(hours / 24)} days)"
    return text


def in_sentence(label: object) -> str:
    """A name as it reads in the middle of a sentence: "Refrigerator" becomes "refrigerator".

    Names that open with initials keep their capitals: "LED light bulb", "EV charger", "U.S. home".
    """
    text = str(label or "")
    first_word = text.split(" ", 1)[0]
    if not first_word or any(char.isupper() for char in first_word[1:]):
        return text
    return text[0].lower() + text[1:]


def everyday_terms(total_kwh: float, catalog, load_items, people) -> dict:
    """The day's energy as homes, and as how long one appliance would have to run to use it."""
    total = float(total_kwh)
    typical_all = typical_daily_kwh(None)
    typical_here = typical_daily_kwh(people)
    homes = [typical_all] + ([typical_here] if typical_here["people"] else [])
    homes = [
        {"label": home["label"], "name": in_sentence(home["label"]), "daily_kwh": home["daily_kwh"], "times": _count(total / home["daily_kwh"])}
        for home in homes
    ]
    by_label = {str(item["label"]): item for item in catalog}
    owned = {str(item["label"]).lower(): item for item in load_items}
    appliances = []
    for label in EVERYDAY_ITEMS:
        item = by_label.get(label)
        if item is None:
            continue
        mine = owned.get(label.lower())
        watts = float(mine["watts_each"]) if mine else float(item["watts_each"])
        if watts <= 0:
            continue
        hours = total / (watts / 1000)
        appliances.append({
            "label": label, "name": in_sentence(label), "watts": round(watts), "from_inventory": mine is not None,
            # No appliance runs flat out all day, so the day is not counted in appliances-left-on.
            # It is counted in running time: how long this one would take to use the same energy.
            "hours": round(hours, 1), "running": _duration(hours),
            "owned": None if mine is None else int(mine["quantity"]),
        })
    return {
        "total_kwh": round(total, 1), "average_watts": round(total * 1000 / 24),
        "homes": homes, "appliances": appliances, "source": TYPICAL_SOURCE, "source_url": TYPICAL_SOURCE_URL,
    }


def ceiling(total_kwh: float, peak_kw: float, load_items) -> dict | None:
    """The day set against the home's equipment list.

    Two comparisons that must not be confused. Energy over the day is compared with the list's
    typical day: each item's watts x the hours it really runs, counting only items whose owner
    has said how they run. The highest reading is compared with everything in use switched on
    at the same moment. Neither assumes anything was left on for 24 hours.
    """
    if not load_items:
        return None
    items = []
    for item in load_items:
        if "typical_day_kwh" not in item:
            item = equipment_use.enrich({**item, "total_watts": float(item["watts_each"]) * int(item["quantity"])})
        items.append(item)
    use = equipment_use.summary(items)
    typical, at_once_kw = use["typical_day_kwh"], use["at_once_watts"] / 1000
    total = float(total_kwh)
    return {
        "item_count": sum(int(item["quantity"]) for item in items),
        "all_on_kw": round(at_once_kw, 2),
        "typical_kwh": typical if use["described_count"] else None,
        "described_count": use["described_count"],
        "undescribed": use["undescribed"],
        "complete": use["undescribed_count"] == 0,
        "share_pct": round(total / typical * 100, 1) if typical > 0 else None,
        # "More than the list accounts for" is only said once every item on the list is counted.
        "above_kwh": round(total - typical, 1) if use["described_count"] and not use["undescribed_count"] and total > typical else None,
        "peak_over": at_once_kw > 0 and float(peak_kw) > at_once_kw,
        "peak_share_pct": round(float(peak_kw) / at_once_kw * 100, 1) if at_once_kw > 0 else None,
        "source": use["source"],
        "source_url": use["source_url"],
    }


def find_runs(series: list[dict], quiet_kw: float, interval_minutes: int) -> list[dict]:
    """Stretches of the day well above the home's quiet level, in time order."""
    runs, current = [], []
    for point in series:
        if float(point["kw"]) - quiet_kw >= RUN_ABOVE_QUIET_KW:
            current.append(point)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    described = []
    for points in runs:
        levels = [float(point["kw"]) for point in points]
        average = sum(levels) / len(levels)
        added = average - quiet_kw
        described.append({
            "start": points[0]["label"], "end_minute": int(points[-1]["minute"]) + interval_minutes,
            "start_minute": int(points[0]["minute"]), "minutes": len(points) * interval_minutes,
            "added_kw": round(added, 2), "average_kw": round(average, 2), "peak_kw": round(max(levels), 2),
            "kwh": round(added * len(points) * interval_minutes / 60, 2),
            "steady": len(levels) >= 2 and (max(levels) - min(levels)) <= STEADY_SPREAD * average,
        })
    return described


def clock(minute: int) -> str:
    minute %= 24 * 60
    hour, past = divmod(minute, 60)
    return f"{hour % 12 or 12}:{past:02d} {'a.m.' if hour < 12 else 'p.m.'}"


def length(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} minutes"
    hours = minutes / 60
    return "1 hour" if hours == 1 else f"{hours:g} hours" if hours == int(hours) or hours * 2 == int(hours * 2) else f"{hours:.1f} hours"


def could_draw(added_kw: float, load_items) -> list[str]:
    """Items on the home's inventory list whose listed draw is about the size of what was measured."""
    low, high = added_kw * 1000 * MATCH_BAND[0], added_kw * 1000 * MATCH_BAND[1]
    names = []
    for item in load_items:
        each, together = float(item["watts_each"]), float(item["watts_each"]) * int(item["quantity"])
        if low <= each <= high or (int(item["quantity"]) > 1 and low <= together <= high):
            names.append(str(item["label"]))
    return names


def _inventory_line(added_kw: float, load_items) -> str:
    if not load_items:
        return "No inventory has been entered for this home, so this cannot be set against what is in the house."
    names = could_draw(added_kw, load_items)
    if names:
        return "On this home's inventory list, about this size: " + ", ".join(names) + "."
    return f"Nothing on this home's inventory list is listed at about {added_kw:.1f} kW."


def patterns(series: list[dict], interval_minutes: int, day_min_kw: float, earlier_min_kw: list[float], days_raised: int, load_items, weather: dict | None, circuits=None) -> list[dict]:
    """What the shape of the day is consistent with. Each entry carries the readings behind it."""
    if not series:
        return []
    found = []
    typical_quiet = statistics.median(earlier_min_kw) if len(earlier_min_kw) >= 5 else None
    quiet = min(float(day_min_kw), typical_quiet) if typical_quiet is not None else float(day_min_kw)

    if typical_quiet is not None:
        rise = float(day_min_kw) - typical_quiet
        if rise >= ALWAYS_ON_RISE_KW and float(day_min_kw) >= 1.5 * max(typical_quiet, 0.05):
            lasting = f" The lowest reading was raised like this on {days_raised} days in a row." if days_raised > 1 else ""
            found.append({
                "kind": "always_on", "title": "Something was drawing power all day without stopping",
                "evidence": (
                    f"The lowest reading of the day was {day_min_kw:.2f} kW. On the {len(earlier_min_kw)} days before, the lowest reading was"
                    f" typically {typical_quiet:.2f} kW. So about {rise:.2f} kW more was in use at every moment, including the quietest."
                    + lasting),
                "fits": (
                    "Equipment that is stuck on or left on: a heating element or thermostat that no longer switches off, a pump that"
                    " runs without stopping, a space heater or dehumidifier left running. A fault of this kind shows the same raised"
                    " level hour after hour and day after day, which is how it differs from something that runs and finishes."),
                "inventory": _inventory_line(rise, load_items), "size_kw": rise,
            })

    if found:
        quiet = float(day_min_kw)       # The raised floor is already described; stretches are measured from it, not counted twice.
    runs = find_runs(series, quiet, interval_minutes)
    for run in runs:
        if run["minutes"] >= LONG_RUN_MINUTES and run["steady"]:
            if run["added_kw"] >= 2.5:
                fits = (
                    "Something large that runs until it is finished and then stops: a car charging on a 240-volt charger (these hold a"
                    " steady 3 to 11.5 kW until the battery is full), electric heat strips on a cold night, a pool heater or a hot tub.")
            else:
                fits = (
                    "Something moderate that runs for hours and then stops: a car charging from an ordinary outlet (about 1.2 to 1.9 kW),"
                    " a pool pump, a space heater, a dehumidifier.")
            found.append({
                "kind": "long_steady", "title": f"A steady {run['added_kw']:.1f} kW for {length(run['minutes'])}",
                "evidence": (
                    f"From {run['start']} to {clock(run['end_minute'])} the home drew about {run['added_kw']:.1f} kW more than its quiet level"
                    f" of {quiet:.2f} kW, holding nearly level, then dropped back. That stretch used about {run['kwh']:.1f} kWh."),
                "fits": fits, "inventory": _inventory_line(run["added_kw"], load_items), "size_kw": run["added_kw"],
            })

    bursts = [run for run in runs if BURST_MINUTES[0] <= run["minutes"] <= BURST_MINUTES[1] and BURST_KW[0] <= run["added_kw"] <= BURST_KW[1]]
    if len(bursts) >= 3:
        sizes = [run["added_kw"] for run in bursts]
        if max(sizes) <= 1.4 * min(sizes):
            typical_size = statistics.median(sizes)
            found.append({
                "kind": "repeating_bursts", "title": f"{len(bursts)} bursts of about {typical_size:.1f} kW through the day",
                "evidence": (
                    f"{len(bursts)} separate stretches of {BURST_MINUTES[0]} to {BURST_MINUTES[1]} minutes each drew about {typical_size:.1f} kW"
                    f" more than the quiet level, starting at " + ", ".join(run["start"] for run in bursts[:6])
                    + (" and later." if len(bursts) > 6 else ".")),
                "fits": (
                    "Equipment that heats, rests and heats again: an electric water heater reheating its tank (about 4.5 kW for 20 to 60"
                    " minutes at a time), an electric oven or dryer cycling, a heat pump or air conditioner starting and stopping."),
                "inventory": _inventory_line(typical_size, load_items), "size_kw": typical_size,
            })

    if not found and runs:
        biggest = max(runs, key=lambda run: run["peak_kw"])
        found.append({
            "kind": "short_rise", "title": f"A short rise to {biggest['peak_kw']:.1f} kW",
            "evidence": (
                f"From {biggest['start']} to {clock(biggest['end_minute'])} ({length(biggest['minutes'])}) the home drew about"
                f" {biggest['added_kw']:.1f} kW more than its quiet level of {quiet:.2f} kW."),
            "fits": "Something used briefly: cooking, a clothes dryer, a kettle, or a large motor starting.",
            "inventory": _inventory_line(biggest["added_kw"], load_items), "size_kw": biggest["added_kw"],
        })

    for item in found:
        # With a breaker box entered, say which circuits are large enough to carry what was measured.
        item["circuits"] = circuits(item["size_kw"]) if circuits is not None else ""

    summary = (weather or {}).get("summary") or {}
    if found and (weather or {}).get("available"):
        low, high = summary.get("low_temp_f"), summary.get("high_temp_f")
        station = ((weather or {}).get("station") or {}).get("name") or "the nearest weather station"
        if low is not None and float(low) <= 32:
            found.append({"kind": "weather", "title": "It was a freezing day", "evidence": f"{station} recorded a low of {float(low):.0f} F.",
                          "fits": "Electric heat, heat strips and water heaters all run longer on a day like that.", "inventory": "", "circuits": ""})
        elif high is not None and float(high) >= 90:
            found.append({"kind": "weather", "title": "It was a hot day", "evidence": f"{station} recorded a high of {float(high):.0f} F.",
                          "fits": "Air conditioning runs longer on a day like that.", "inventory": "", "circuits": ""})
    return found


def fingerprint(readings: list[tuple[int, int, float]]) -> str:
    """A short code that changes if any reading of the day is added, removed or altered."""
    digest = hashlib.sha256()
    for start_epoch, duration_s, wh in sorted(readings):
        digest.update(f"{int(start_epoch)},{int(duration_s)},{float(wh):.6f}\n".encode("ascii"))
    return digest.hexdigest()


# --- What the household says a day was --------------------------------------------------------------

LABEL_KINDS = (
    ("laundry", "Laundry"), ("dishwasher", "Dishwasher"), ("cooking", "Cooking"), ("hot_water", "Long shower or hot water"),
    ("car_charging", "Car charging"), ("heating_cooling", "Heating or cooling"), ("guests", "Guests or more people home"),
    ("equipment_fault", "Equipment problem, since fixed"), ("other", "Something else"),
)
LABEL_WORDS = dict(LABEL_KINDS)


def ensure_tables(api, conn) -> None:
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    number = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS day_labels (
            id {id_type}, account_id {number} NOT NULL, label_date TEXT NOT NULL, at_time TEXT,
            kind TEXT NOT NULL, detail TEXT, author_kind TEXT NOT NULL, author_label TEXT NOT NULL,
            customer_user_id {number}, staff_user_id {number}, created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_day_labels_account_date ON day_labels (account_id, label_date)")


def add_label(api, account: dict, actor: dict, label_date: str | None, kind: str | None, detail: str | None, at_time: str | None) -> dict:
    """Record what someone who knows the home says a day's usage was. The readings are never changed."""
    day = api.normalize_optional_date(label_date)
    if day is None:
        raise ValueError("Choose the day this explains.")
    if kind not in LABEL_WORDS:
        raise ValueError("Choose what it was from the list.")
    words = api.clean_form_text(detail, "explanation", max_length=300) or ""
    if kind == "other" and not words:
        raise ValueError("Say in a few words what it was.")
    time_text = (at_time or "").strip()
    if time_text:
        time_text = api.clean_time_of_day(time_text, "time", default=None)
    user = actor["user"]
    customer = actor["kind"] == "customer"
    author = str(user.get("full_name") or user.get("email") or ("Customer" if customer else "Staff"))
    with api.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO day_labels (account_id, label_date, at_time, kind, detail, author_kind, author_label, customer_user_id, staff_user_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(account["id"]), day, time_text or None, kind, words or None, "customer" if customer else "staff", author[:120],
             int(user["id"]) if customer else None, None if customer else int(user["id"]), api.timestamp_now()),
        )
        conn.commit()
    return {"date": day, "kind": kind}


def remove_label(api, account: dict, label_id: int) -> bool:
    with api.get_db_connection() as conn:
        changed = conn.execute("DELETE FROM day_labels WHERE id = ? AND account_id = ?", (int(label_id), int(account["id"]))).rowcount
        conn.commit()
    return bool(changed)


def labels_by_date(api, account: dict) -> dict[str, list[dict]]:
    with api.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT id, label_date, at_time, kind, detail, author_kind, author_label, created_at FROM day_labels"
            " WHERE account_id = ? ORDER BY label_date, COALESCE(at_time, ''), id",
            (int(account["id"]),),
        ).fetchall()
    found: dict[str, list[dict]] = {}
    for row in rows:
        item = dict(row)
        item["kind_label"] = LABEL_WORDS.get(str(item["kind"]), "Something else")
        item["time_label"] = clock(int(item["at_time"][:2]) * 60 + int(item["at_time"][3:5])) if item["at_time"] else ""
        found.setdefault(str(item["label_date"]), []).append(item)
    return found
