"""Weekly, monthly and yearly reports: calendar periods in the home's time zone, with gaps shown, not hidden."""
import re
from datetime import date

import pandas as pd
import pytest
from lxml import html as lxml_html

import app
import period_reports
from test_app import configure_tmp_paths, customer_sign_in, sign_in
from test_app import authorize_account


def days(first, last, kwh=10.0, flagged=()):
    span = pd.date_range(first, last, freq="D")
    return [{"date": day.date().isoformat(), "total_kwh": kwh, "max_kw": 1.0 + day.day / 100, "suspicious": day.date().isoformat() in flagged} for day in span]


def test_a_week_runs_sunday_to_saturday_across_months_and_years():
    assert period_reports.bounds("week", date(2024, 1, 3)) == (date(2023, 12, 31), date(2024, 1, 6))        # Wednesday.
    assert period_reports.bounds("week", date(2023, 12, 31)) == (date(2023, 12, 31), date(2024, 1, 6))      # The Sunday itself.
    assert period_reports.bounds("week", date(2024, 1, 6)) == (date(2023, 12, 31), date(2024, 1, 6))        # The Saturday.
    assert period_reports.bounds("month", date(2024, 2, 10)) == (date(2024, 2, 1), date(2024, 2, 29))       # Leap year.
    assert period_reports.bounds("year", date(2024, 7, 4)) == (date(2024, 1, 1), date(2024, 12, 31))
    assert period_reports.label("week", date(2023, 12, 31), date(2024, 1, 6)) == "December 31st, 2023 to January 6th, 2024"
    assert period_reports.label("week", date(2024, 2, 11), date(2024, 2, 17)) == "February 11th, 2024 to February 17th, 2024"
    assert period_reports.label("week", date(2024, 2, 25), date(2024, 3, 2)) == "February 25th, 2024 to March 2nd, 2024"
    assert period_reports.label("month", date(2024, 2, 1), date(2024, 2, 29)) == "February 2024"


def test_months_total_only_what_was_measured_and_say_when_days_are_missing():
    rows = days("2023-12-20", "2024-01-31") + days("2024-02-01", "2024-02-10", kwh=30.0, flagged=("2024-02-03", "2024-02-04"))

    report = period_reports.build(rows, "month")

    assert [item["label"] for item in report["periods"]] == ["February 2024", "January 2024", "December 2023"]      # Newest first.
    february, january, december = report["periods"]
    assert (january["days_measured"], january["days_in_period"], january["complete"], january["total_kwh"]) == (31, 31, True, 310.0)
    assert (december["days_measured"], december["days_in_period"], december["complete"], december["total_kwh"]) == (12, 31, False, 120.0)
    assert (february["days_measured"], february["days_in_period"], february["complete"]) == (10, 29, False)
    assert february["total_kwh"] == 300.0 and february["average_kwh"] == 30.0 and february["flagged_days"] == 2
    # Change is by the average day, so ten days of February are compared fairly with all of January.
    assert february["change_pct"] == 200.0 and january["change_pct"] == 0.0 and december["change_pct"] is None
    assert report["incomplete"] == 2


def test_change_is_blank_when_the_period_before_has_no_readings():
    report = period_reports.build(days("2024-01-01", "2024-01-31") + days("2024-03-01", "2024-03-31", kwh=20.0), "month")
    assert [(item["label"], item["change_pct"]) for item in report["periods"]] == [("March 2024", None), ("January 2024", None)]


def test_weeks_and_years_split_at_the_right_midnight():
    rows = days("2023-12-28", "2024-01-08")

    weeks = period_reports.build(rows, "week", "start", "asc")["periods"]
    years = period_reports.build(rows, "year")["periods"]

    assert [(week["label"], week["days_measured"], week["complete"]) for week in weeks] == [
        ("December 24th, 2023 to December 30th, 2023", 3, False), ("December 31st, 2023 to January 6th, 2024", 7, True), ("January 7th, 2024 to January 13th, 2024", 2, False)]
    assert [(year["label"], year["days_measured"], year["days_in_period"]) for year in years] == [("2024", 8, 366), ("2023", 4, 365)]


def test_any_column_sorts_either_way_and_ties_stay_newest_first():
    rows = days("2024-01-01", "2024-01-31") + days("2024-02-01", "2024-02-29") + days("2024-03-01", "2024-03-31", kwh=5.0)

    by_total = [item["label"] for item in period_reports.build(rows, "month", "total_kwh", "desc")["periods"]]
    lowest = [item["label"] for item in period_reports.build(rows, "month", "total_kwh", "asc")["periods"]]
    by_average = [item["label"] for item in period_reports.build(rows, "month", "average_kwh", "desc")["periods"]]

    assert by_total == ["January 2024", "February 2024", "March 2024"] and lowest == ["March 2024", "February 2024", "January 2024"]
    assert by_average == ["February 2024", "January 2024", "March 2024"]           # Equal averages: newest first.
    assert period_reports.clean("decade", "whatever", "sideways") == ("month", "start", "desc")
    assert period_reports.build([], "week")["periods"] == []


@pytest.fixture
def home(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "off"})
    account = app.save_account_profile("acct-1", display_name="Winterberry Lane")
    with app.get_db_connection() as conn:
        # Hourly readings of 1 kW from 30 Oct to 5 Nov 2024 Eastern: the week the clocks go back.
        moment = pd.Timestamp("2024-10-30", tz="America/New_York")
        end = pd.Timestamp("2024-11-06", tz="America/New_York")
        while moment < end:
            conn.execute(
                "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, 3600, 1000, 'x.csv', '2024-12-01T00:00:00')",
                (account["id"], int(moment.timestamp())))
            moment = (moment.tz_convert("UTC") + pd.Timedelta(hours=1)).tz_convert("America/New_York")
        conn.commit()
    client = app.web_app.test_client()
    sign_in(client)
    return client


def table(client, period, **query):
    response = client.get(f"/period-report/{period}", query_string={"account_number": "acct-1", **query})
    assert response.status_code == 200
    document = lxml_html.fromstring(response.data)
    rows = [[re.sub(r"\s+", " ", cell.text_content()).strip() for cell in row.xpath("./td")] for row in document.xpath("//main//tbody/tr")]
    return document, rows


def test_the_pages_show_each_period_with_its_coverage(home):
    _doc, months = table(home, "month")
    assert [row[:4] + row[5:] for row in months] == [                    # Everything but the flagged-days column.
        ["November 2024 Incomplete", "121.0", "24.2 kWh", "1.0 kW", "5 of 30", "+0.8%", "November 3rd, 2024 · 25.0 kWh"],
        ["October 2024 Incomplete", "48.0", "24.0 kWh", "1.0 kW", "2 of 31", "-", "October 30th, 2024 · 24.0 kWh"],
    ]
    # The 25-hour day when the clocks go back is one day with 25 kWh, in its own week.
    _doc, weeks = table(home, "week", sort="start", dir="asc")
    assert [(row[0], row[1], row[5]) for row in weeks] == [("October 27th, 2024 to November 2nd, 2024 Incomplete", "96.0", "4 of 7"), ("November 3rd, 2024 to November 9th, 2024 Incomplete", "73.0", "3 of 7")]
    document, years = table(home, "year")
    assert years[0][0] == "2024 Incomplete" and years[0][5] == "7 of 366"
    assert "Nothing is estimated for days without readings." in document.text_content()


def test_headings_sort_and_the_menu_has_a_reports_group(home):
    document, _rows = table(home, "month", sort="total_kwh", dir="desc")

    assert document.xpath('//th[@aria-sort="descending"]/a/text()') == ["kWh"]
    links = document.xpath('//thead//a[contains(@class, "sort-header")]/@href')
    assert any("sort=total_kwh" in link and "dir=asc" in link for link in links)          # The same heading again reverses it.
    assert any("sort=start" in link and "dir=desc" in link for link in links)
    menu = [re.sub(r"\s+", " ", item).strip() for item in document.xpath('//nav[@aria-label="Main menu"]//a/span/text()')]
    start = menu.index("Daily")
    assert menu[start:start + 5] == ["Daily", "Weekly", "Monthly", "Yearly", "Compare"]
    assert document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current="page"]/span/text()') == ["Monthly"]
    assert "Household Guide" not in menu and "Ask" not in menu


def test_a_wrong_period_or_someone_elses_home_is_refused(home):
    assert home.get("/period-report/decade", query_string={"account_number": "acct-1"}).status_code == 404
    assert home.get("/period-report/month", query_string={"account_number": "no-such-home"}).status_code == 404
    authorize_account("acct-2", email="owner@example.com")
    customer = app.web_app.test_client()
    customer_sign_in(customer)
    assert customer.get("/period-report/month", query_string={"account_number": "acct-1"}).status_code == 302
    assert customer.get("/period-report/month", query_string={"account_number": "acct-2"}).status_code == 200


def test_the_household_guide_is_off_everywhere_unless_switched_on(home):
    query = {"account_number": "acct-1"}
    day = home.get("/day-report", query_string={**query, "date": "2024-11-03"}).get_data(as_text=True)
    assert "Household Guide" not in day and "/ask?" not in day
    staff = home.get("/ask", query_string=query, follow_redirects=False)
    assert staff.status_code == 302 and staff.headers["Location"].endswith("/?account_number=acct-1")
    authorize_account("acct-1", email="owner@example.com")
    customer = app.web_app.test_client()
    customer_sign_in(customer)
    asked = customer.get("/customer/ask", query_string=query, follow_redirects=False)
    assert asked.status_code == 302 and "/customer?account_number=acct-1" in asked.headers["Location"]
    for path in ("/customer", "/customer/days", "/customer/notes", "/customer/inventory"):
        assert b"Household Guide" not in customer.get(path, query_string=query).data, path
    assert customer.post("/api/household-assistant", json={**query, "question": "What happened?"}).status_code == 404


def test_a_days_page_hands_the_household_guide_its_date(home, monkeypatch):
    monkeypatch.setenv("POWER_HOUSEHOLD_GUIDE", "1")
    day = home.get("/day-report", query_string={"account_number": "acct-1", "date": "2024-11-03"}).get_data(as_text=True)
    assert "/ask?account_number=acct-1&amp;date=2024-11-03" in day and "Ask the Household Guide" in day

    guide = lxml_html.fromstring(home.get("/ask", query_string={"account_number": "acct-1", "date": "2024-11-03"}).data)
    assert guide.xpath('//input[@id="household-question-date"]/@value') == ["2024-11-03"]
    assert guide.xpath('string(//textarea[@id="household-question"])') == "What happened on 2024-11-03?"
    assert guide.xpath('string(//header[contains(@class, "app-topbar")]//h1)').strip() == "Household Guide"
    for odd in ("<script>", "2024-11-3", "not-a-date!", ""):
        plain = lxml_html.fromstring(home.get("/ask", query_string={"account_number": "acct-1", "date": odd}).data)
        assert plain.xpath('//input[@id="household-question-date"]/@value') == [""] and plain.xpath('string(//textarea[@id="household-question"])') == ""
