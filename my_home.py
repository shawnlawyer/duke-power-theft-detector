"""My Home: the handful of things worth knowing at a glance, each leading somewhere.

Every figure here is one the home's record already holds. Each finding names its day and time and
links to that day's report, and no count appears twice on the page.
"""
from __future__ import annotations

import re


# What the public homepage shows in its "My Home" preview. It has the same shape as `build` returns
# and is drawn by the same template as the real page, so the preview cannot show a card, a figure
# or a sentence that a signed-in customer would not see. The values are invented and the page
# labels them "Sample data".
SAMPLE: dict[str, object] = {
    "days": 365,
    "first_day": "2025-11-01",
    "last_day": "2026-10-31",
    "peak_kw": 9.8,
    "baseline_kw": 0.4,
    "night": "2:00–4:00 a.m.",
    "flagged_nights": 3,
    "jumps": 2,
    "note_days": 4,
    "latest_note": {"date": "2026-10-05", "text": "Charged the car overnight after the trip."},
    "highest_night": {"date": "2026-10-05", "kw": 7.6, "window": "2:00–4:00 a.m."},
    "largest_jump": {"date": "2026-10-05", "window": "12:45–1:00 a.m.", "at": "1:00 a.m.", "change_kw": 7.2, "reached_kw": 7.6},
    "setup": None,
}


def _clock(api, iso: str | None) -> str | None:
    match = re.search(r"T(\d{2}):(\d{2})", str(iso or ""))
    return None if not match else api.clock_time(int(match.group(1)), int(match.group(2)))


def _span(api, start: str | None, end: str | None) -> str | None:
    """2:00 a.m. to 4:00 a.m., or 2:00–4:00 a.m. when both are in the same half of the day."""
    if not start or not end:
        return start or end
    if start.rsplit(" ", 1)[-1] == end.rsplit(" ", 1)[-1]:
        return f"{start.rsplit(' ', 1)[0]}–{end}"
    return f"{start} to {end}"


def _hm(api, value: str | None) -> str | None:
    match = re.match(r"^(\d{1,2}):(\d{2})", str(value or ""))
    return None if not match else api.clock_time(int(match.group(1)), int(match.group(2)))


def build(api, analysis: dict, account: dict, setup: dict, freshness: dict) -> dict[str, object]:
    rows = analysis.get("summary_rows") or []
    flagged = analysis.get("suspicious_rows") or []
    jumps = analysis.get("spike_intervals")
    if jumps is None:
        jumps = api.build_spike_intervals(analysis.get("alert_events") or []) if hasattr(api, "build_spike_intervals") else []
    baseline = analysis.get("baseline")
    settings = analysis.get("settings") or {}
    night = _span(api, _hm(api, settings.get("night_start")), _hm(api, settings.get("night_end")))

    peak = None
    for row in rows:
        if row.get("max_kw") is not None and (peak is None or float(row["max_kw"]) > peak):
            peak = float(row["max_kw"])

    highest_night = None
    with_nights = [row for row in rows if row.get("night_avg_kw") is not None]
    if with_nights:
        row = max(with_nights, key=lambda item: float(item["night_avg_kw"]))
        highest_night = {"date": str(row["date"])[:10], "kw": round(float(row["night_avg_kw"]), 2), "window": night,
                         "flagged": bool(row.get("suspicious"))}

    largest_jump = None
    if jumps:
        event = max(jumps, key=lambda item: float(item.get("delta_kw") or 0))
        largest_jump = {
            "date": str(event.get("date"))[:10],
            "window": _span(api, _clock(api, event.get("previous_timestamp")), _clock(api, event.get("timestamp"))),
            "at": _clock(api, event.get("timestamp")),
            "change_kw": round(float(event.get("delta_kw") or 0), 2),
            "reached_kw": None if event.get("kw") is None else round(float(event["kw"]), 2),
        }

    notes = sorted(analysis.get("account_notes") or [], key=lambda note: (str(note.get("created_at") or ""), int(note.get("id") or 0)), reverse=True)
    latest_note = None
    if notes:
        text = " ".join(str(notes[0].get("body") or "").split())
        latest_note = {"date": notes[0].get("note_date"), "text": text if len(text) <= 160 else text[:157].rstrip() + "…"}

    return {
        "freshness": freshness,
        "days": int(analysis.get("days_analyzed") or len(rows)),
        "first_day": analysis.get("coverage_start"), "last_day": analysis.get("coverage_end"),
        "peak_kw": None if peak is None else round(peak, 3),
        "baseline_kw": None if baseline is None else round(float(baseline), 3),
        "night": night,
        "flagged_nights": len(flagged), "jumps": len(jumps),
        "note_days": int(analysis.get("note_day_count") or 0), "note_count": len(notes), "latest_note": latest_note,
        "highest_night": highest_night, "largest_jump": largest_jump,
        "setup": None if setup.get("complete") else setup,
    }
