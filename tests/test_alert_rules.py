"""The rules that decide what is flagged are saved with each home and used on every page of it."""
import pandas as pd
import pytest
from lxml import html as lxml_html

import alert_rules
import app
from test_app import configure_tmp_paths, customer_sign_in, sign_in

STANDARD = None


@pytest.fixture
def home(tmp_path, monkeypatch):
    global STANDARD
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "off"})
    STANDARD = app.build_settings_defaults()
    account = app.save_account_profile("acct-1", display_name="Denver Home")
    app.save_account_profile("acct-2", display_name="Other Home")
    with app.get_db_connection() as conn:
        # One day of readings, midnight to midnight Mountain time: 0.5 kW, with 3 kW from 1 to 3 a.m.
        moment = pd.Timestamp("2024-02-10", tz="America/Denver")
        for step in range(96):
            at = moment + pd.Timedelta(minutes=15 * step)
            kw = 3.0 if 1 <= at.hour < 3 else 0.5
            conn.execute(
                "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, 900, ?, 'x.csv', '2024-03-01T00:00:00')",
                (account["id"], int(at.timestamp()), kw * 250.0))
        conn.commit()
    client = app.web_app.test_client()
    sign_in(client)
    return client


RULES = {"tz": "America/Denver", "night_start": "01:00", "night_end": "03:00", "min_night_kw": "0.8", "night_multiplier": "1.5"}


def save(client, account="acct-1", **changes):
    return client.post("/alert-rules", data={"account_number": account, **RULES, **changes})


def test_a_home_uses_the_standard_rules_until_its_own_are_saved(home):
    assert alert_rules.saved(app, "acct-1") == {} and alert_rules.for_account(app, "acct-1") == STANDARD
    assert alert_rules.for_account(app, None) == STANDARD and alert_rules.for_account(app, "no-such-account") == STANDARD

    assert save(home).status_code == 302

    assert alert_rules.for_account(app, "acct-1") == {
        "tz": "America/Denver", "night_start": "01:00", "night_end": "03:00", "min_night_kw": 0.8, "night_multiplier": 1.5}
    assert alert_rules.for_account(app, "acct-2") == STANDARD            # Another home is untouched.


def test_a_value_sent_with_a_request_wins_for_that_request_only(home):
    save(home)
    once = alert_rules.for_account(app, "acct-1", {"night_start": "00:30", "tz": "", "min_night_kw": None})
    assert once["night_start"] == "00:30" and once["tz"] == "America/Denver" and once["min_night_kw"] == 0.8
    assert alert_rules.for_account(app, "acct-1")["night_start"] == "01:00"


def test_every_page_of_the_home_uses_its_rules(home):
    # Under the standard rules (Eastern time) this Mountain-time day is split across two dates.
    def listed_days():
        page = lxml_html.fromstring(home.get("/days", query_string={"account_number": "acct-1"}).data)
        return page.xpath('//tbody[@data-day-table-body]/tr/@data-date')
    assert listed_days() == ["2024-02-11", "2024-02-10"]

    save(home)

    assert listed_days() == ["2024-02-10"]
    overview = lxml_html.fromstring(home.get("/", query_string={"account_number": "acct-1"}).data)
    strip = " ".join(overview.xpath('//*[contains(@class, "rule-strip")][1]//strong/text()'))
    assert "America/Denver" in strip and "01:00" in strip and "03:00" in strip
    report = home.get("/day-report", query_string={"account_number": "acct-1", "date": "2024-02-10"}).get_data(as_text=True)
    assert "America/Denver" in report and "01:00 to 03:00" in report and "covering 24.0 of the day" in report and "(incomplete day)" not in report
    detail = home.get("/api/day-detail", query_string={"account_number": "acct-1", "date": "2024-02-10"}).get_json()
    assert detail["current_day"]["night_avg_kw"] == 3.0                  # The night window is the home's own.
    hourly = home.get("/hourly", query_string={"account_number": "acct-1"}).get_data(as_text=True)
    assert hourly.count("hourly-column overnight") == 2                     # 1 a.m. and 2 a.m.


def test_the_page_shows_saves_and_resets_the_rules(home):
    page = lxml_html.fromstring(home.get("/alert-rules", query_string={"account_number": "acct-1"}).data)
    assert page.xpath('string(//span[contains(@class, "pill")])') == "Standard rules"
    assert page.xpath('//input[@name="night_start"]/@value') == [STANDARD["night_start"]]

    save(home)
    page = lxml_html.fromstring(home.get("/alert-rules", query_string={"account_number": "acct-1"}).data)
    assert page.xpath('string(//span[contains(@class, "pill")])') == "This home's own rules"
    assert page.xpath('//select[@name="tz"]/option[@selected]/@value') == ["America/Denver"]
    assert page.xpath('//input[@name="night_multiplier"]/@value') == ["1.5"]

    home.post("/alert-rules", data={"account_number": "acct-1", "action": "reset"})
    assert alert_rules.saved(app, "acct-1") == {}


@pytest.mark.parametrize("changes", [
    {"tz": "Mars/Olympus"}, {"night_start": "25:00"}, {"min_night_kw": "-1"}, {"night_multiplier": "0.5"}, {"night_start": "02:00", "night_end": "02:00"},
])
def test_a_rule_that_makes_no_sense_is_not_saved(home, changes):
    save(home, **changes)
    assert alert_rules.saved(app, "acct-1") == {}


def test_only_people_who_manage_the_home_can_change_its_rules(home):
    app.create_customer_user("viewer@example.com", "View Only", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, "viewer@example.com")

    assert save(viewer).status_code == 403 and alert_rules.saved(app, "acct-1") == {}
    page = viewer.get("/alert-rules", query_string={"account_number": "acct-1"})
    assert page.status_code == 200 and b"Save rules" not in page.data and b"You can see these rules but not change them." in page.data
    assert save(viewer, account="acct-2").status_code in (302, 403) and alert_rules.saved(app, "acct-2") == {}


def test_removing_a_home_removes_its_rules(home):
    import account_cleanup
    save(home)
    account_cleanup.purge_accounts(app, ["acct-1"], confirm=True)
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM account_alert_rules").fetchone()["n"] == 0
