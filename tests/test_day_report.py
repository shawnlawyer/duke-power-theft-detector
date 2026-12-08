"""The full report for one day: what was measured, what it amounts to, what its shape fits, and its record.

The report describes scale and pattern. It never states what caused the usage.
"""
import re

import pandas as pd
import pytest

import app
import day_insight
import day_report
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in

TZ = "America/New_York"


def point(minute, kw):
    return {"minute": minute, "label": day_insight.clock(minute), "kw": kw}


def day_of(levels):
    """96 quarter-hour readings from a function of the minute of the day."""
    return [point(minute, levels(minute)) for minute in range(0, 1440, 15)]


def add_days(days, account_number="acct-1", people=None):
    """days: {date: function(minute) -> kW}. Readings every 15 minutes, local time."""
    account = app.save_account_profile(account_number, display_name="Winterberry Lane")
    if people:
        app.save_household_profile(account_number, {"address": "33 Winterberry Lane", "zip_code": "28715", "occupant_count": str(people)})
    with app.get_db_connection() as conn:
        for day, levels in days.items():
            moment = pd.Timestamp(day, tz=TZ)
            end = moment + pd.Timedelta(days=1)
            while moment < end:
                kw = levels(moment.hour * 60 + moment.minute)
                conn.execute(
                    "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, 900, ?, ?, ?)",
                    (account["id"], int(moment.timestamp()), kw * 250.0, "/data/input/duke-export-2024.xml", "2024-03-01T09:30:00"))
                moment = (moment.tz_convert("UTC") + pd.Timedelta(minutes=15)).tz_convert(TZ)
        conn.commit()
    return account


QUIET = lambda minute: 0.4                                                     # noqa: E731
CAR = lambda minute: 7.6 if 23 * 60 <= minute or minute < 60 else 0.4            # noqa: E731  (not used across midnight below)
CHARGE = lambda minute: 7.6 if 60 <= minute < 300 else 0.4                     # noqa: E731  1:00 to 5:00 a.m., steady
WATER = lambda minute: 4.9 if minute in range(360, 390) or minute in range(720, 750) or minute in range(1080, 1110) or minute in range(1260, 1290) else 0.4  # noqa: E731
STUCK = lambda minute: 1.9                                                     # noqa: E731


@pytest.fixture
def home(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "Weather is off in this test."})
    days = {f"2024-02-{day:02d}": QUIET for day in range(1, 11)}
    days.update({"2024-02-11": CHARGE, "2024-02-12": WATER, "2024-02-13": STUCK, "2024-02-14": STUCK, "2024-03-01": QUIET})
    add_days(days, people=2)
    client = app.web_app.test_client()
    sign_in(client)
    return client


def text_of(response):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.get_data(as_text=True))).replace("&#39;", "'")


def report(client, **query):
    response = client.get("/day-report", query_string={"account_number": "acct-1", **query})
    assert response.status_code == 200, response.status_code
    return text_of(response), response.get_data(as_text=True)


# --- Scale ------------------------------------------------------------------------------------------

def test_typical_homes_come_from_the_named_survey():
    assert day_insight.typical_daily_kwh(1) == {"people": 1, "label": "A typical one-person home", "annual_kwh": 7184, "daily_kwh": 19.7}
    assert day_insight.typical_daily_kwh(4)["daily_kwh"] == 35.8 and day_insight.typical_daily_kwh(9)["annual_kwh"] == 14730
    for unknown in (None, "", 0, "many"):
        assert day_insight.typical_daily_kwh(unknown)["daily_kwh"] == 28.9 and day_insight.typical_daily_kwh(unknown)["people"] is None
    assert "Energy Information Administration" in day_insight.TYPICAL_SOURCE and "CE2.1" in day_insight.TYPICAL_SOURCE


def test_a_day_in_everyday_terms_is_plain_arithmetic():
    inventory = [{"label": "Electric water heater", "quantity": 1, "watts_each": 5500.0}, {"label": "Freezer", "quantity": 2, "watts_each": 200.0}]

    terms = day_insight.everyday_terms(332.0, app.COMMON_LOAD_CATALOG, inventory, 2)

    assert terms["average_watts"] == 13833                               # 332 kWh over 24 hours.
    assert [(home["label"], home["times"]) for home in terms["homes"]] == [("A typical U.S. home", "11.5"), ("A typical home of 2 people", "11.4")]
    by_label = {item["label"]: item for item in terms["appliances"]}
    assert by_label["LED light bulb"]["count"] == "1,383"                # 332 / (10 W x 24 h).
    assert by_label["Electric stove or range"]["count"] == "4.6"         # 332 / 72 kWh.
    # The home's own figure is used where its inventory has one.
    assert by_label["Electric water heater"] == {"label": "Electric water heater", "watts": 5500, "from_inventory": True, "count": "2.5", "owned": 1}
    assert by_label["Electric dryer"]["from_inventory"] is False


def test_the_ceiling_is_everything_on_the_list_for_24_hours():
    inventory = [{"label": "Electric water heater", "quantity": 1, "watts_each": 4500.0}, {"label": "LED light bulb", "quantity": 20, "watts_each": 10.0}]

    under = day_insight.ceiling(56.4, 4.0, inventory)
    over = day_insight.ceiling(332.0, 9.0, inventory)

    assert under == {"item_count": 21, "all_on_kw": 4.7, "limit_kwh": 112.8, "share_pct": 50.0, "over": False, "peak_over": False, "peak_share_pct": 85.1}
    assert over["over"] is True and over["peak_over"] is True and over["share_pct"] == 294.3
    assert day_insight.ceiling(10.0, 1.0, []) is None                    # No list, no ceiling: nothing is assumed.


# --- Pattern ----------------------------------------------------------------------------------------

def kinds(found):
    return [item["kind"] for item in found]


def test_a_long_level_block_fits_something_that_runs_until_it_is_done():
    inventory = [{"label": "EV charger", "quantity": 1, "watts_each": 7200.0}, {"label": "Refrigerator", "quantity": 1, "watts_each": 150.0}]

    found = day_insight.patterns(day_of(CHARGE), 15, 0.4, [0.4] * 10, 1, inventory, None)

    assert kinds(found) == ["long_steady"]
    block = found[0]
    assert block["title"] == "A steady 7.2 kW for 4 hours"
    assert "From 1:00 a.m. to 5:00 a.m." in block["evidence"] and "about 28.8 kWh" in block["evidence"]
    assert "car charging on a 240-volt charger" in block["fits"]
    assert block["inventory"] == "On this home's inventory list, about this size: EV charger."
    # The same block in a home with no charger on its list says so instead of naming one.
    without = day_insight.patterns(day_of(CHARGE), 15, 0.4, [0.4] * 10, 1, inventory[1:], None)
    assert without[0]["inventory"] == "Nothing on this home's inventory list is listed at about 7.2 kW."


def test_a_smaller_long_block_fits_outlet_charging_or_a_pump():
    found = day_insight.patterns(day_of(lambda minute: 1.9 if 600 <= minute < 900 else 0.4), 15, 0.4, [0.4] * 10, 1, [], None)

    assert kinds(found) == ["long_steady"] and "ordinary outlet" in found[0]["fits"] and "pool pump" in found[0]["fits"]
    assert found[0]["inventory"].startswith("No inventory has been entered")


def test_repeating_bursts_of_one_size_fit_something_that_heats_and_rests():
    found = day_insight.patterns(day_of(WATER), 15, 0.4, [0.4] * 10, 1, [{"label": "Electric water heater", "quantity": 1, "watts_each": 4500.0}], None)

    assert kinds(found) == ["repeating_bursts"]
    assert found[0]["title"] == "4 bursts of about 4.5 kW through the day"
    assert "6:00 a.m., 12:00 p.m., 6:00 p.m., 9:00 p.m." in found[0]["evidence"] and "water heater" in found[0]["fits"]
    assert found[0]["inventory"].endswith("Electric water heater.")


def test_a_level_that_never_drops_fits_something_stuck_on_and_counts_the_days():
    found = day_insight.patterns(day_of(STUCK), 15, 1.9, [0.4] * 10, 3, [], None)

    assert kinds(found) == ["always_on"]
    assert "lowest reading of the day was 1.90 kW" in found[0]["evidence"] and "typically 0.40 kW" in found[0]["evidence"]
    assert "raised like this on 3 days in a row" in found[0]["evidence"] and "stuck on or left on" in found[0]["fits"]
    # With too little history to know the home's usual low, nothing is claimed.
    assert day_insight.patterns(day_of(STUCK), 15, 1.9, [0.4] * 3, 1, [], None) == []


def test_a_quiet_day_and_a_brief_rise_are_described_as_what_they_are():
    assert day_insight.patterns(day_of(QUIET), 15, 0.4, [0.4] * 10, 1, [], None) == []
    brief = day_insight.patterns(day_of(lambda minute: 3.0 if 1080 <= minute < 1110 else 0.4), 15, 0.4, [0.4] * 10, 1, [], None)
    assert kinds(brief) == ["short_rise"] and "used briefly" in brief[0]["fits"]


def test_the_weather_station_is_quoted_only_beside_a_pattern():
    cold = {"available": True, "summary": {"low_temp_f": 18.0, "high_temp_f": 30.0}, "station": {"name": "Asheville Regional Airport, NC"}}

    found = day_insight.patterns(day_of(CHARGE), 15, 0.4, [0.4] * 10, 1, [], cold)

    assert kinds(found) == ["long_steady", "weather"] and found[1]["evidence"] == "Asheville Regional Airport, NC recorded a low of 18 F."
    assert day_insight.patterns(day_of(QUIET), 15, 0.4, [0.4] * 10, 1, [], cold) == []


def test_no_wording_claims_a_cause():
    everything = []
    for levels, day_min, raised in ((CHARGE, 0.4, 1), (WATER, 0.4, 1), (STUCK, 1.9, 4), (lambda minute: 3.0 if minute == 600 else 0.4, 0.4, 1)):
        everything += day_insight.patterns(day_of(levels), 15, day_min, [0.4] * 10, raised, [], None)
    words = " ".join(f"{item['title']} {item['evidence']} {item['fits']} {item['inventory']}" for item in everything).lower()
    for claim in ("theft", "stolen", "tamper", "proves", "proof", "caused by", "was caused", "is faulty", "has failed", "must be", "definitely"):
        assert claim not in words, claim
    assert "not" in day_insight.CAVEAT and "finding of cause" in day_insight.CAVEAT


# --- The page ---------------------------------------------------------------------------------------

def test_the_report_puts_the_whole_day_on_one_page(home):
    app.add_load_item("acct-1", "EV charger", 1, 7200, False)
    app.add_load_item("acct-1", "Refrigerator", 1, 150, True)

    text, html = report(home, date="2024-02-11")

    assert "Sunday, February 11, 2024" in text and "Winterberry Lane · account acct-1" in text
    assert "Energy used 38.4 kWh" in text and "Highest reading 7.6 kW at 1:00 a.m." in text and "Lowest reading 0.4 kW" in text
    assert "38.4 kWh in everyday terms" in text and "1.3 times what a typical U.S. home uses in a day (28.9 kWh)" in text
    assert "1.3 times what a typical home of 2 people uses in a day (29.2 kWh)" in text
    assert "left on for all 24 hours, would use 176.4 kWh" in text and "21.8% of that" in text
    assert "inventory list (2 items, 7.35 kW together)" in text
    assert "A steady 7.2 kW for 4 hours" in text and "On this home's inventory list, about this size: EV charger." in text
    assert day_insight.CAVEAT in text
    assert "96, one about every 15 minutes, covering 24.0 of the day's 24.0 hours" in text
    assert "duke-export-2024.xml · 96 readings · brought in 2024-03-01 09:30:00" in text and "/data/input" not in html
    assert "not proof of theft, tampering, a fault or a billing error" in text
    assert '<polyline points="' in html and "data-print-page" in html


def test_the_fingerprint_changes_only_when_a_reading_of_that_day_changes(home):
    def code(day):
        return re.search(r'<code class="fingerprint">([0-9a-f]{64})</code>', report(home, date=day)[1]).group(1)

    first, other = code("2024-02-11"), code("2024-02-12")
    assert first == code("2024-02-11") and first != other
    with app.get_db_connection() as conn:
        start = int(pd.Timestamp("2024-02-12T03:00", tz=TZ).timestamp())
        conn.execute("UPDATE interval_readings SET wh = wh + 1 WHERE start_epoch = ?", (start,))
        conn.commit()
    assert code("2024-02-11") == first and code("2024-02-12") != other
    readings = [(1, 900, 100.0), (2, 900, 200.0)]
    assert day_insight.fingerprint(readings) == day_insight.fingerprint(list(reversed(readings))) != day_insight.fingerprint(readings[:1])


def test_previous_and_next_follow_the_chosen_order(home):
    def step(html, rel):
        found = re.search(rf'rel="{rel}" href="([^"]+)"', html)
        return None if found is None else re.search(r"date=(\d{4}-\d{2}-\d{2})", found.group(1)).group(1)

    text, html = report(home, date="2024-02-11")                          # By date, newest first, by default.
    assert "Day 5 of 15, newest first" in text and (step(html, "prev"), step(html, "next")) == ("2024-02-12", "2024-02-10")

    text, html = report(home, date="2024-02-11", sort="date", dir="asc")
    assert "Day 11 of 15, oldest first" in text and (step(html, "prev"), step(html, "next")) == ("2024-02-10", "2024-02-12")

    # By energy, highest first: the two stuck days (45.6 kWh), then the charging day (38.4), then the water-heater day.
    text, html = report(home, date="2024-02-11", sort="total", dir="desc")
    assert "Day 3 of 15, highest energy used first" in text and (step(html, "prev"), step(html, "next")) == ("2024-02-13", "2024-02-12")
    assert 'sort=total' in html and 'dir=desc' in html                   # The order travels with each step.

    text, html = report(home, date="2024-02-14", sort="total", dir="desc")
    assert "Day 1 of 15" in text and step(html, "prev") is None and step(html, "next") == "2024-02-13"   # Equal days: newest first.
    text, html = report(home, sort="peak", dir="asc", date="2024-02-11")
    assert "Day 15 of 15, lowest highest reading first" in text and step(html, "next") is None
    # An unknown order is treated as by date, and with no day named the first day of the order opens.
    assert "Day 1 of 15, newest first" in report(home, sort="whatever")[0] and "Friday, March 1, 2024" in report(home, sort="whatever")[0]


def test_every_sortable_order_lists_every_day_once(home):
    rows = [{"date": f"2024-02-{day:02d}", "total_kwh": day % 3, "night_avg_kw": None if day == 2 else day, "max_kw": 1, "alert_count": 0,
             "note_count": 0, "severity_score": 0.0} for day in range(1, 8)]
    for sort in day_report.SORTS:
        for direction in ("asc", "desc"):
            assert sorted(day_report.ordered_dates(rows, sort, direction)) == [row["date"] for row in rows]
    assert day_report.ordered_dates(rows, "night", "desc")[-1] == "2024-02-02"      # A missing value sorts last going down.
    assert day_report.clean_sort("total", "sideways") == ("total", "desc") and day_report.clean_sort(None, "asc") == ("date", "asc")


def test_a_day_without_readings_goes_back_to_the_list_and_another_account_is_refused(home):
    missing = home.get("/day-report", query_string={"account_number": "acct-1", "date": "2023-01-01"})
    assert missing.status_code == 302 and missing.headers["Location"].endswith("/days?account_number=acct-1")
    assert home.get("/day-report", query_string={"account_number": "nope", "date": "2024-02-11"}).status_code == 404

    authorize_account("acct-2", email="owner@example.com")
    customer = app.web_app.test_client()
    customer_sign_in(customer)
    refused = customer.get("/day-report", query_string={"account_number": "acct-1", "date": "2024-02-11"})
    assert refused.status_code == 302 and "/day-report" not in refused.headers["Location"]


def test_the_day_table_links_each_day_to_its_report(home):
    page = home.get("/days", query_string={"account_number": "acct-1"}).get_data(as_text=True)

    assert page.count("data-day-report") == 15
    assert "/day-report?account_number=acct-1&amp;date=2024-02-11" in page


# --- Labels -----------------------------------------------------------------------------------------

def label(client, **fields):
    return client.post("/day-report/labels", data={"account_number": "acct-1", "label_date": "2024-02-11", **fields})


def test_a_flagged_day_is_unknown_until_someone_says_what_it_was(home):
    days = home.get("/days", query_string={"account_number": "acct-1"}).get_data(as_text=True)
    flagged_days = days.count('pill danger">Flagged')
    assert flagged_days >= 1 and days.count('pill warning">Unknown') == flagged_days      # Every flagged day starts Unknown.
    text, html = report(home, date="2024-02-11")
    assert ('pill danger">Flagged' in html) == ("Unknown: nobody has said what this was" in text)

    saved = label(home, kind="car_charging", at_time="01:00", detail="Charged the car overnight")

    assert saved.status_code == 302 and saved.headers["Location"].endswith("#labels")
    text, html = report(home, date="2024-02-11")
    assert "What the household says it was" in text and "Car charging around 1:00 a.m.: Charged the car overnight" in text
    assert "Said by Commissioner One" in text and 'class="pill secondary">Explained' in html
    days = home.get("/days", query_string={"account_number": "acct-1"}).get_data(as_text=True)
    assert days.count('pill secondary">Explained') == 1
    # The readings are untouched by a label.
    assert "Energy used 38.4 kWh" in text


def test_a_label_needs_a_real_choice_and_can_be_taken_back(home):
    for fields in ({"kind": ""}, {"kind": "aliens"}, {"kind": "other", "detail": "  "}, {"kind": "laundry", "at_time": "25:99"}):
        label(home, **fields)
    assert day_insight.labels_by_date(app, app.find_account("acct-1")) == {}

    label(home, kind="other", detail="Kiln firing for the craft fair")
    label(home, kind="laundry")
    kept = day_insight.labels_by_date(app, app.find_account("acct-1"))["2024-02-11"]
    assert [(item["kind_label"], item["detail"], item["time_label"]) for item in kept] == [
        ("Something else", "Kiln firing for the craft fair", ""), ("Laundry", None, "")]

    home.post(f"/day-report/labels/{kept[0]['id']}/delete", data={"account_number": "acct-1", "label_date": "2024-02-11"})
    assert [item["kind"] for item in day_insight.labels_by_date(app, app.find_account("acct-1"))["2024-02-11"]] == ["laundry"]
    # A label on one account cannot be removed through another.
    app.save_account_profile("acct-9", display_name="Elsewhere")
    home.post(f"/day-report/labels/{kept[1]['id']}/delete", data={"account_number": "acct-9", "label_date": "2024-02-11"})
    assert len(day_insight.labels_by_date(app, app.find_account("acct-1"))["2024-02-11"]) == 1


def test_a_viewer_can_read_the_report_but_not_label_it(home):
    app.create_customer_user("viewer@example.com", "View Only", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, "viewer@example.com")

    page = viewer.get("/day-report", query_string={"account_number": "acct-1", "date": "2024-02-11"})
    refused = viewer.post("/day-report/labels", data={"account_number": "acct-1", "label_date": "2024-02-11", "kind": "laundry"})

    assert page.status_code == 200 and b"Say what it was" not in page.data and b"A steady 7.2 kW" in page.data
    assert refused.status_code == 403 and day_insight.labels_by_date(app, app.find_account("acct-1")) == {}


# --- What's normal ----------------------------------------------------------------------------------

def test_whats_normal_shows_the_survey_figures_their_source_and_this_home(home):
    response = home.get("/whats-normal", query_string={"account_number": "acct-1"})
    text = text_of(response)

    assert response.status_code == 200
    assert "1 person 19.7 kWh 599 kWh 7,184 kWh" in text and "6 or more people 40.4 kWh 1,228 kWh 14,730 kWh" in text
    assert "2 people This home 29.2 kWh" in text                          # Two people were entered for this home.
    assert "a home with 2 people typically uses about 29.2 kWh in a day" in text
    assert "Average U.S. home, any number of people 28.9 kWh" in text and "All homes" not in text
    assert "Single-family detached house 34.0 kWh 12,402 kWh" in text and "Louisiana at 14,774 kWh" in text and "Hawaii at 6,178 kWh" in text
    assert day_insight.TYPICAL_SOURCE in text and day_insight.STATE_SOURCE in text
    assert "Average day here 16.9 kWh" in text and "15 days, 2024-02-01 to 2024-03-01" in text and "Highest day here 45.6 kWh" in text
    assert "Electric water heater 4,500 W 108.0 kWh" in text
    assert "What's normal" in text_of(home.get("/days", query_string={"account_number": "acct-1"}))     # In the menu.
