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


def test_a_name_in_the_middle_of_a_sentence_keeps_its_initials():
    for label, reads in (
        ("LED light bulb", "LED light bulb"), ("EV charger", "EV charger"), ("TV", "TV"), ("U.S. home", "U.S. home"),
        ("iPhone charger", "iPhone charger"), ("Refrigerator", "refrigerator"), ("Space heater", "space heater"),
        ("A typical U.S. home", "a typical U.S. home"), ("Washer-dryer combo", "washer-dryer combo"), ("", ""), (None, ""),
    ):
        assert day_insight.in_sentence(label) == reads, label
    # No name in the catalog is mangled.
    for item in app.COMMON_LOAD_CATALOG:
        assert day_insight.in_sentence(item["label"])[1:] == item["label"][1:]
        assert day_insight.in_sentence(item["label"]).lower() == item["label"].lower()


def test_a_day_in_everyday_terms_is_plain_arithmetic():
    inventory = [{"label": "Electric water heater", "quantity": 1, "watts_each": 5500.0}, {"label": "Freezer", "quantity": 2, "watts_each": 200.0}]

    terms = day_insight.everyday_terms(332.0, app.COMMON_LOAD_CATALOG, inventory, 2)

    assert terms["average_watts"] == 13833                               # 332 kWh over 24 hours.
    assert [(home["label"], home["times"]) for home in terms["homes"]] == [("A typical U.S. home", "11.5"), ("A typical home of 2 people", "11.4")]
    by_label = {item["label"]: item for item in terms["appliances"]}
    # The day as running time for one appliance, never as appliances left on all day.
    assert by_label["LED light bulb"]["running"] == "33,200 hours (1,383 days)"      # 332 kWh / 10 W.
    assert by_label["Electric stove or range"]["running"] == "111 hours (4.6 days)"     # 332 kWh / 3 kW.
    # The home's own figure is used where its inventory has one.
    assert by_label["Electric water heater"] == {
        "label": "Electric water heater", "name": "electric water heater", "watts": 5500, "from_inventory": True, "hours": 60.4, "running": "60 hours (2.5 days)", "owned": 1,
    }
    assert by_label["Electric dryer"]["from_inventory"] is False
    assert day_insight.everyday_terms(3.0, app.COMMON_LOAD_CATALOG, [], None)["appliances"][2]["running"] == "2 hours"    # 3 kWh / 1.5 kW heater.
    assert not any("count" in item for item in terms["appliances"])


def test_the_list_is_compared_by_how_each_item_runs_not_by_24_hours():
    refrigerator = {"label": "Refrigerator", "quantity": 1, "watts_each": 150.0, "usage_kind": "cycles", "hours_per_day": 8.0}
    lights = {"label": "LED light bulb", "quantity": 20, "watts_each": 10.0, "usage_kind": "use", "hours_per_day": 5.0}
    dishwasher = {"label": "Dishwasher", "quantity": 1, "watts_each": 1200.0, "usage_kind": "loads", "loads_per_week": 7.0, "hours_per_load": 1.0}
    router = {"label": "Router", "quantity": 1, "watts_each": 15.0, "usage_kind": "steady"}
    stove = {"label": "Electric stove or range", "quantity": 1, "watts_each": 3000.0, "usage_kind": "unused"}
    heater = {"label": "Space heater", "quantity": 1, "watts_each": 1500.0, "usage_kind": "cycles", "hours_per_day": None}
    inventory = [refrigerator, lights, dishwasher, router, stove, heater]

    day = day_insight.ceiling(6.0, 2.0, inventory)

    # 150 W x 8 h + 200 W x 5 h + 1.2 kW x 1 h + 15 W x 24 h + nothing for the unused stove = 3.76 kWh.
    assert day["typical_kwh"] == 3.8 and day["described_count"] == 5
    assert day["undescribed"] == ["Space heater"] and day["complete"] is False      # Not guessed at: named as left out.
    assert day["share_pct"] == 157.9 and day["above_kwh"] is None       # An incomplete list cannot be "exceeded".
    whole = day_insight.ceiling(6.0, 2.0, inventory[:-1])
    assert whole["complete"] is True and whole["typical_kwh"] == 3.8 and whole["above_kwh"] == 2.2
    # At once: everything that is used. The stove nobody cooks on is not part of it.
    assert day["all_on_kw"] == pytest.approx(3.065, abs=0.006) and day["peak_share_pct"] == 65.3 and day["peak_over"] is False
    for gone in ("limit_kwh", "over"):
        assert gone not in day                                           # Nothing is "left on for 24 hours" any more.

    quiet = day_insight.ceiling(2.0, 4.0, inventory)
    assert quiet["share_pct"] == 52.6 and quiet["above_kwh"] is None and quiet["peak_over"] is True
    # Nothing described: no typical day is made up.
    bare = day_insight.ceiling(56.4, 4.0, [{"label": "Electric water heater", "quantity": 1, "watts_each": 4500.0}])
    assert bare["typical_kwh"] is None and bare["share_pct"] is None and bare["undescribed"] == ["Electric water heater"] and bare["all_on_kw"] == 4.5
    assert day_insight.ceiling(10.0, 1.0, []) is None                    # No list, nothing to compare with.

# --- The page ---------------------------------------------------------------------------------------

def test_the_report_puts_the_whole_day_on_one_page(home):
    app.add_load_item("acct-1", "EV charger", 1, 7200, False)
    app.add_load_item("acct-1", "Refrigerator", 1, 150, True)

    text, html = report(home, date="2024-02-11")

    assert "February 11th, 2024" in text and "Winterberry Lane · account acct-1" in text
    assert "Energy used 38.4 kWh" in text and "Highest reading 7.6 kW at 1:00 a.m." in text and "Lowest reading 0.4 kW" in text
    assert "38.4 kWh in everyday terms" in text and "1.3 times what a typical U.S. home uses in a day (28.9 kWh)" in text
    assert "1.3 times what a typical home of 2 people uses in a day (29.2 kWh)" in text
    assert "left on for all 24 hours" not in text and "would use 176.4 kWh" not in text
    # The refrigerator starts at a third of the day; nobody has said how long the charger runs, so it is not counted.
    assert "On a typical day, the equipment on this home's list would use about 1.2 kWh" in text
    assert "The typical day is not complete. Not counted, because the list does not say how it runs yet: EV charger." in text
    assert "more than the list's typical day" not in text
    assert "everything in use on the list switched on at the same moment (7.35 kW)" in text
    assert "As one appliance running without a break" in text and "26 hours of one space heater running" in text
    # Names that start with initials keep their capitals in the middle of the sentence.
    assert "of one LED light bulb running" in text and "lED" not in text
    assert "A steady 7.2 kW for 4 hours" in text and "On this home's inventory list, about this size: EV charger." in text
    assert day_insight.CAVEAT in text
    assert "96, one about every 15 minutes, covering 24.0 of the day's 24.0 hours" in text
    assert "duke-export-2024.xml · 96 readings · brought in March 1st, 2024 at 9:30 a.m." in text and "/data/input" not in html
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
    assert "Day 1 of 15, newest first" in report(home, sort="whatever")[0] and "March 1st, 2024" in report(home, sort="whatever")[0]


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
    assert "Average day here 16.9 kWh" in text and "15 days, February 1st, 2024 to March 1st, 2024" in text and "Highest day here 45.6 kWh" in text
    assert "Electric water heater 4,500 W 4.50 kWh" in text and "Each hour it runs" in text      # Per hour of running, never "on all 24 hours".
    assert "If on all 24 hours" not in text and "108.0 kWh" not in text
    assert "What's normal" in text_of(home.get("/days", query_string={"account_number": "acct-1"}))     # In the menu.
