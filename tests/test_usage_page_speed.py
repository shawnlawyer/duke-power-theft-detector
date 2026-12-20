"""Usage pages stay quick however long a home's history is.

Three things are covered:

1. The daily table and the spike table send one page of rows. Sorting, filtering and paging are
   links, decided on the server.
2. A home's analysis is worked out once and reused until its readings or its rules change.
3. A page opened without naming a home goes to the home the person would land on anyway.
"""
import os
import re
import time
from datetime import date, timedelta

import pandas as pd
import pytest
from lxml import html as lxml_html

import analysis_cache
import app
import day_report
import table_pages
from test_access_control import commission_sign_in, nc_account
from test_app import authorize_account, bootstrap_staff, configure_tmp_paths, customer_sign_in, sign_in

TZ = "America/New_York"
DAYS = 130
FIRST_DAY = "2024-01-01"


def add_history(account_number="acct-1", days=DAYS, owner="owner@example.com", loud_step=10.0):
    """Quiet days with one jump at 1:30 a.m. that is a little larger each day, so every order can be told apart."""
    authorize_account(account_number, email=owner)
    account = app.find_account(account_number)
    rows = []
    for index in range(days):
        day = date.fromisoformat(FIRST_DAY) + timedelta(days=index)
        start = int(pd.Timestamp(day.isoformat(), tz=TZ).timestamp())
        end = int(pd.Timestamp((day + timedelta(days=1)).isoformat(), tz=TZ).timestamp())
        for position, epoch in enumerate(range(start, end, 900)):
            loud = position == 6                                    # 1:30 a.m.
            busy_night = index % 5 == 0 and 8 <= position < 16      # Every fifth night, 2 to 4 a.m. stays high: a flagged day.
            wh = 500.0 + loud_step * index if loud else (420.0 if busy_night else 75.0 + (index % 7))
            rows.append((int(account["id"]), epoch, 900, wh, "test.csv", "2026-01-01T00:00:00Z"))
    with app.get_db_connection() as conn:
        conn.copy_rows("interval_readings", ("account_id", "start_epoch", "duration_s", "wh", "source_path", "imported_at"), rows)
        conn.commit()
    return account


@pytest.fixture
def site(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    analysis_cache.clear()
    add_history()
    owner = app.get_customer_user_by_email("owner@example.com")
    for day in ("2024-02-03", "2024-04-20"):
        app.add_customer_account_note("acct-1", owner, day, "The heat was on all night.")
    staff = app.web_app.test_client()
    sign_in(staff)
    return staff


def get(client, path, **query):
    response = client.get(path, query_string={"account_number": "acct-1", **query})
    assert response.status_code == 200, (path, query, response.status_code)
    return response, lxml_html.fromstring(response.data)


def listed_days(document):
    return [row.get("data-date") for row in document.xpath('//tbody[@data-day-table-body]/tr[@data-date]')]


def status(document):
    return document.xpath('string(//*[@class="table-paging-status"])').strip()


def analysis_for(account_number="acct-1"):
    _account, analysis = app.build_account_view(account_number, app.alert_rules.for_account(app, account_number))
    return analysis


# ---------------------------------------------------------------------------------------------
# 1. One page of rows
# ---------------------------------------------------------------------------------------------


def test_the_daily_table_sends_fifty_days_not_all_of_them(site):
    response, document = get(site, "/days")
    days = listed_days(document)
    every = sorted((str(row["date"]) for row in analysis_for()["summary_rows"]), reverse=True)
    assert len(every) == DAYS and days == every[:50]                       # Newest first, the first fifty.
    assert status(document) == f"1-50 of {DAYS} days"
    assert "2024-02-15" not in response.get_data(as_text=True)             # A day further back is not on this page in any form.
    assert document.xpath('//a[@rel="next"]/@href') == ["/days?account_number=acct-1&page=2#day-explorer"]
    assert document.xpath('//span[@aria-disabled="true"]/text()') == ["Previous"]
    assert document.xpath('//h2/text()')[0].strip() == f"{DAYS} measured days"


def test_the_page_does_not_grow_with_the_history(site):
    add_history("short", days=60, owner="short@example.com")
    add_history("long", days=240, owner="long@example.com")
    for path in ("/days", "/alerts"):
        short = len(site.get(path, query_string={"account_number": "short"}).data)
        long = len(site.get(path, query_string={"account_number": "long"}).data)
        assert abs(long - short) < 1500, (path, short, long)               # Four times the history, the same page.
        assert long < 120_000, (path, long)


def test_previous_and_next_walk_through_every_day_once(site):
    seen, page, last_status = [], 1, ""
    while True:
        _response, document = get(site, "/days", page=page)
        seen += listed_days(document)
        last_status = status(document)
        if not document.xpath('//a[@rel="next"]'):
            break
        page += 1
    assert page == 3 and last_status == f"101-{DAYS} of {DAYS} days"
    assert len(seen) == DAYS == len(set(seen)) and seen == sorted(seen, reverse=True)
    _response, document = get(site, "/days", page=3)
    assert document.xpath('//a[@rel="prev"]/@href') == ["/days?account_number=acct-1&page=2#day-explorer"]
    # A page past the end is the last page, not an empty one.
    assert listed_days(get(site, "/days", page=99)[1]) == listed_days(document)


@pytest.mark.parametrize("rows, expected", [("25", 25), ("50", 50), ("100", 100), ("all", DAYS), ("7", 50), ("", 50), ("lots", 50), ("-25", 50)])
def test_rows_per_page_is_one_of_the_choices(site, rows, expected):
    _response, document = get(site, "/days", rows=rows)
    assert len(listed_days(document)) == expected
    chosen = document.xpath('//select[@name="rows"]/option[@selected]/@value')
    assert chosen == [rows if rows in ("25", "50", "100", "all") else "50"]


def test_a_column_heading_sorts_on_the_server_and_a_second_click_reverses(site):
    _response, document = get(site, "/days")
    headings = {a.text: a.get("href") for a in document.xpath('//thead//a[@class="sort-header"]')}
    assert headings["kWh"] == "/days?account_number=acct-1&sort=total&dir=desc#day-explorer"
    assert headings["Day"] == "/days?account_number=acct-1&sort=date&dir=asc#day-explorer"      # Already newest first: the next click is oldest first.
    assert document.xpath('//th[@aria-sort="descending"]/a/text()') == ["Day"]

    rows = analysis_for()["summary_rows"]
    _response, by_energy = get(site, "/days", sort="total", dir="desc", rows="all")
    assert listed_days(by_energy) == day_report.ordered_dates(rows, "total", "desc")
    totals = [float(cell) for cell in by_energy.xpath('//tbody[@data-day-table-body]/tr/td[2]/span/text()')]
    assert totals == sorted(totals, reverse=True) and totals[0] > totals[-1]
    assert by_energy.xpath('//th[@aria-sort="descending"]/a/text()') == ["kWh"]
    again = {a.text: a.get("href") for a in by_energy.xpath('//thead//a[@class="sort-header"]')}["kWh"]
    assert again == "/days?account_number=acct-1&sort=total&dir=asc&rows=all#day-explorer"
    _response, lowest_first = get(site, "/days", sort="total", dir="asc", rows="all")
    assert listed_days(lowest_first) == day_report.ordered_dates(rows, "total", "asc")
    assert lowest_first.xpath('//th[@aria-sort="ascending"]/a/text()') == ["kWh"]


def test_a_days_report_steps_in_the_order_the_table_is_in(site):
    _response, document = get(site, "/days", sort="peak", dir="asc")
    first = document.xpath('//tbody[@data-day-table-body]//a[@data-day-report]')[0]
    assert first.get("href") == f"/day-report?account_number=acct-1&date={listed_days(document)[0]}&sort=peak&dir=asc"
    report = site.get(first.get("href"))
    assert report.status_code == 200 and f"Day 1 of {DAYS}, lowest highest reading first" in report.get_data(as_text=True)
    # In the usual order the links say so too, so the report and the table can never disagree.
    plain = get(site, "/days")[1].xpath('//tbody[@data-day-table-body]//a[@data-day-report]/@href')[0]
    assert plain.endswith("&sort=date&dir=desc")


def test_the_filters_are_links_and_choose_on_the_server(site):
    rows = analysis_for()["summary_rows"]
    flagged = sorted((str(row["date"]) for row in rows if row["suspicious"]), reverse=True)
    quiet = sorted((str(row["date"]) for row in rows if not row["suspicious"]), reverse=True)
    assert flagged and quiet and len(flagged) + len(quiet) == DAYS

    _response, document = get(site, "/days", sort="total", dir="asc", page=2)
    chips = {a.text: a.get("href") for a in document.xpath('//a[@data-day-filter]')}
    # A filter keeps the order and goes back to the first page.
    assert chips == {
        "All": "/days?account_number=acct-1&sort=total&dir=asc#day-explorer",
        "Flagged": "/days?account_number=acct-1&show=flagged&sort=total&dir=asc#day-explorer",
        "With notes": "/days?account_number=acct-1&show=notes&sort=total&dir=asc#day-explorer",
        "Unflagged": "/days?account_number=acct-1&show=quiet&sort=total&dir=asc#day-explorer",
    }
    assert document.xpath('//a[@data-day-filter][@aria-current="true"]/text()') == ["All"]

    for show, expected in (("flagged", flagged), ("quiet", quiet), ("notes", ["2024-04-20", "2024-02-03"])):
        _response, filtered = get(site, "/days", show=show, rows="all")
        assert listed_days(filtered) == expected, show
        assert status(filtered) == f"1-{len(expected)} of {len(expected)} day{'s' if len(expected) != 1 else ''}"
        assert len(filtered.xpath('//a[@data-day-filter][@aria-current="true"]')) == 1
        # The heading still counts every measured day, whatever is on show.
        assert filtered.xpath('//h2/text()')[0].strip() == f"{DAYS} measured days"
    # The notes marker still opens that day's notes.
    assert get(site, "/days", show="notes")[1].xpath('//button[@class="note-marker"]/@data-note-date') == ["2024-04-20", "2024-02-03"]
    # A choice the table does not have is the whole table.
    assert len(listed_days(get(site, "/days", show="everything", rows="all")[1])) == DAYS


def test_the_rows_form_keeps_the_filter_and_the_order(site):
    _response, document = get(site, "/days", show="flagged", sort="night", dir="asc", page=2, rows=25)
    form = document.xpath('//form[.//select[@name="rows"]]')[0]
    assert form.get("method") == "get" and form.get("action") == "/days#day-explorer"
    assert {field.get("name"): field.get("value") for field in form.xpath('.//input[@type="hidden"]')} == {
        "account_number": "acct-1", "show": "flagged", "sort": "night", "dir": "asc"}                 # Not the page: a new size starts at the top.
    assert form.xpath('.//select[@data-auto-submit]') and form.xpath('.//button[@data-auto-submit-button]/text()') == ["Show"]
    # With scripts on, choosing a size sends the form and the Show button is put away.
    css = (app.STATIC_DIR / "hew-design.css").read_text()
    assert ".hew-app .table-rows [data-auto-submit-button][hidden] { display: none !important; }" in css
    assert 'select[data-auto-submit]' in (app.STATIC_DIR / "app.js").read_text()


def test_the_spike_table_sends_twenty_five_jumps_and_sorts_on_the_server(site):
    response, document = get(site, "/alerts")
    html = response.get_data(as_text=True)
    every = table_pages.spikes(app, analysis_for(), {"rows": "all"})["rows"]
    total = len(every)
    assert total >= DAYS
    rows = document.xpath('//tbody[@id="spike-table-body"]/tr')
    assert len(rows) == 25 and status(document) == f"1-25 of {total} jumps"
    assert "spike-interval-data" not in html and "application/json" not in html.split("spike-table-body")[1].split("</section>")[0]
    assert [row.xpath("string(td[3])").strip() for row in rows] == [event["timestamp_label"] for event in every[:25]]
    assert document.xpath('//a[@rel="next"]/@href') == ["/alerts?account_number=acct-1&page=2#spike-intervals"]
    assert document.xpath('//th[@aria-sort="descending"]/a/text()') == ["To"]

    headings = {a.text: a.get("href") for a in document.xpath('//thead//a[@class="sort-header"]')}
    assert headings["Change"] == "/alerts?account_number=acct-1&sort=delta_kw&dir=desc#spike-intervals"
    _response, largest = get(site, "/alerts", sort="delta_kw", dir="desc")
    changes = [float(row.xpath("string(td[5])").replace("+", "").replace("kW", "")) for row in largest.xpath('//tbody[@id="spike-table-body"]/tr')]
    assert changes == sorted(changes, reverse=True) and changes[0] == max(float(event["delta_kw"]) for event in every)
    _response, smallest = get(site, "/alerts", sort="delta_kw", dir="asc", rows=50, page=2)
    changes = [float(row.xpath("string(td[5])").replace("+", "").replace("kW", "")) for row in smallest.xpath('//tbody[@id="spike-table-body"]/tr')]
    assert changes == sorted(changes) and status(smallest) == f"51-{min(100, total)} of {total} jumps"
    assert smallest.xpath('//a[@rel="prev"]/@href') == ["/alerts?account_number=acct-1&sort=delta_kw&dir=asc&rows=50#spike-intervals"]


@pytest.mark.parametrize("query", [
    {"sort": "password", "dir": "sideways"}, {"page": "-4"}, {"page": "many"}, {"rows": "1000000"}, {"sort": "", "dir": "", "page": "", "rows": ""},
])
def test_an_address_that_makes_no_sense_gets_the_usual_table(site, query):
    assert listed_days(get(site, "/days", **query)[1]) == listed_days(get(site, "/days")[1])
    usual = [row.text_content() for row in get(site, "/alerts")[1].xpath('//tbody[@id="spike-table-body"]/tr')]
    assert [row.text_content() for row in get(site, "/alerts", **query)[1].xpath('//tbody[@id="spike-table-body"]/tr')] == usual


def test_customers_get_the_same_tables_at_their_own_addresses(site):
    customer = app.web_app.test_client()
    customer_sign_in(customer)
    _response, document = get(customer, "/customer/days", show="flagged")
    assert all(href.startswith("/customer/days?account_number=acct-1") for href in document.xpath('//a[@data-day-filter]/@href | //thead//a/@href | //a[@rel="next"]/@href'))
    assert document.xpath('//form[.//select[@name="rows"]]/@action') == ["/customer/days#day-explorer"]
    assert len(listed_days(document)) == min(50, len([row for row in analysis_for()["summary_rows"] if row["suspicious"]]))
    _response, jumps = get(customer, "/customer/alerts", sort="kw", dir="asc")
    assert all(href.startswith("/customer/alerts?account_number=acct-1") for href in jumps.xpath('//thead//a/@href | //a[@rel="next"]/@href'))
    assert len(jumps.xpath('//tbody[@id="spike-table-body"]/tr')) == 25


def test_the_tables_need_no_script(site):
    script = (app.STATIC_DIR / "app.js").read_text()
    for gone in ("spike-interval-data", "renderSpikeIntervals", "applyDayExplorerState", "data-day-sort", "data-day-filter", "spike-page-size"):
        assert gone not in script, gone
    _response, document = get(site, "/days")
    assert not document.xpath('//main//table//button[@class="sort-header"]') and not document.xpath('//button[@data-day-filter]')


# ---------------------------------------------------------------------------------------------
# 2. The analysis is worked out once per unchanged home
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def counted(site, monkeypatch):
    """How many times the readings were read from the database and worked through."""
    calls = []
    real = app.load_intervals_from_db
    monkeypatch.setattr(app, "load_intervals_from_db", lambda *args, **kwargs: calls.append(kwargs.get("account_number") or (args[0] if args else None)) or real(*args, **kwargs))
    analysis_cache.clear()
    return calls


def analyse(account_number="acct-1", **rules):
    settings = {**app.alert_rules.for_account(app, account_number), **rules}
    return app.analyze_history_store(
        account_number, settings["tz"], settings["night_start"], settings["night_end"], settings["min_night_kw"], settings["night_multiplier"],
        rules.get("baseline_date"))


def same(left, right):
    return (left[0].equals(right[0]) and left[1].equals(right[1]) and left[2] == right[2] and left[3] == right[3])


def test_the_second_page_does_not_read_the_readings_again(site, counted):
    first = analyse()
    second = analyse()
    assert len(counted) == 1 and same(first, second)
    assert analysis_cache.stats == {"hits": 1, "misses": 1}
    # Whole pages too: five different usage pages, and still one reading of the history.
    for path in ("/", "/hourly", "/days", "/alerts", "/period-report/week"):
        get(site, path)
    assert len(counted) == 1


def test_what_a_page_does_to_its_copy_reaches_nobody_else(counted):
    frame, summary, _baseline, events = analyse()
    untouched = analyse()
    frame["kw"] = 0.0
    frame.drop(frame.index[:100], inplace=True)
    summary["total_kwh"] = -1.0
    events[0]["kw"] = "changed"
    events.clear()
    assert same(analyse(), untouched) and len(counted) == 1


def test_new_readings_are_seen_at_once(counted):
    before = analyse()
    account = app.find_account("acct-1")
    extra = int(pd.Timestamp((date.fromisoformat(FIRST_DAY) + timedelta(days=DAYS)).isoformat(), tz=TZ).timestamp())
    with app.get_db_connection() as conn:
        conn.execute("INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, 900, 80.0, 'more.csv', '2026-02-02T00:00:00Z')", (int(account["id"]), extra))
        conn.commit()
    after = analyse()
    assert len(counted) == 2 and len(after[0]) == len(before[0]) + 1 and len(after[1]) == len(before[1]) + 1
    assert same(analyse(), after) and len(counted) == 2


@pytest.mark.parametrize("change", ["one value", "two values swapped", "one reading removed", "all readings removed", "a length changed"])
def test_any_change_to_the_saved_readings_is_noticed(counted, change):
    """Including changes made straight in the database, which no part of the app would announce."""
    before = analyse()
    account_id = int(app.find_account("acct-1")["id"])
    day = int(pd.Timestamp("2024-03-01", tz=TZ).timestamp())
    quiet, loud = day + 4 * 900, day + 6 * 900                      # 1:00 a.m. (quiet) and 1:30 a.m. (the jump).
    with app.get_db_connection() as conn:
        value = lambda epoch: float(conn.execute("SELECT wh FROM interval_readings WHERE account_id = ? AND start_epoch = ?", (account_id, epoch)).fetchone()["wh"])
        if change == "one value":
            conn.execute("UPDATE interval_readings SET wh = wh + 1 WHERE account_id = ? AND start_epoch = ?", (account_id, quiet))
        elif change == "two values swapped":
            first, second = value(quiet), value(loud)
            assert first != second
            conn.execute("UPDATE interval_readings SET wh = ? WHERE account_id = ? AND start_epoch = ?", (second, account_id, quiet))
            conn.execute("UPDATE interval_readings SET wh = ? WHERE account_id = ? AND start_epoch = ?", (first, account_id, loud))
        elif change == "one reading removed":
            conn.execute("DELETE FROM interval_readings WHERE account_id = ? AND start_epoch = ?", (account_id, quiet))
        elif change == "all readings removed":
            conn.execute("DELETE FROM interval_readings WHERE account_id = ?", (account_id,))
        else:
            conn.execute("UPDATE interval_readings SET duration_s = 1800 WHERE account_id = ? AND start_epoch = ?", (account_id, quiet))
        conn.commit()
    after = analyse()
    assert len(counted) == 2 and not same(before, after)
    if change == "all readings removed":
        assert after[0].empty and after[1].empty and after[3] == []


def test_different_rules_are_different_answers(counted):
    usual = analyse()
    stricter = analyse(min_night_kw=0.01, night_multiplier=1.01)
    other_window = analyse(night_start="00:00", night_end="06:00")
    with_baseline = analyse(baseline_date="2024-02-01")
    assert len(counted) == 4
    assert not usual[1]["suspicious"].equals(stricter[1]["suspicious"]) or usual[2] != stricter[2] or not usual[1].equals(stricter[1])
    assert not usual[1]["night_avg_kw"].equals(other_window[1]["night_avg_kw"])
    # Each is kept under its own rules, and asking again reads nothing.
    assert same(analyse(), usual) and same(analyse(min_night_kw=0.01, night_multiplier=1.01), stricter)
    assert same(analyse(night_start="00:00", night_end="06:00"), other_window) and same(analyse(baseline_date="2024-02-01"), with_baseline)
    assert len(counted) == 4


def test_two_homes_do_not_share_an_answer(counted):
    add_history("acct-2", days=20, owner="second@example.com", loud_step=3.0)
    first, second = analyse("acct-1"), analyse("acct-2")
    assert len(first[1]) == DAYS and len(second[1]) == 20 and counted == ["acct-1", "acct-2"]
    assert same(analyse("acct-1"), first) and same(analyse("acct-2"), second) and len(counted) == 2


@pytest.mark.skipif(bool(os.getenv("POWER_TEST_POSTGRES_ADMIN_URL")), reason="Switches between two SQLite files.")
def test_two_databases_do_not_share_an_answer(counted, tmp_path, monkeypatch):
    here = analyse()
    monkeypatch.setattr(app, "DB_PATH", tmp_path / "elsewhere" / "power-history.db")
    add_history(days=12)                                            # The same account number, a different database, different readings.
    there = analyse()
    assert len(there[1]) == 12 and len(here[1]) == DAYS and len(counted) == 2


def test_only_a_few_homes_are_kept_and_none_for_long(counted, monkeypatch):
    for index in range(analysis_cache.MAX_HOMES + 2):
        add_history(f"home-{index}", days=3, owner=f"home{index}@example.com")
        analyse(f"home-{index}")
    assert len(analysis_cache._kept) == analysis_cache.MAX_HOMES
    newest = f"home-{analysis_cache.MAX_HOMES + 1}"
    before = len(counted)
    analyse(newest)
    assert len(counted) == before                                   # The newest is still kept.
    analyse("home-0")
    assert len(counted) == before + 1                               # The oldest was let go and is worked out again.

    real = time.monotonic
    monkeypatch.setattr(analysis_cache.time, "monotonic", lambda: real() + analysis_cache.MAX_AGE_SECONDS + 1)
    analyse(newest)
    assert len(counted) == before + 2                               # Too old to trust, whatever the fingerprint says.


def test_it_can_be_switched_off(counted, monkeypatch):
    monkeypatch.setenv("POWER_ANALYSIS_CACHE", "0")
    first, second = analyse(), analyse()
    assert len(counted) == 2 and same(first, second) and analysis_cache._kept == {}


def test_a_home_that_does_not_exist_is_handled_as_before(counted):
    assert analysis_cache.fingerprint(app, "nobody") is None and analysis_cache.fingerprint(app, "") is None
    frame, summary, baseline, events = analyse("nobody")
    assert frame.empty and summary.empty and baseline is None and events == []
    assert analysis_cache._kept == {}


def test_the_same_page_twice_is_the_same_page(site):
    analysis_cache.clear()
    strip = lambda response: re.sub(r'name="_csrf_token" value="[^"]+"|content="[^"]{20,}"', "", response.get_data(as_text=True))
    for path in ("/days", "/alerts", "/hourly"):
        first, second = site.get(path, query_string={"account_number": "acct-1"}), site.get(path, query_string={"account_number": "acct-1"})
        assert strip(first) == strip(second), path
    assert analysis_cache.stats["misses"] == 1 and analysis_cache.stats["hits"] >= 5


# ---------------------------------------------------------------------------------------------
# 3. A page opened without naming a home
# ---------------------------------------------------------------------------------------------

PAGES = ["/whats-normal", "/day-report", "/period-report/week", "/period-report/month", "/period-report/year", "/compare-homes",
         "/breaker-box", "/alert-rules", "/commission-review", "/setup"]


@pytest.mark.parametrize("path", PAGES)
def test_a_team_member_is_taken_to_the_home_they_would_land_on(site, path):
    answer = site.get(path)
    assert answer.status_code == 302 and answer.headers["Location"] == f"{path}?account_number=acct-1"
    assert site.get(answer.headers["Location"]).status_code == 200
    # An empty account in the address is the same as none.
    assert site.get(path, query_string={"account_number": "  "}).headers["Location"] == f"{path}?account_number=acct-1"


def test_everything_else_in_the_address_is_kept(site):
    answer = site.get("/day-report", query_string={"date": "2024-03-01", "sort": "total", "dir": "asc"})
    assert answer.headers["Location"] == "/day-report?date=2024-03-01&sort=total&dir=asc&account_number=acct-1"
    page = site.get(answer.headers["Location"])
    assert page.status_code == 200 and "March 1st, 2024" in page.get_data(as_text=True)


def test_the_last_home_opened_is_the_one(site):
    add_history("acct-2", days=4, owner="second@example.com")
    assert site.get("/whats-normal", query_string={"account_number": "acct-2"}).status_code == 200
    site.get("/", query_string={"account_number": "acct-2"})          # Opening a home remembers it.
    assert site.get("/whats-normal").headers["Location"] == "/whats-normal?account_number=acct-2"


def test_a_customer_is_taken_to_their_own_home_and_only_theirs(site):
    add_history("acct-2", days=4, owner="second@example.com")
    customer = app.web_app.test_client()
    customer_sign_in(customer)                                        # owner@example.com, who has acct-1 only.
    answer = customer.get("/whats-normal")
    assert answer.headers["Location"] == "/whats-normal?account_number=acct-1"
    assert customer.get(answer.headers["Location"]).status_code == 200
    # Naming someone else's home is refused exactly as before.
    refused = customer.get("/whats-normal", query_string={"account_number": "acct-2"})
    assert refused.status_code == 302 and "/customer" in refused.headers["Location"] and "acct-2" not in refused.headers["Location"]


def test_a_commission_reviewer_is_taken_to_a_home_in_their_state(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    analysis_cache.clear()
    nc_account("nc-home", email="nc@example.com")
    reviewer = app.web_app.test_client()
    commission_sign_in(reviewer)
    answer = reviewer.get("/whats-normal")
    assert answer.status_code == 302 and answer.headers["Location"] == "/whats-normal?account_number=nc-home"
    # A home outside their state is still refused when named.
    authorize_account("elsewhere", email="other@example.com")
    assert reviewer.get("/whats-normal", query_string={"account_number": "elsewhere"}).status_code == 403


def test_nothing_else_changes(site):
    # Signed out: the sign-in page, as before.
    assert "/login" in app.web_app.test_client().get("/whats-normal").headers["Location"]
    # Something that changes data is never sent on: it is refused or answered as before, not redirected to a home.
    posted = site.post("/alert-rules", data={})
    assert "account_number=acct-1" not in (posted.headers.get("Location") or "")
    # A data request (not a page) is answered as before.
    assert not (site.get("/api/day").headers.get("Location") or "").endswith("account_number=acct-1")


def test_with_no_homes_at_all_there_is_nowhere_to_go(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    sign_in(client)
    assert client.get("/whats-normal").status_code == 404
