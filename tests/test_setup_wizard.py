"""First-time setup: one step per page, saved into the home's own record, resumable at the first open step."""
import re

import pytest
from lxml import html as lxml_html

import alert_rules
import app
import breaker_box
import setup_wizard
from test_app import FIXTURE, configure_tmp_paths, customer_sign_in, sign_in


@pytest.fixture
def home(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("acct-1", display_name="Winterberry Lane")
    client = app.web_app.test_client()
    sign_in(client)
    return client


def account():
    return app.find_account("acct-1")


def page(client, **query):
    response = client.get("/setup", query_string={"account_number": "acct-1", **query})
    assert response.status_code == 200
    return lxml_html.fromstring(response.data)


def heading(document):
    return re.sub(r"\s+", " ", document.xpath("string(//main//section[2]//h2)")).strip()


def test_setup_opens_at_the_first_step_still_open_and_moves_on_as_each_is_answered(home, tmp_path):
    assert heading(page(home)) == "Where the home is"
    state = setup_wizard.status(app, account())
    assert (state["done_count"], state["first_open"], state["complete"]) == (0, "home", False)

    saved = home.post("/setup", data={"account_number": "acct-1", "address": "33 Winterberry Lane, Candler NC", "zip_code": "28715", "occupant_count": "2"})
    assert saved.headers["Location"].endswith("/setup?account_number=acct-1&step=rules") and heading(page(home)) == "Time zone and night hours"

    rules = home.post("/alert-rules", data={
        "account_number": "acct-1", "tz": "America/New_York", "night_start": "00:00", "night_end": "05:00", "min_night_kw": "1.0",
        "night_multiplier": "2.0", "next": "/setup?account_number=acct-1&step=panel", "back": "/setup?account_number=acct-1&step=rules"})
    assert rules.headers["Location"] == "/setup?account_number=acct-1&step=panel" and heading(page(home)) == "Main breaker"

    panel = home.post("/breaker-box/main", data={"account_number": "acct-1", "main_amps": "200", "next": "/setup?account_number=acct-1&step=house"})
    assert panel.headers["Location"] == "/setup?account_number=acct-1&step=house" and heading(page(home)) == "What is in the house"

    app.add_load_item("acct-1", "Electric water heater", 1, 4500, False)
    assert heading(page(home)) == "Meter readings"

    history = tmp_path / "input" / "history.xml"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1")
    done = page(home)
    assert heading(done) == "This home is set up." and setup_wizard.status(app, account())["complete"] is True
    assert len(done.xpath('//ol[contains(@class, "setup-steps")]/li[contains(@class, "done")]')) == 5


def test_each_step_saves_into_the_homes_one_record_and_nothing_is_entered_twice(home):
    app.save_household_profile("acct-1", {"address": "Old address", "zip_code": "28715", "year_built": "1989", "heating_system": "Heat pump", "notes": "Pool pump"})

    home.post("/setup", data={"account_number": "acct-1", "address": "33 Winterberry Lane, Candler NC", "zip_code": "28715", "occupant_count": "3"})
    home.post("/setup", data={"account_number": "acct-1", "address": "33 Winterberry Lane, Candler NC", "zip_code": "28715", "occupant_count": "3"})

    profile = app.load_household_profile("acct-1")
    assert (profile["address"], profile["occupant_count"]) == ("33 Winterberry Lane, Candler NC", 3)
    assert (profile["year_built"], profile["heating_system"], profile["notes"]) == (1989, "Heat pump", "Pool pump")      # The rest is untouched.
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM household_profiles").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"] == 1                                    # No extra account appears.
    # The same answers show on the ordinary pages, and the other way round.
    home.post("/breaker-box/main", data={"account_number": "acct-1", "main_amps": "150"})
    assert page(home, step="panel").xpath('//select[@name="main_amps"]/option[@selected]/@value') == ["150"]
    assert page(home, step="home").xpath('//input[@name="occupant_count"]/@value') == ["3"]


@pytest.mark.parametrize("fields", [
    {"address": "", "zip_code": "28715", "occupant_count": "2"}, {"address": "33 Winterberry Lane", "zip_code": "", "occupant_count": "2"},
    {"address": "33 Winterberry Lane", "zip_code": "28715", "occupant_count": ""}, {"address": "33 Winterberry Lane", "zip_code": "28715", "occupant_count": "0"},
    {"address": "33 Winterberry Lane", "zip_code": "abcde", "occupant_count": "2"},
])
def test_a_step_that_is_not_answered_properly_stays_open(home, fields):
    response = home.post("/setup", data={"account_number": "acct-1", **fields})
    assert response.headers["Location"].endswith("step=home") and setup_wizard.status(app, account())["first_open"] == "home"


def test_a_step_can_be_skipped_or_revisited_and_a_bad_answer_returns_to_it(home):
    first = page(home, step="home")
    assert first.xpath('//nav[@aria-label="Move between steps"]//a/text()') == ["Skip for now →"]
    middle = page(home, step="panel")
    assert [text.strip() for text in middle.xpath('//nav[@aria-label="Move between steps"]//a/text()')] == ["← Back", "Skip for now →"]
    assert heading(page(home, step="nonsense")) == "Where the home is"                      # An unknown step is the first open one.

    bad = home.post("/breaker-box/main", data={"account_number": "acct-1", "main_amps": "175", "next": "/setup?account_number=acct-1&step=house",
                                               "back": "/setup?account_number=acct-1&step=panel"})
    assert bad.headers["Location"] == "/setup?account_number=acct-1&step=panel" and breaker_box.load(app, account(), [])["main_amps"] is None
    # A "next" that leaves the site is ignored.
    away = home.post("/breaker-box/main", data={"account_number": "acct-1", "main_amps": "200", "next": "https://example.com/x"})
    assert away.headers["Location"].endswith("/breaker-box?account_number=acct-1")
    away = home.post("/alert-rules", data={"account_number": "acct-1", "tz": "America/New_York", "night_start": "00:00", "night_end": "05:00",
                                           "min_night_kw": "1", "night_multiplier": "2", "next": "//example.com"})
    assert away.headers["Location"].endswith("/alert-rules?account_number=acct-1") and alert_rules.saved(app, "acct-1")


def test_viewers_see_the_steps_but_cannot_answer_them(home):
    app.create_customer_user("viewer@example.com", "View Only", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, "viewer@example.com")

    shown = viewer.get("/setup", query_string={"account_number": "acct-1"})
    refused = viewer.post("/setup", data={"account_number": "acct-1", "address": "x", "zip_code": "28715", "occupant_count": "2"})

    assert shown.status_code == 200 and b"You can see these steps but not change them." in shown.data
    assert refused.status_code == 403 and not app.load_household_profile("acct-1")["address"]


def test_setup_is_in_the_menu_and_each_step_is_one_page(home):
    document = page(home, step="rules")
    labels = [label.strip() for label in document.xpath('//nav[@aria-label="Main menu"]//a/span/text()')]
    assert "Set up this home" in labels
    assert len(document.xpath("//main//form")) == 1 and document.xpath('//main//form//select[@name="tz"]')
    assert not document.xpath('//main//input[@name="address"]') and not document.xpath('//main//select[@name="main_amps"]')
