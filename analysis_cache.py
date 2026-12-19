"""Remember a home's analysis between pages, for as long as its readings have not changed.

Every usage page (the overview, the hourly pattern, the daily table, spike intervals, a day's
report, the weekly, monthly and yearly reports) starts from the same work: read every saved
reading for the home and work out its days and its flagged jumps. With two and a half years of
quarter-hour readings that is most of the time a page takes. The answer only changes when the
readings or the rules change, so it is kept and reused.

What makes a kept answer usable:

- It is filed under the database, the home, and every rule that went into it (time zone, night
  window, thresholds, baseline date). Different rules are a different entry.
- With it is kept a fingerprint of the home's readings, taken with one query: how many there
  are, the first and last moments, the newest import, and three sums over the values. Each page
  takes the fingerprint again. If it differs in any part, the answer is thrown away and worked out
  afresh. Importing, deleting, or changing a reading directly in the database all change it.
- It is never older than MAX_AGE_SECONDS, whatever the fingerprint says.
- Callers get their own copies. Nothing a page does to its copy reaches the kept one.

The store is per process (each web worker has its own) and holds a few homes at most.
Set POWER_ANALYSIS_CACHE=0 to switch it off.

The host module is passed in as `api`, as with the other helper modules.
"""
from __future__ import annotations

import os
import pickle
import threading
import time
from collections import OrderedDict

MAX_HOMES = 4
MAX_AGE_SECONDS = 15 * 60

_kept: "OrderedDict[tuple, dict]" = OrderedDict()
_lock = threading.Lock()
# Counted so tests, and anyone curious, can see what the store did.
stats = {"hits": 0, "misses": 0}


def enabled() -> bool:
    return (os.getenv("POWER_ANALYSIS_CACHE") or "1").strip().lower() not in {"0", "false", "no", "off"}


def clear() -> None:
    with _lock:
        _kept.clear()
        stats["hits"] = stats["misses"] = 0


def fingerprint(api, account_number: str | None) -> tuple | None:
    """What the home's saved readings look like right now, or None when there is no such home.

    The values are scaled to whole numbers before they are added up, so the sums do not depend
    on the order the database happens to add them in. The third sum weights each value by when
    it was read, so two readings swapped with each other still change it.
    """
    number = api.normalize_account_number(account_number)
    if not number:
        return None
    with api.get_db_connection() as conn:
        account = conn.execute("SELECT id FROM accounts WHERE account_number = ?", (number,)).fetchone()
        if account is None:
            return None
        row = conn.execute(
            """
            SELECT COUNT(*) AS readings,
                   MIN(start_epoch) AS first_epoch,
                   MAX(start_epoch) AS last_epoch,
                   MAX(imported_at) AS newest_import,
                   SUM(duration_s) AS seconds,
                   SUM(CAST(wh * 1000 AS BIGINT)) AS milliwatt_hours,
                   SUM(CAST(wh * 1000 AS BIGINT) * (start_epoch % 9973)) AS placed
            FROM interval_readings
            WHERE account_id = ?
            """,
            (int(account["id"]),),
        ).fetchone()
    return (
        int(account["id"]), int(row["readings"] or 0), row["first_epoch"], row["last_epoch"], str(row["newest_import"] or ""),
        str(row["seconds"] or 0), str(row["milliwatt_hours"] or 0), str(row["placed"] or 0),
    )


def _database(api) -> str:
    settings = api.get_database_settings()
    return f"{settings['kind']}:{settings.get('dsn') or settings.get('path')}"


def analyse(api, compute, account_number, tz_name, night_start_str, night_end_str, min_night_kw, night_multiplier, baseline_date):
    """compute() worked out once per unchanged home and set of rules. Returns what compute() returns."""
    if not enabled():
        return compute()
    marks = fingerprint(api, account_number)
    if marks is None:
        # No such home yet. Working it out is what creates it, so nothing is kept this time.
        return compute()
    key = (
        _database(api), api.normalize_account_number(account_number), str(tz_name), str(night_start_str), str(night_end_str),
        repr(float(min_night_kw)), repr(float(night_multiplier)), str(baseline_date or ""),
    )
    now = time.monotonic()
    with _lock:
        entry = _kept.get(key)
        if entry is not None and entry["marks"] == marks and now - entry["at"] < MAX_AGE_SECONDS:
            _kept.move_to_end(key)
            stats["hits"] += 1
            return _copies(entry)
    stats["misses"] += 1
    frame, summary, baseline, events = compute()
    # The readings may have changed while the work was going on. Keep the answer only if they did not.
    if fingerprint(api, account_number) == marks:
        entry = {"marks": marks, "at": now, "frame": frame.copy(), "summary": summary.copy(), "baseline": baseline, "events": pickle.dumps(events)}
        with _lock:
            _kept[key] = entry
            _kept.move_to_end(key)
            while len(_kept) > MAX_HOMES:
                _kept.popitem(last=False)
    return frame, summary, baseline, events


def _copies(entry: dict):
    return entry["frame"].copy(), entry["summary"].copy(), entry["baseline"], pickle.loads(entry["events"])
