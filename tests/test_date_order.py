"""Days and readings are listed in true date order unless the page says it is sorted another way.

The data here deliberately crosses a year end, several month ends and the autumn clock change,
where sorting the text of a date or time goes wrong.
"""
import os
import re
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

import app
from test_app import configure_tmp_paths, sign_in

TZ = "America/New_York"
# Local days with readings: late December, across New Year, a February day, and the clock-change weekend.
DAYS = ["2023-12-30", "2023-12-31", "2024-01-01", "2024-01-02", "2024-02-10", "2024-11-02", "2024-11-03", "2024-11-04"]


def add_readings(account_number="acct-1"):
    """Quiet days with one sharp overnight jump each, so every day has a flagged interval."""
    account = app.save_account_profile(account_number, display_name="Winterberry Lane")
    rows = []
    for day in DAYS:
        start = pd.Timestamp(day, tz=TZ)
        end = pd.Timestamp(day, tz=TZ) + pd.Timedelta(days=1)
        moment = start
        while moment < end:
            # 1:30 a.m. local jumps to 6 kW. On 3 November 1:30 happens twice; both are loud.
            loud = moment.hour == 1 and moment.minute == 30
            rows.append((account["id"], int(moment.timestamp()), 900, 1500.0 if loud else 75.0, "test.csv", "2026-01-01T00:00:00Z"))
            moment = (moment.tz_convert("UTC") + pd.Timedelta(minutes=15)).tz_convert(TZ)
    with app.get_db_connection() as conn:
        for row in rows:
            conn.execute(
                "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, ?, ?, ?, ?)", row)
        conn.commit()
    return account


def page(tmp_path, monkeypatch, path):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    add_readings()
    client = app.web_app.test_client()
    sign_in(client)
    response = client.get(path, query_string={"account_number": "acct-1"})
    assert response.status_code == 200
    return response.get_data(as_text=True)


def sortable_headings(html, attribute):
    """(sort key, heading text, aria-sort) for each column heading that sorts its table."""
    return [(key, text, state) for state, key, text in re.findall(
        rf'<th[^>]*aria-sort="(\w+)"><a class="sort-header" data-{attribute}="([\w_]+)" href="[^"]+">([^<]+)</a></th>', html)]


def test_the_day_table_is_newest_first_and_sorts_from_its_headings(tmp_path, monkeypatch):
    html = page(tmp_path, monkeypatch, "/days")

    listed = re.findall(r'<tr\s+class="day-row[^"]*"\s+data-date="(\d{4}-\d{2}-\d{2})"', html)
    assert listed == sorted(DAYS, reverse=True)              # 2024-11-04 … 2024-01-01, 2023-12-31, 2023-12-30.
    # Sorting is by clicking a column heading. Only the Day column starts in charge, newest first.
    assert sortable_headings(html, "day-sort") == [
        ("date", "Day", "descending"), ("total", "kWh", "none"), ("night", "Night kW", "none"), ("peak", "Peak kW", "none"),
        ("alerts", "Alerts", "none"), ("noteCount", "Notes", "none"), ("severity", "Flag", "none")]
    assert 'id="day-sort"' not in html and "Newest day first. Click a column heading" in html


def test_flagged_jumps_are_newest_first_by_the_moment_they_happened(tmp_path, monkeypatch):
    html = page(tmp_path, monkeypatch, "/alerts")

    assert sortable_headings(html, "spike-sort") == [
        ("previous_kw", "From kW", "none"), ("timestamp", "To", "descending"), ("kw", "To kW", "none"),
        ("delta_kw", "Change", "none"), ("excess_kw", "Above normal", "none")]
    assert 'id="spike-sort"' not in html
    # The page no longer carries every jump as data. The order is decided on the server.
    assert "spike-interval-data" not in html
    _account, analysis = app.build_account_view("acct-1", app.alert_rules.for_account(app, "acct-1"))
    data = app.table_pages.spikes(app, analysis, {"rows": "all"})["rows"]
    moments = [pd.Timestamp(event["timestamp"]).timestamp() for event in data]
    assert len(moments) >= len(DAYS) and moments == sorted(moments, reverse=True)
    # The clock-change night has 1:30 a.m. twice: daylight time first, then standard time an hour later.
    night = [event["timestamp"] for event in data if event["date"] == "2024-11-03"]
    assert night == ["2024-11-03T01:30:00-05:00", "2024-11-03T01:30:00-04:00"]
    # The table on the page is in that same order.
    assert html.index("November 4th, 2024") < html.index("November 2nd, 2024") < html.index("February 10th, 2024") < html.index("December 31st, 2023")


def test_readings_are_put_in_order_by_moment_not_by_their_text():
    events = [
        {"timestamp": stamp, "is_spike": True, "previous_kw": 0.3, "delta_kw": delta, "kw": 6.0, "date": stamp[:10]}
        for stamp, delta in [
            ("2023-12-31T23:45:00-05:00", 9.0), ("2024-01-01T00:15:00-05:00", 1.0), ("2024-03-10T03:00:00-04:00", 5.0),
            ("2024-03-10T01:45:00-05:00", 2.0), ("2024-11-03T01:15:00-05:00", 7.0), ("2024-11-03T01:45:00-04:00", 3.0),
        ]
    ]

    ordered = [event["timestamp"] for event in app.build_spike_intervals(events)]

    assert ordered == [
        "2024-11-03T01:15:00-05:00", "2024-11-03T01:45:00-04:00", "2024-03-10T03:00:00-04:00",
        "2024-03-10T01:45:00-05:00", "2024-01-01T00:15:00-05:00", "2023-12-31T23:45:00-05:00",
    ]
    assert ordered != sorted(ordered, reverse=True)          # Sorting the text puts 1:45 daylight time after 1:15 standard time.
    assert app.instant_of("2024-11-03T01:45:00-04:00") < app.instant_of("2024-11-03T01:15:00-05:00")
    assert app.instant_of(None) == app.instant_of("") == app.instant_of("not a time") == float("-inf")


def test_the_jumps_shown_for_one_day_carry_their_real_time(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    add_readings()
    frame = app.load_intervals_from_db("acct-1", TZ)

    jumps = app.find_top_jumps(frame, pd.Timestamp("2024-11-03").date())

    assert jumps and all(pd.Timestamp(jump["timestamp"]).tzinfo is not None for jump in jumps)
    # The page sorts these by "timestamp". Their display text alone ("1:30 a.m.") cannot be put in order.
    assert {jump["timestamp"] for jump in jumps} >= {"2024-11-03T01:30:00-04:00", "2024-11-03T01:30:00-05:00"}


def test_saved_reports_are_newest_first_by_when_they_were_made_not_by_name(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.ensure_data_dirs()
    names = [
        "zebra-history-20231231-235959-000001-aaaaaaaa.csv",          # Oldest, though last in the alphabet.
        "alpha-history-20240101-000001-000001-bbbbbbbb.csv",
        "alpha-history-20240101-000001-000001-bbbbbbbb.json",
        "middle-vs-other-20240215-120000-000001-cccccccc.md",
        "combined-history-20241103-013000-000001-dddddddd.csv",       # Newest.
    ]
    for name in names:
        (app.OUTPUT_DIR / name).write_text("x")
    undated = app.OUTPUT_DIR / "notes-export.csv"                     # No time in the name: the file's own time is used.
    undated.write_text("x")
    made = datetime(2024, 6, 1, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(undated, (made, made))

    listed = app.list_report_files()

    assert listed == [
        "combined-history-20241103-013000-000001-dddddddd.csv", "notes-export.csv",
        "middle-vs-other-20240215-120000-000001-cccccccc.md",
        "alpha-history-20240101-000001-000001-bbbbbbbb.json", "alpha-history-20240101-000001-000001-bbbbbbbb.csv",
        "zebra-history-20231231-235959-000001-aaaaaaaa.csv",
    ]
    assert listed != sorted(names + ["notes-export.csv"], reverse=True)   # What sorting the names gave before.
    assert app.list_report_files(limit=2) == listed[:2]


def test_a_new_report_takes_its_place_at_the_top(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.ensure_data_dirs()
    earlier = app.build_output_path(app.Path("zzz-history.xml"))
    earlier.write_text("x")
    time.sleep(0.002)
    later = app.build_output_path(app.Path("aaa-history.xml"))
    later.write_text("x")

    assert app.list_report_files() == [later.name, earlier.name]


def test_the_daily_summary_and_exports_run_oldest_to_newest(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    add_readings()

    _frame, summary, _baseline, _events = app.analyze_history_store(
        account_number="acct-1", tz_name=TZ, night_start_str="00:00", night_end_str="05:00", min_night_kw=1.0, night_multiplier=1.8)

    assert [str(day) for day in summary.index] == DAYS       # A printed or exported record reads forward in time.
    # 3 November has 25 hours of readings and still counts as one day, in its place.
    assert summary.index.is_monotonic_increasing and len(summary) == len(DAYS)


def test_customer_notes_are_newest_day_first(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-1", display_name="Winterberry Lane")
    app.add_account_access_email("acct-1", "owner@example.com", access_level="Manager")
    for day in ("2024-01-02", "2023-12-31", "2024-11-03", "2024-02-10"):
        app.add_customer_account_note("acct-1", customer, day, f"Note for {day}")

    assert [note["note_date"] for note in app.list_account_notes("acct-1")] == ["2024-11-03", "2024-02-10", "2024-01-02", "2023-12-31"]


def test_the_jumps_table_and_question_box_work_on_pages_without_the_day_inspector():
    """The page script used to stop as soon as it found no day inspector, which left the jumps
    table on Alerts and the question box on Ask without their controls."""
    script = (app.STATIC_DIR / "app.js").read_text()
    setup = script[script.index('const root = document.getElementById("day-detail-root");'):]
    # The jumps table is now links from the server and needs no script at all; the question box still does.
    before_wiring = setup[:setup.index("if (loadTestInterval) {")]
    assert not re.search(r"if \(!root\) \{\s*return;", before_wiring)
    assert "if (root) {\n    renderDetail(initialDetail);" in script and "root?.dataset.accountNumber" in script
