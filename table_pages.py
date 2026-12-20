"""The daily table and the spike table, one page of rows at a time.

Both tables used to be sent whole and then sorted, filtered and paged in the browser: every
measured day as a table row, and every flagged jump as data inside the page. With a few years
of history that was more than a megabyte for a page that shows 25 or 50 rows. The choosing is
now done here, from the address, and only the rows on show are sent.

The address carries the state, so a table can be bookmarked, opened in a new tab or used with
scripts off:

    show   daily table only: all, flagged, notes or quiet
    sort   which column
    dir    desc or asc
    rows   25, 50, 100 or all
    page   which page, from 1

The daily table is put in order by day_report.ordered_dates, the same function that decides
what Previous and Next mean on a day's report, so the two can never disagree.

The host module is passed in as `api`, as with the other helper modules.
"""
from __future__ import annotations

from flask import url_for

import day_report

ROW_CHOICES = (25, 50, 100)
DAY_ROWS = 50
SPIKE_ROWS = 25
DAY_FILTERS = (("all", "All"), ("flagged", "Flagged"), ("notes", "With notes"), ("quiet", "Unflagged"))
DAY_COLUMNS = (
    ("date", "Day", False), ("total", "kWh", True), ("night", "Night kW", True), ("peak", "Peak kW", True),
    ("alerts", "Alerts", True), ("noteCount", "Notes", True), ("severity", "Flag", True),
)
# Key, heading, right-aligned, can be sorted by.
SPIKE_COLUMNS = (
    (None, "From", False), ("previous_kw", "From kW", True), ("timestamp", "To", False), ("kw", "To kW", True),
    ("delta_kw", "Change", True), ("excess_kw", "Above normal", True), (None, "Result", False),
)
SPIKE_SORTS = tuple(key for key, _label, _number in SPIKE_COLUMNS if key)


def _rows_choice(value, default: int):
    text = str(value or "").strip().lower()
    if text == "all":
        return "all"
    try:
        number = int(text)
    except ValueError:
        return default
    return number if number in ROW_CHOICES else default


def _page_number(value) -> int:
    try:
        return max(1, int(str(value or "1").strip()))
    except ValueError:
        return 1


def _cut(items: list, page: int, rows) -> dict:
    total = len(items)
    size = max(1, total) if rows == "all" else int(rows)
    pages = max(1, -(-total // size))
    page = min(max(1, page), pages)
    start = (page - 1) * size
    shown = items[start:start + size]
    return {
        "rows": shown, "total": total, "page": page, "pages": pages, "per_page": rows,
        "first": start + 1 if shown else 0, "last": start + len(shown),
        "previous": page - 1 if page > 1 else None, "next": page + 1 if page < pages else None,
    }


def days(analysis: dict, args) -> dict:
    """The page of the daily table that the address asks for."""
    show = args.get("show") if args.get("show") in dict(DAY_FILTERS) else "all"
    sort, direction = day_report.clean_sort(args.get("sort"), args.get("dir"))
    every = list(analysis.get("summary_rows") or [])
    if show == "flagged":
        chosen = [row for row in every if row.get("suspicious")]
    elif show == "notes":
        chosen = [row for row in every if int(row.get("note_count") or 0) > 0]
    elif show == "quiet":
        chosen = [row for row in every if not row.get("suspicious")]
    else:
        chosen = every
    by_date = {str(row["date"]): row for row in chosen}
    ordered = [by_date[day] for day in day_report.ordered_dates(chosen, sort, direction)]
    table = _cut(ordered, _page_number(args.get("page")), _rows_choice(args.get("rows"), DAY_ROWS))
    table.update({
        "kind": "days", "anchor": "day-explorer", "show": show, "sort": sort, "dir": direction, "default_rows": DAY_ROWS,
        "default_sort": "date", "filters": DAY_FILTERS, "columns": DAY_COLUMNS, "noun": "day", "every": len(every),
    })
    return table


def spikes(api, analysis: dict, args) -> dict:
    """The page of the spike table that the address asks for."""
    sort = args.get("sort") if args.get("sort") in SPIKE_SORTS else "timestamp"
    direction = "asc" if args.get("dir") == "asc" else "desc"
    events = analysis.get("spike_intervals")
    if events is None:
        events = [event for event in (analysis.get("alert_events") or []) if event.get("is_spike")]
    newest_first = sorted(events, key=lambda event: api.instant_of(event.get("timestamp")), reverse=True)
    if sort == "timestamp":
        ordered = newest_first if direction == "desc" else list(reversed(newest_first))
    else:
        def value(event):
            try:
                return float(event.get(sort))
            except (TypeError, ValueError):
                return float("-inf")
        ordered = sorted(newest_first, key=value, reverse=(direction == "desc"))          # Stable: ties stay newest first.
    table = _cut(ordered, _page_number(args.get("page")), _rows_choice(args.get("rows"), SPIKE_ROWS))
    table.update({
        "kind": "spikes", "anchor": "spike-intervals", "show": "all", "sort": sort, "dir": direction, "default_rows": SPIKE_ROWS,
        "default_sort": "timestamp", "filters": (), "columns": SPIKE_COLUMNS, "noun": "jump", "every": len(events),
    })
    return table


def link(endpoint: str, account_number: str, table: dict, **changes) -> str:
    """The address of the same table with something changed. What is left at its default is left out."""
    state = {"show": table["show"], "sort": table["sort"], "dir": table["dir"], "rows": table["per_page"], "page": table["page"]}
    state.update(changes)
    values = {"account_number": account_number}
    if state["show"] != "all":
        values["show"] = state["show"]
    if state["sort"] != table["default_sort"] or state["dir"] != "desc":
        values["sort"], values["dir"] = state["sort"], state["dir"]
    if state["rows"] != table["default_rows"]:
        values["rows"] = state["rows"]
    if int(state["page"] or 1) > 1:
        values["page"] = int(state["page"])
    return url_for(endpoint, **values) + "#" + table["anchor"]


def sort_link(endpoint: str, account_number: str, table: dict, key: str) -> str:
    """A column heading: a new column starts highest or newest first; the same column again reverses."""
    direction = "asc" if (table["sort"] == key and table["dir"] == "desc") else "desc"
    return link(endpoint, account_number, table, sort=key, dir=direction, page=1)


def aria_sort(table: dict, key: str) -> str:
    if table["sort"] != key:
        return "none"
    return "descending" if table["dir"] == "desc" else "ascending"
