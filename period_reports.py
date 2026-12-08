"""Weekly, monthly and yearly reports built from the same daily figures as the Daily report.

A period is a calendar week (Sunday to Saturday), a calendar month or a calendar year, in the
home's own time zone. Each line says how many of the period's days were measured, so a week or
month that is still in progress, or that has gaps, is marked as incomplete and its total is never
read as a full period. Nothing is estimated for days without readings.
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

PERIODS = {"week": "Weekly report", "month": "Monthly report", "year": "Yearly report"}
SORTS = {"start": "Period", "total_kwh": "kWh", "average_kwh": "Average day", "peak_kw": "Highest reading", "flagged_days": "Flagged days", "days_measured": "Days measured"}


def bounds(period: str, day: date) -> tuple[date, date]:
    """First and last calendar day of the period a day falls in."""
    if period == "week":
        start = day - timedelta(days=(day.weekday() + 1) % 7)        # Back to Sunday.
        return start, start + timedelta(days=6)
    if period == "month":
        return day.replace(day=1), day.replace(day=calendar.monthrange(day.year, day.month)[1])
    return date(day.year, 1, 1), date(day.year, 12, 31)


def label(period: str, start: date, end: date) -> str:
    if period == "week":
        same_month = start.month == end.month
        first = f"{start.strftime('%b')} {start.day}"
        last = f"{end.day}, {end.year}" if same_month else f"{end.strftime('%b')} {end.day}, {end.year}"
        if start.year != end.year:
            first += f", {start.year}"
        return f"{first} to {last}"
    if period == "month":
        return f"{start.strftime('%B')} {start.year}"
    return str(start.year)


def clean(period: str | None, sort: str | None, direction: str | None) -> tuple[str, str, str]:
    return (period if period in PERIODS else "month", sort if sort in SORTS else "start", "asc" if direction == "asc" else "desc")


def build(rows: list[dict], period: str, sort: str = "start", direction: str = "desc") -> dict:
    """rows: the daily figures (date, total_kwh, max_kw, suspicious). Returns the periods in the chosen order."""
    period, sort, direction = clean(period, sort, direction)
    grouped: dict[date, dict] = {}
    for row in rows:
        day = date.fromisoformat(str(row["date"]))
        start, end = bounds(period, day)
        entry = grouped.setdefault(start, {"start": start, "end": end, "days": []})
        entry["days"].append(row)
    periods = []
    for start in sorted(grouped):
        entry = grouped[start]
        days = entry["days"]
        total = sum(float(day["total_kwh"]) for day in days)
        highest = max(days, key=lambda day: float(day["total_kwh"]))
        peak = max(days, key=lambda day: float(day["max_kw"]))
        in_period = (entry["end"] - start).days + 1
        periods.append({
            "start": start.isoformat(), "end": entry["end"].isoformat(), "label": label(period, start, entry["end"]),
            "days_measured": len(days), "days_in_period": in_period, "complete": len(days) == in_period,
            "total_kwh": round(total, 1), "average_kwh": round(total / len(days), 1),
            "highest_day": str(highest["date"]), "highest_day_kwh": round(float(highest["total_kwh"]), 1),
            "peak_kw": round(float(peak["max_kw"]), 2), "peak_day": str(peak["date"]),
            "flagged_days": sum(1 for day in days if day.get("suspicious")),
            "first_day": str(days[0]["date"]), "last_day": str(days[-1]["date"]),
        })
    # Change is against the period before, by the average day, so a short period is compared fairly.
    for earlier, later in zip(periods, periods[1:]):
        consecutive = date.fromisoformat(later["start"]) == date.fromisoformat(earlier["end"]) + timedelta(days=1)
        later["change_pct"] = (
            round((later["average_kwh"] - earlier["average_kwh"]) / earlier["average_kwh"] * 100, 1)
            if consecutive and earlier["average_kwh"] > 0 else None)
    if periods:
        periods[0]["change_pct"] = None
    newest_first = list(reversed(periods))
    if sort == "start":
        ordered = newest_first if direction == "desc" else periods
    else:
        ordered = sorted(newest_first, key=lambda item: float(item[sort]), reverse=(direction == "desc"))     # Ties stay newest first.
    largest = max((item["total_kwh"] for item in periods), default=0) or 1
    for item in ordered:
        item["bar_pct"] = round(item["total_kwh"] / largest * 100, 1)
    return {
        "period": period, "title": PERIODS[period], "sort": sort, "direction": direction, "periods": ordered,
        "incomplete": sum(1 for item in periods if not item["complete"]),
        "headings": [{"key": key, "label": words, "active": key == sort,
                      "next_direction": ("asc" if direction == "desc" else "desc") if key == sort else "desc"} for key, words in SORTS.items()],
    }
