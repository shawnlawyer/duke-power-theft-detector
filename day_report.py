"""The full report for one day: everything the app holds about that day, on one printable page.

The page can be stepped through with Previous and Next in whatever order the reader chose
(by date, energy, overnight level, peak, alerts, notes or how unusual the day was).

The host module is passed in as `api`, as with the other helper modules.
"""
from __future__ import annotations

from datetime import date, timedelta

import breaker_box
import day_insight

# The same keys the day table's column headings use.
SORTS = {
    "date": ("date", "date"), "total": ("total_kwh", "energy used"), "night": ("night_avg_kw", "overnight level"),
    "peak": ("max_kw", "highest reading"), "alerts": ("alert_count", "flagged readings"),
    "noteCount": ("note_count", "notes"), "severity": ("severity_score", "how unusual the day was"),
}
DIRECTION_WORDS = {
    ("date", "desc"): "newest first", ("date", "asc"): "oldest first",
}


def clean_sort(sort: str | None, direction: str | None) -> tuple[str, str]:
    return (sort if sort in SORTS else "date", "asc" if direction == "asc" else "desc")


def ordered_dates(rows: list[dict], sort: str, direction: str) -> list[str]:
    """Every day with readings, in the chosen order. Equal values fall back to newest first."""
    field = SORTS[sort][0]
    newest_first = sorted(rows, key=lambda row: str(row["date"]), reverse=True)
    if sort == "date":
        ordered = newest_first if direction == "desc" else list(reversed(newest_first))
    else:
        def value(row):
            number = row.get(field)
            return float(number) if number is not None else float("-inf")
        ordered = sorted(newest_first, key=value, reverse=(direction == "desc"))       # Stable: ties stay newest first.
    return [str(row["date"]) for row in ordered]


def long_date(day: date) -> str:
    from display_dates import long_date as display_date
    return display_date(day)


def _day_readings(api, account_id: int, day: date, tz_name: str) -> list[dict]:
    """The stored readings whose start falls on that local day, with where each came from."""
    import pandas as pd

    start = int(pd.Timestamp(day.isoformat(), tz=tz_name).timestamp())
    end = int(pd.Timestamp((day + timedelta(days=1)).isoformat(), tz=tz_name).timestamp())
    with api.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT start_epoch, duration_s, wh, source_path, imported_at FROM interval_readings"
            " WHERE account_id = ? AND start_epoch >= ? AND start_epoch < ? ORDER BY start_epoch",
            (int(account_id), start, end),
        ).fetchall()
    return [dict(row) for row in rows]


def _curve(series: list[dict], quiet_kw: float | None, width: int = 720, height: int = 220) -> dict | None:
    """Points for a simple line drawing of the day, midnight to midnight."""
    if len(series) < 2:
        return None
    top = max(float(point["kw"]) for point in series)
    top = max(top, 0.5) * 1.1
    left, right, upper, lower = 44, width - 8, 8, height - 24

    def x(minute):
        return left + (right - left) * min(max(float(minute), 0), 1440) / 1440

    def y(kw):
        return lower - (lower - upper) * float(kw) / top

    points = " ".join(f"{x(point['minute']):.1f},{y(point['kw']):.1f}" for point in series)
    ticks = [{"x": round(x(hour * 60), 1), "label": day_insight.clock(hour * 60).replace(":00", "")} for hour in (0, 6, 12, 18)]
    ticks.append({"x": round(x(1440), 1), "label": "12 a.m."})
    levels = [{"y": round(y(level), 1), "label": f"{level:g}"} for level in _steps(top)]
    return {
        "width": width, "height": height, "points": points, "ticks": ticks, "levels": levels,
        "left": left, "right": right, "lower": lower, "upper": upper,
        "quiet_y": None if quiet_kw is None or quiet_kw <= 0 else round(y(quiet_kw), 1),
    }


def _steps(top: float) -> list[float]:
    for step in (0.25, 0.5, 1, 2, 5, 10, 20, 50):
        if top / step <= 5:
            return [round(step * index, 2) for index in range(0, int(top / step) + 1)]
    return [0.0, round(top, 1)]


def build(api, account: dict, target_date: str | None, sort: str | None, direction: str | None, settings: dict, notes: list[dict]) -> dict | None:
    """Everything the page shows. None when the account has no readings for that day."""
    sort, direction = clean_sort(sort, direction)
    account_number = str(account["account_number"])
    df, summary, baseline, alert_events = api.analyze_history_store(
        account_number=account_number, tz_name=settings["tz"], night_start_str=settings["night_start"],
        night_end_str=settings["night_end"], min_night_kw=settings["min_night_kw"],
        night_multiplier=settings["night_multiplier"], baseline_date=account.get("baseline_date"),
    )
    if df.empty:
        return None
    rows = api.serialize_summary(summary)
    api.attach_alert_counts_to_rows(rows, alert_events)
    api.attach_ranked_metadata_to_rows(rows, api.build_ranked_suspicious_days(rows, alert_events, baseline, settings))
    note_index = api.build_note_date_index(notes)
    api.attach_note_metadata_to_rows(rows, note_index)

    dates = ordered_dates(rows, sort, direction)
    day = api.normalize_report_date(target_date) or date.fromisoformat(dates[0])
    if day.isoformat() not in dates:
        return None
    position = dates.index(day.isoformat())
    row = next(item for item in rows if item["date"] == day.isoformat())
    detail = api.build_day_detail(df, summary, alert_events, day, baseline_date=account.get("baseline_date"), notes_by_date=note_index)

    series = detail["series"]["current"]
    interval_minutes = 15
    if len(series) >= 2:
        gaps = sorted(int(later["minute"]) - int(earlier["minute"]) for earlier, later in zip(series, series[1:]) if int(later["minute"]) > int(earlier["minute"]))
        interval_minutes = gaps[len(gaps) // 2] if gaps else 15
    earlier_rows = [item for item in rows if item["date"] < day.isoformat()][-30:]
    earlier_min = [float(item["min_kw"]) for item in earlier_rows]
    days_raised = 1
    if len(earlier_min) >= 5:
        import statistics
        usual = statistics.median(earlier_min)
        for item in reversed(earlier_rows):
            if float(item["min_kw"]) - usual >= day_insight.ALWAYS_ON_RISE_KW:
                days_raised += 1
            else:
                break

    load_items = api.list_load_items(account_number)
    panel = breaker_box.load(api, account, load_items)
    profile = api.load_household_profile(account_number)
    weather = api.load_day_weather(account_number, day.isoformat(), settings["tz"])
    readings = _day_readings(api, int(account["id"]), day, settings["tz"])
    sources: dict[str, dict] = {}
    for reading in readings:
        name = str(reading["source_path"] or "").replace("\\", "/").rsplit("/", 1)[-1] or "Not recorded"
        entry = sources.setdefault(name, {"file": name, "readings": 0, "imported_at": str(reading["imported_at"] or "")})
        entry["readings"] += 1
        entry["imported_at"] = min(entry["imported_at"], str(reading["imported_at"] or "")) or entry["imported_at"]
    seconds = sum(int(reading["duration_s"]) for reading in readings)
    import pandas as pd
    # A local day is 23 or 25 hours long when the clocks change.
    day_seconds = int(pd.Timestamp((day + timedelta(days=1)).isoformat(), tz=settings["tz"]).timestamp()
                      - pd.Timestamp(day.isoformat(), tz=settings["tz"]).timestamp())

    spikes = sorted(
        (event for event in alert_events if event["date"] == day.isoformat()),
        key=lambda event: api.instant_of(event.get("timestamp")) if hasattr(api, "instant_of") else str(event.get("timestamp")),
    )
    peak = max(series, key=lambda point: float(point["kw"])) if series else None
    low = min(series, key=lambda point: float(point["kw"])) if series else None
    quiet = min(float(row["min_kw"]), *earlier_min) if len(earlier_min) >= 5 else float(row["min_kw"])
    order_words = DIRECTION_WORDS.get((sort, direction)) or f"{'highest' if direction == 'desc' else 'lowest'} {SORTS[sort][1]} first"
    return {
        "date": day.isoformat(), "long_date": long_date(day), "row": row, "detail": detail,
        "sort": sort, "direction": direction, "order_words": order_words,
        "position": position + 1, "total_days": len(dates),
        "previous_date": dates[position - 1] if position > 0 else None,
        "next_date": dates[position + 1] if position + 1 < len(dates) else None,
        "sort_choices": [{"key": key, "label": words[1], "active": key == sort} for key, words in SORTS.items()],
        "peak": peak, "low": low, "baseline_kw": None if baseline is None else round(float(baseline), 2),
        "curve": _curve(series, None if baseline is None else float(baseline)),
        "everyday": day_insight.everyday_terms(row["total_kwh"], api.COMMON_LOAD_CATALOG, load_items, profile.get("occupant_count")),
        "ceiling": day_insight.ceiling(row["total_kwh"], row["max_kw"], load_items),
        "patterns": day_insight.patterns(
            series, interval_minutes, float(row["min_kw"]), earlier_min, days_raised, load_items, weather,
            circuits=lambda added_kw: breaker_box.circuits_for(panel, added_kw)),
        "panel": breaker_box.against_day(panel, row["total_kwh"], row["max_kw"]),
        "caveat": day_insight.CAVEAT, "quiet_kw": round(quiet, 2),
        "spikes": spikes, "weather": weather, "notes": note_index.get(day.isoformat(), []),
        "labels": day_insight.labels_by_date(api, account).get(day.isoformat(), []),
        "record": {
            "readings": len(readings), "interval_minutes": interval_minutes, "hours_covered": round(seconds / 3600, 2),
            "complete": seconds >= day_seconds, "hours_in_day": round(day_seconds / 3600, 2), "time_zone": settings["tz"],
            "sources": sorted(sources.values(), key=lambda entry: entry["file"]),
            "fingerprint": day_insight.fingerprint([(reading["start_epoch"], reading["duration_s"], reading["wh"]) for reading in readings]),
            "prepared_at": api.timestamp_now(),
        },
        "settings": settings, "load_item_count": len(load_items), "people": profile.get("occupant_count"),
    }
