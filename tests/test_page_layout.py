"""Each page holds one thing. The overview is statistics; the rest have pages of their own."""
import re

import pytest
from lxml import html as lxml_html

import app
from test_app import FIXTURE, authorize_account, configure_tmp_paths, customer_sign_in, sign_in


@pytest.fixture
def pages(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "Weather is off in this test."})
    history = tmp_path / "input" / "history.xml"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="Test Home")
    app.add_load_item("acct-1", "Electric water heater", 1, 4500, False)
    authorize_account("acct-1", email="owner@example.com")
    owner = app.get_customer_user_by_email("owner@example.com")
    app.add_customer_account_note("acct-1", owner, "2024-01-01", "Space heater in the garage overnight")
    staff, customer = app.web_app.test_client(), app.web_app.test_client()
    sign_in(staff)
    customer_sign_in(customer)

    def get(path, who="staff", **more):
        client = staff if who == "staff" else customer
        response = client.get(path, query_string={"account_number": "acct-1", **more})
        assert response.status_code == 200, path
        return lxml_html.fromstring(response.data), response.get_data(as_text=True)
    return get


def headings(document):
    return [re.sub(r"\s+", " ", heading.text_content()).strip() for heading in document.xpath("//main//section//h2")]


@pytest.mark.parametrize("path, who", [("/", "staff")])
def test_the_overview_is_statistics_and_the_rule_read_out_only(pages, path, who):
    document, html = pages(path, who)

    assert len(document.xpath('//main//section[contains(@class, "section-block")]')) == 3      # Record, read-out, where to look next.
    assert document.xpath('//*[contains(@class, "readout-strip")]') and document.xpath('//*[contains(@class, "dashboard-links")]//a')
    assert "What the current rules picked out" in html or "did not pick out anything" in html
    for gone in ("Median kilowatts by hour", "Heaviest hours", "Measured against inventory", "Largest tracked loads", "on this desk",
                 "Upload more history", "Interval-level jumps", "data-day-table-body", "Tell us what is in the house", "notes-block"):
        assert gone not in html, gone
    links = [link.get("href").split("?")[0] for link in document.xpath('//*[contains(@class, "dashboard-links")]//a')]
    prefix = "" if who == "staff" else "/customer"
    assert links == [f"{prefix}/alerts", f"{prefix}/days", f"{prefix}/hourly", f"{prefix}/notes"]


@pytest.mark.parametrize("path, who", [("/alerts", "staff"), ("/customer/alerts", "customer")])
def test_spike_intervals_is_a_page_of_its_own(pages, path, who):
    document, html = pages(path, who)

    assert headings(document) == ["Interval-level jumps"] and "data-spike-controls" in html
    assert "What the current rules picked out" not in html and "data-day-table-body" not in html
    if who == "staff":
        assert document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current="page"]/span/text()') == ["Spike intervals"]
    else:
        assert document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current]/span/text()') == ["Changes"]
        assert document.xpath('//nav[contains(@class, "section-tabs")]//a[@aria-current="page"]/text()') == ["Spike intervals"]
    assert document.xpath('string(//header[contains(@class, "app-topbar")]//h1)').strip() == "Spike intervals"


@pytest.mark.parametrize("path, who", [("/days", "staff"), ("/customer/days", "customer")])
def test_the_daily_report_is_the_list_of_days_and_nothing_else(pages, path, who):
    document, html = pages(path, who)

    assert len(document.xpath('//main//section[contains(@class, "section-block")]')) == 1 and "data-day-table-body" in html
    for gone in ("day-detail-root", "Day inspector", "All-on check", "load-test-interval", "notes-block", "Save note", "Interval-level jumps"):
        assert gone not in html, gone
    # Each day opens its own report. A day's notes sit behind the marker in its row.
    day_links = document.xpath('//tbody[@data-day-table-body]//a[contains(@class, "day-select")]/@href')
    assert day_links and all(link.startswith("/day-report?account_number=acct-1&date=") for link in day_links)
    assert document.xpath('//tbody[@data-day-table-body]//button[contains(@class, "note-marker") and @data-note-date="2024-01-01"]')
    assert "Space heater in the garage overnight" not in document.xpath("string(//main//section)")


def test_a_day_keeps_its_notes_and_the_appliance_check_behind_a_click(pages):
    for who in ("staff", "customer"):
        response_document, html = pages("/day-report", who, date="2024-01-01")
        notes = response_document.xpath('//*[@id="day-notes"]/details')[0]
        check = response_document.xpath('//*[@id="appliance-use"]/details')[0]
        assert notes.get("open") is None and check.get("open") is None
        assert "Notes for this day (1)" in notes.xpath("string(summary)") and "Space heater in the garage overnight" in notes.text_content()
        assert "Compare appliance use" in check.xpath("string(summary)") and check.xpath('.//select[@id="load-test-interval"]')
        assert check.xpath('.//input[contains(@class, "load-test-count") and @data-watts-each="4500.0"]')
        assert "All-on check" not in html and "Count what was running" not in html
        # The page hands the script that day's readings for the check.
        readings = app.json.loads(response_document.xpath('string(//script[@id="initial-day-detail"])'))
        assert readings["date"] == "2024-01-01" and [point["minute"] for point in readings["series"]["current"]] == [120, 180, 300]
        assert (len(notes.xpath('.//form[contains(@class, "notes-form")]')) == 1) == (who == "customer")       # As on the Notes page.


@pytest.mark.parametrize("path, who", [("/hourly", "staff"), ("/customer/hourly", "customer")])
def test_the_hourly_pattern_has_its_own_page_and_says_how_it_is_worked_out(pages, path, who):
    document, html = pages(path, who)

    assert headings(document) == ["A typical day in this home, hour by hour", "Reading this chart"]
    assert len(document.xpath('//ol[@class="hourly-columns"]/li')) == 24 and "See all hourly values" in html
    text = re.sub(r"\s+", " ", document.xpath("string(//main)"))
    assert "a 15-minute reading of 250 watt-hours is 1.0 kW" in text and "America/New_York" in text
    assert "lined up from lowest to highest and the middle one is taken" in text and "An hour with no readings shows n/a" in text


def test_the_explanation_matches_the_calculation():
    import pandas as pd
    # 250 Wh in 15 minutes is 1.0 kW, and the bar is the median of the hour's readings, in local time.
    stamps = pd.to_datetime(["2024-01-01 07:00", "2024-01-02 07:15", "2024-01-03 07:30"]).tz_localize("UTC").tz_convert("America/New_York")
    frame = pd.DataFrame({"start": stamps, "kw": [0.3, 0.4, 6.0]})
    profile = {row["hour"]: row["kw"] for row in app.compute_hourly_profile(frame)}
    assert (250 * 3600.0) / (900 * 1000.0) == 1.0
    assert profile[2] == 0.4 and profile[3] is None and len(profile) == 24      # 07:00 UTC is 2 a.m. Eastern; an empty hour is not filled in.


def test_the_night_hours_marked_follow_the_account_rules(pages):
    document, _html = pages("/hourly")
    marked = [row.xpath('string(.//*[contains(@class, "hourly-time")])').strip() for row in document.xpath('//ol[@class="hourly-columns"]/li[contains(@class, "overnight")]')]
    defaults = app.build_settings_defaults()
    start, end = int(str(defaults["night_start"])[:2]), int(str(defaults["night_end"])[:2])
    expected = [hour for hour in range(24) if (start <= hour < end if start < end else hour >= start or hour < end)]
    assert len(marked) == len(expected) and marked[0] == app.label_hour(expected[0])


@pytest.mark.parametrize("ask, setup, who", [("/ask", "/home-setup", "staff"), ("/customer/ask", "/customer/home-setup", "customer")])
def test_describing_the_house_is_separate_from_asking_about_it(pages, ask, setup, who, monkeypatch):
    monkeypatch.setenv("POWER_HOUSEHOLD_GUIDE", "1")       # Only reachable when switched back on.
    _doc, asking = pages(ask, who)
    document, describing = pages(setup, who)

    assert 'id="household-assistant"' in asking and 'id="household-onboarding"' not in asking
    assert 'id="household-onboarding"' in describing and 'id="household-assistant"' not in describing
    assert headings(document) == ["Tell us what is in the house"]
    assert document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current]')


def test_all_notes_live_on_the_notes_page(pages):
    for path, who in (("/notes", "staff"), ("/customer/notes", "customer")):
        assert "Space heater in the garage overnight" in pages(path, who)[1]


def test_the_menu_names_each_page(pages):
    document, _html = pages("/")
    labels = [label.strip() for label in document.xpath('//nav[@aria-label="Main menu"]//a/span/text()')]
    for name in ("Overview", "Spike intervals", "Daily", "Weekly", "Monthly", "Yearly", "Hourly pattern", "Notes", "What's in the house", "Inventory", "Breaker box"):
        assert name in labels, name
    assert "Alerts" not in labels and "Ask" not in labels and "Household Guide" not in labels
