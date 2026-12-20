"""The customer menu in seven sections, My Home, My House and Utility account details."""
from pathlib import Path

import pytest
from lxml import html as lxml_html

import app
import customer_sections
import home_profile
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in

FIXTURE = Path(__file__).parent / "fixtures" / "sample_interval.xml"
Q = {"account_number": "acct-1"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "off"})
    monkeypatch.setattr(app.weather_noaa, "locate", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "lookup_energy_company_by_zip", lambda zip_code, address=None: {"energy_company": "Duke Energy Progress, LLC"})
    history = tmp_path / "input" / "history.xml"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="My home")
    authorize_account("acct-1", email="owner@example.com")
    app.save_account_profile("acct-1", display_name="My home", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-1", {"address": "12 Oak Ln, Asheville, NC", "zip_code": "28801", "occupant_count": "2",
                                          "heating_system": "Heat pump", "cooling_system": "Heat pump", "water_heater": "Electric tank"})
    client = app.web_app.test_client()
    customer_sign_in(client)
    return client


def doc(client, path, **query):
    response = client.get(path, query_string={**Q, **query})
    assert response.status_code == 200, path
    return lxml_html.fromstring(response.data), response.get_data(as_text=True)


def menu(document):
    return [text.strip() for text in document.xpath('//nav[@aria-label="Main menu"]//a/span/text()')]


def tabs(document):
    return [text.strip() for text in document.xpath('//nav[contains(@class, "section-tabs")]//a/text()')]


def title(document):
    return document.xpath('string(//header[contains(@class, "app-topbar")]//h1)').strip()


def test_the_menu_has_seven_sections_and_your_account(home):
    document, html = doc(home, "/customer")
    assert menu(document) == ["My Home", "Usage", "Changes", "Compare", "Notes", "My House", "Utility & Data", "Sign-in, billing & privacy"]
    assert document.xpath('//nav[@aria-label="Main menu"]//p[contains(@class, "app-nav-group")]/text()') == ["Your account"]
    assert document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current]/span/text()') == ["My Home"]
    assert tabs(document) == [] and title(document) == "My Home"
    for gone in ("Household Guide", "Administration", "Inventory</span>", "Overview</span>", "Daily</span>", "Get history"):
        assert gone not in html, gone


@pytest.mark.parametrize("section, expected", [
    ("usage", ["Days", "Weeks", "Months", "Years", "Typical day"]),
    ("changes", ["Flagged days", "Spike intervals", "Alert settings"]),
    ("compare", ["Two periods", "Homes", "Typical homes"]),
    ("house", ["Home details", "Equipment", "Virtual breaker box", "Set up this home"]),
    ("utility", ["Your readings", "Utility account details", "People & access", "Upload a file", "Get my file", "Automatic updates", "Import permission"]),
    ("account", ["Sign-in & security", "Billing", "Data & privacy"]),
])
def test_every_tab_opens_lights_itself_and_carries_its_name(home, section, expected):
    entry = next(item for item in customer_sections.SECTIONS if item["key"] == section)
    assert [label for label, _endpoint, _args in entry["tabs"]] == expected
    titles = {"Home details": "My House", "Your readings": "Utility & Data"}
    with app.web_app.test_request_context():
        links = [(label, app.url_for(endpoint, **Q, **fixed)) for label, endpoint, fixed in entry["tabs"]]
    for label, link in links:
        response = home.get(link)
        assert response.status_code == 200, link
        document = lxml_html.fromstring(response.data)
        assert tabs(document) == expected, link
        assert document.xpath('//nav[contains(@class, "section-tabs")]//a[@aria-current="page"]/text()') == [label], link
        assert document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current]/span/text()') == [entry["label"]], link
        assert title(document) == titles.get(label, label), link
        assert document.xpath('string(//header[contains(@class, "app-topbar")]//p[contains(@class, "eyebrow")])').strip() == (entry.get("group") or entry["label"])


def test_pages_without_a_tab_sit_under_the_right_one(home):
    for path, section, tab, name in (
        ("/day-report", "Usage", "Days", "Day"),
        ("/customer/home-setup", "My House", "Equipment", "Describe your house"),
        ("/commission-review", "Utility & Data", "People & access", "Commission access information"),
    ):
        document, _html = doc(home, path)
        assert document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current]/span/text()') == [section], path
        assert document.xpath('//nav[contains(@class, "section-tabs")]//a[@aria-current="page"]/text()') == [tab], path
        assert title(document) == name, path


def test_staff_keep_their_own_menu(home):
    staff = app.web_app.test_client()
    sign_in(staff)
    document = lxml_html.fromstring(staff.get("/", query_string=Q).data)
    labels = menu(document)
    assert "Overview" in labels and "Spike intervals" in labels and "My House" not in labels and "Utility & Data" not in labels
    assert not document.xpath('//nav[contains(@class, "section-tabs")]')
    assert document.xpath('//*[contains(@class, "readout-strip")]')              # The review desk's overview is unchanged.


def test_my_home_is_six_cards_each_leading_somewhere(home):
    owner = app.get_customer_user_by_email("owner@example.com")
    app.add_customer_account_note("acct-1", owner, "2024-01-01", "Space heater in the garage overnight")
    document, html = doc(home, "/customer")
    cards = document.xpath('//div[contains(@class, "home-cards")]/section')
    headings = [card.xpath("string(.//h2)").strip() for card in cards]
    assert headings[:4] == ["Your electricity use", "Your nighttime use", "Readings to look at", "Your notes"]
    analysis_rows = app.load_intervals_from_db("acct-1")
    assert not analysis_rows.empty
    # Each card has one way onward, to the page that holds the detail.
    links = [card.xpath(".//a/@href") for card in cards]
    assert links[0][0].startswith("/customer/days?") and links[1][0].startswith("/customer/hourly?")
    assert any("show=flagged" in link for link in links[2]) and any(link.startswith("/customer/alerts?") for link in links[2])
    assert links[3][0].startswith("/customer/notes?")
    for card in cards[4:]:
        kicker = card.xpath('string(.//p[contains(@class, "section-kicker")])').strip()
        assert kicker in ("Highest overnight use", "Largest sudden jump")
        day = card.xpath(".//a/@href")[0]
        assert day.startswith("/day-report?") and "date=20" in day                # The finding opens its own day.
        assert card.xpath("string(.//h2)").strip().endswith(("2024", "2025", "2026"))
    # Dates are written out, and nothing from the old strip or the rule read-out is repeated.
    assert "January 1st, 2024" in html and "Space heater in the garage overnight" in html
    for gone in ("readout-strip", "rule-strip", "dashboard-links", "What the current rules picked out", "All-on ceiling", "Source files", "Run at"):
        assert gone not in html, gone
    assert "<strong>1</strong> <span>note</span>" in html
    assert "A flag does not establish a cause, a fault or a billing error." in html
    assert "Finish setting up your home" in html and " of 5 done." in html


def test_the_home_chooser_names_the_home_and_offers_another(home):
    document, _html = doc(home, "/customer/house")
    chooser = document.xpath('//div[contains(@class, "home-chooser")]')[0]
    assert chooser.xpath("string(.//strong)").strip() == "My home" and "Duke Energy Progress, LLC" in chooser.text_content()
    assert chooser.xpath('.//a[contains(@class, "home-chooser-add")]/text()') == ["+ Add electric account"]
    assert not chooser.xpath(".//details")                                       # One home: nothing to switch between.

    authorize_account("acct-2", email="owner@example.com")
    app.save_account_profile("acct-2", display_name="The cabin", energy_company="Haywood EMC")
    document, _html = doc(home, "/customer/house")
    chooser = document.xpath('//div[contains(@class, "home-chooser")]')[0]
    switch = chooser.xpath(".//details//a/@href")
    assert switch == ["/customer/house?account_number=acct-1", "/customer/house?account_number=acct-2"]     # Stay on the page, change the home.
    assert "The cabin" in chooser.text_content() and "All homes" in chooser.text_content()
    homes = home.get("/customer/account", query_string=Q)
    assert homes.status_code == 200 and b"Your homes" in homes.data and b"save_account" not in homes.data
    assert b'name="energy_company"' not in homes.data                            # The long account form is gone for customers.


def test_house_details_save_only_the_house_and_check_what_was_typed(home):
    document, _html = doc(home, "/customer/house")
    form = document.xpath('//form[contains(@action, "/customer/house")]')[0]
    assert [field.get("name") for field in form.xpath('.//select | .//input[not(@type="hidden")] | .//textarea')] == ["occupant_count", "year_built", "square_footage", "about"]
    assert form.xpath('.//textarea/@maxlength') == ["500"] and "sq ft" in form.text_content()
    assert form.xpath('.//select[@name="occupant_count"]/option[@selected]/@value') == ["2"]

    saved = home.post("/customer/house", data={**Q, "occupant_count": "3", "year_built": "1641", "square_footage": "1,850", "about": "Unfinished addition at the back."}, follow_redirects=True)
    assert b"House details saved." in saved.data
    profile = app.load_household_profile("acct-1")
    assert (profile["occupant_count"], profile["year_built"], profile["square_footage"], profile["notes"]) == (3, 1641, 1850, "Unfinished addition at the back.")
    # Nothing else on the profile moved.
    assert (profile["address"], profile["zip_code"], profile["heating_system"], profile["water_heater"]) == ("12 Oak Ln, Asheville, NC", "28801", "Heat pump", "Electric tank")

    for field, value, message in (
        ("occupant_count", "2.5", b"Choose how many people live here"),
        ("occupant_count", "400", b"Choose how many people live here"),
        ("year_built", "nineteen", b"as a year, such as 1987"),
        ("year_built", "3024", b"cannot be in the future"),
        ("square_footage", "0", b"as a whole number"),
        ("square_footage", "big", b"as a whole number"),
        ("about", "x" * 501, b"500 characters. It is 501 now."),
    ):
        refused = home.post("/customer/house", data={**Q, "occupant_count": "3", "year_built": "1641", "square_footage": "1850", "about": "", field: value})
        assert refused.status_code == 200 and message in refused.data, field
        if field != "about":
            assert f'value="{value}"'.encode() in refused.data or field == "occupant_count"      # What was typed is still there to correct.
    assert app.load_household_profile("acct-1")["year_built"] == 1641           # A refused save changes nothing.

    cleared = home.post("/customer/house", data={**Q, "occupant_count": "", "year_built": "", "square_footage": "", "about": ""}, follow_redirects=True)
    profile = app.load_household_profile("acct-1")
    assert b"House details saved." in cleared.data
    assert (profile["occupant_count"], profile["year_built"], profile["square_footage"]) == (None, None, None)    # Not given is not zero.


def test_utility_account_details_fill_the_company_from_the_address(home, monkeypatch):
    document, html = doc(home, "/customer/utility-account")
    form = document.xpath('//form[contains(@action, "/customer/utility-account")]')[0]
    assert [field.get("name") for field in form.xpath('.//select | .//input[not(@type="hidden")]')] == ["street_address", "city", "state", "zip_code", "meter_id"]
    values = {field.get("name"): field.get("value") for field in form.xpath('.//input[not(@type="hidden")]')}
    assert (values["street_address"], values["city"], values["zip_code"]) == ("12 Oak Ln", "Asheville", "28801")       # Read from the one-line address on file.
    assert form.xpath('.//select[@name="state"]/option[@selected]/@value') == ["NC"]
    assert "Matched electric company" not in html and "Meter ID (optional)" in html
    assert [text.strip() for text in form.xpath('.//output/text()')] == ["Duke Energy Progress, LLC", "acct-1"] and not form.xpath('.//input[@name="account_number" and not(@type="hidden")]')

    seen = {}
    monkeypatch.setattr(app, "lookup_energy_company_by_zip", lambda zip_code, address=None: seen.update(zip=zip_code, address=address) or {"energy_company": "Portland General Electric"})
    saved = home.post("/customer/utility-account", data={**Q, "street_address": "40 Fir St", "city": "Portland", "state": "OR", "zip_code": "97201", "meter_id": "M-7781"}, follow_redirects=True)
    assert b"Utility account details saved." in saved.data
    assert seen == {"zip": "97201", "address": "40 Fir St, Portland, OR"}
    account, profile = app.find_account("acct-1"), app.load_household_profile("acct-1")
    assert (account["energy_company"], account["meter_value"]) == ("Portland General Electric", "M-7781")
    assert (profile["address"], profile["zip_code"], profile["jurisdiction_code"]) == ("40 Fir St, Portland, OR", "97201", "OR")
    assert (profile["occupant_count"], profile["heating_system"]) == (2, "Heat pump")          # The house half is untouched.
    again = lxml_html.fromstring(home.get("/customer/utility-account", query_string=Q).data)
    assert again.xpath('//input[@name="street_address"]/@value') == ["40 Fir St"] and again.xpath('//input[@name="city"]/@value') == ["Portland"]

    for missing in ("street_address", "city", "state", "zip_code"):
        data = {**Q, "street_address": "40 Fir St", "city": "Portland", "state": "OR", "zip_code": "97201", missing: ""}
        assert home.post("/customer/utility-account", data=data).status_code == 200
    assert app.load_household_profile("acct-1")["address"] == "40 Fir St, Portland, OR"


def test_an_address_with_no_single_company_asks_the_customer_to_choose_a_supported_one(home, monkeypatch):
    def no_match(zip_code, address=None):
        raise ValueError("We couldn't match an electric company to that address. Choose yours from the list.")
    monkeypatch.setattr(app, "lookup_energy_company_by_zip", no_match)
    form = {**Q, "street_address": "1 Ridge Rd", "city": "Waynesville", "state": "NC", "zip_code": "28786", "meter_id": ""}

    asked = home.post("/customer/utility-account", data=form)
    document = lxml_html.fromstring(asked.data)
    assert asked.status_code == 200 and b"We could not tell which electric company serves this address." in asked.data
    assert document.xpath('//select[@name="energy_company"]') and document.xpath('//input[@name="street_address"]/@value') == ["1 Ridge Rd"]
    assert app.load_household_profile("acct-1")["address"] == "12 Oak Ln, Asheville, NC"       # Nothing saved until a company is chosen.

    refused = home.post("/customer/utility-account", data={**form, "energy_company": "Made Up Power & Light"})
    assert lxml_html.fromstring(refused.data).xpath('//select[@name="energy_company"]')
    assert app.find_account("acct-1")["energy_company"] == "Duke Energy Progress, LLC"

    supported = app.list_energy_companies()[0]
    chosen = home.post("/customer/utility-account", data={**form, "energy_company": supported}, follow_redirects=True)
    assert b"Utility account details saved." in chosen.data
    assert app.find_account("acct-1")["energy_company"] == supported
    assert app.load_household_profile("acct-1")["address"] == "1 Ridge Rd, Waynesville, NC"


def test_only_a_manager_changes_house_or_utility_details(home):
    app.create_customer_user("viewer@example.com", "A Viewer", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, email="viewer@example.com")
    for path in ("/customer/house", "/customer/utility-account"):
        page = viewer.get(path, query_string=Q)
        assert page.status_code == 200 and b"view-only access" in page.data and b"<fieldset class=\"form-fieldset is-plain\" disabled" in page.data
    assert viewer.post("/customer/house", data={**Q, "year_built": "1900"}).status_code == 403
    assert viewer.post("/customer/utility-account", data={**Q, "street_address": "9 Elsewhere", "city": "X", "state": "NC", "zip_code": "28801"}).status_code == 403
    stranger = app.web_app.test_client()
    authorize_account("acct-9", email="stranger@example.com")
    customer_sign_in(stranger, email="stranger@example.com")
    assert stranger.get("/customer/house", query_string=Q, follow_redirects=False).status_code in (302, 403, 404)
    assert app.load_household_profile("acct-1")["address"] == "12 Oak Ln, Asheville, NC"


def test_heating_cooling_and_water_heating_are_offered_for_the_equipment_list_not_added(home):
    document, html = doc(home, "/customer/inventory")
    offered = document.xpath('//div[@id="profile-equipment"]//li')
    assert [item.xpath("string(strong)") for item in offered] == ["Heat pump", "Electric tank"]      # One heat pump, though it heats and cools.
    assert "Heating and Cooling" in offered[0].text_content() and "Water heater" in offered[1].text_content()
    assert app.list_load_items("acct-1") == []                                   # Nothing was added on anyone's behalf.
    prefilled = lxml_html.fromstring(home.get(offered[0].xpath(".//a/@href")[0]).data)
    assert prefilled.xpath('//form[@id="add-equipment"]//input[@name="label"]/@value') == ["Heat pump"]

    app.add_load_item("acct-1", "Heat pump", 1, 3500, False)
    document, _html = doc(home, "/customer/inventory")
    assert [item.xpath("string(strong)") for item in document.xpath('//div[@id="profile-equipment"]//li')] == ["Electric tank"]
    app.add_load_item("acct-1", "Electric tank water heater", 1, 4500, False)
    document, html = doc(home, "/customer/inventory")
    assert not document.xpath('//div[@id="profile-equipment"]')
    assert "Describe your house instead" in html and "Open virtual breaker box" in html
    # The house page no longer asks for them.
    assert b"heating_system" not in home.get("/customer/house", query_string=Q).data


def test_utility_and_data_is_three_pages_with_no_helper_keys_or_feed_links(home):
    readings, html = doc(home, "/customer/utility")
    assert "Your readings" in html and "Latest reading we have:" in html and "Reading coverage:" in html
    assert "Customer permission" not in html and "Connect" not in readings.xpath("string(//main)")
    permission, html = doc(home, "/customer/import-permission")
    assert "Customer permission" in html and "Latest reading we have:" not in html
    automatic, html = doc(home, "/customer/automatic-updates")
    assert "Automatic updates aren't available yet." in html and "Duke Energy Progress, LLC" in html
    assert [link.strip() for link in automatic.xpath('//div[@id="automatic-unavailable"]//a/text()')] == ["Upload a file", "Get my file"]
    for path in ("/customer/utility", "/customer/import-permission", "/customer/automatic-updates", "/customer/get-history", "/customer/history"):
        text = home.get(path, query_string=Q).get_data(as_text=True)
        for gone in ("helper", "chrome://", "One-time Duke code", "access_secret", "Export link", "Other approved feeds", 'name="access_method"', "duke/start"):
            assert gone not in text, (path, gone)
    # The review desk still has the feed form for the cases staff handle.
    staff = app.web_app.test_client()
    sign_in(staff)
    assert b"Other approved feeds" in staff.get("/utility", query_string=Q).data


def test_alert_settings_hold_the_rules_the_reference_day_and_the_email_choices(home, monkeypatch):
    monkeypatch.setenv("POWER_USAGE_ALERT_EMAILS_ENABLED", "1")
    document, html = doc(home, "/alert-rules")
    assert document.xpath('//input[@name="baseline_date"]') and "Tell me when something needs a look" in html
    saved = home.post("/alert-rules", data={**Q, "tz": "America/New_York", "night_start": "02:00", "night_end": "04:00", "min_night_kw": "1.0", "night_multiplier": "2.0", "baseline_date": "2024-01-01"}, follow_redirects=True)
    assert b"Rules saved." in saved.data and app.find_account("acct-1")["baseline_date"] == "2024-01-01"
    emails = home.post("/customer/alerts", data={**Q, "unusual_usage": "yes"}, follow_redirects=True)
    assert b"Email alerts saved." in emails.data and b"What counts as unusual for this home" in emails.data     # Back on Alert settings.
    # Sign-in and security holds the passkeys, and nothing about one home.
    security = home.get("/customer/security").get_data(as_text=True)
    assert "Sign in without a password" in security and "Tell me when something needs a look" not in security


def test_flagged_days_is_the_days_table_opened_on_the_flagged_ones(home):
    document, html = doc(home, "/customer/days", show="flagged")
    assert title(document) == "Flagged days" and "data-day-table-body" in html
    # The server chooses the flagged days; the page script is not involved.
    assert document.xpath('//a[@data-day-filter][@aria-current="true"]/text()') == ["Flagged"]
    assert 'get("show")' not in (Path(app.__file__).parent / "static" / "app.js").read_text()
    plain, _html = doc(home, "/customer/days")
    assert title(plain) == "Days"


@pytest.mark.parametrize("value, expected", [
    ("2026-10-05", "October 5th, 2026"), ("2024-07-01", "July 1st, 2024"), ("2024-07-02", "July 2nd, 2024"),
    ("2024-07-03", "July 3rd, 2024"), ("2024-07-11", "July 11th, 2024"), ("2024-07-12", "July 12th, 2024"),
    ("2024-07-13", "July 13th, 2024"), ("2024-07-21", "July 21st, 2024"), ("2024-07-22", "July 22nd, 2024"),
    ("2024-07-23", "July 23rd, 2024"), ("2024-07-31", "July 31st, 2024"), ("2026-12-08T17:48:40", "December 8th, 2026"),
    ("not a date", "not a date"), ("", ""), (None, ""), ("2024-13-40", "2024-13-40"),
])
def test_dates_are_written_the_way_people_say_them(value, expected):
    assert app.long_date(value) == expected


def test_times_and_parts_of_an_address():
    assert app.long_datetime("2026-12-08T17:48:40") == "December 8th, 2026 at 5:48 p.m."
    assert app.long_datetime("2026-12-09 09:00") == "December 9th, 2026 at 9:00 a.m."
    assert app.long_datetime("2026-12-09T00:05:00") == "December 9th, 2026 at 12:05 a.m."
    assert app.long_datetime("2026-12-09") == "December 9th, 2026"
    assert home_profile.split_address("12 Oak Ln, Portland, OR 97201") == {"street_address": "12 Oak Ln", "city": "Portland", "state": "OR"}
    assert home_profile.split_address("Apt 4, 12 Oak Ln, Portland, Oregon") == {"street_address": "Apt 4, 12 Oak Ln", "city": "Portland", "state": "OR"}
    assert home_profile.split_address("33 Winterberry Lane") == {"street_address": "33 Winterberry Lane", "city": "", "state": ""}
    assert home_profile.split_address(None) == {"street_address": "", "city": "", "state": ""}


def test_the_homepage_preview_shows_what_my_home_shows(home):
    """The public preview is drawn by the same template as the signed-in page, with sample figures."""
    app.add_customer_account_note("acct-1", app.get_customer_user_by_email("owner@example.com"), "2024-01-01", "Space heater in the garage overnight")
    public = home.get("/", base_url="https://homeenergywatch.com")
    assert public.status_code == 200
    page, html = lxml_html.fromstring(public.data), public.get_data(as_text=True)
    real, _html = doc(home, "/customer")

    preview = page.xpath('//div[@aria-label="Sample of the My Home page"]')[0]
    shown = [text.strip() for text in preview.xpath('.//div[contains(@class, "hew-dash-nav")]/span[not(contains(@class, "hew-brand"))]/text()') if text.strip()]
    assert shown == menu(real)[:7] == ["My Home", "Usage", "Changes", "Compare", "Notes", "My House", "Utility & Data"]

    def words(cards):
        """Everything a card says, with the figures and dates taken out."""
        import re
        said = []
        for card in cards:
            text = " ".join(card.text_content().split())
            text = re.sub(r"[A-Z][a-z]+ \d{1,2}(st|nd|rd|th), \d{4}", "DATE", text)
            text = re.sub(r"\(?\d{1,2}:\d{2}(–\d{1,2}:\d{2})? [ap]\.m\.\)?", "TIME", text)
            text = re.sub(r"“.*?”", "NOTE", text)
            said.append(re.sub(r"[+]?\d[\d,.]*", "N", text).replace("day with", "days with").replace("night →", "nights →").replace("jump →", "jumps →").replace("N note Latest", "N notes Latest"))
        return said
    sample = words(preview.xpath('.//div[contains(@class, "home-cards")]/section'))
    signed_in = words(real.xpath('//div[contains(@class, "home-cards")]/section'))
    assert len(sample) == 6 and len(signed_in) >= 5 and signed_in == sample[:len(signed_in)]      # This test home has no sudden jump to show.
    assert not preview.xpath(".//a") and "Sample data" in preview.text_content()       # A picture of the page, not a way into it.

    hero = page.xpath('//aside[contains(@class, "hew-hero-preview")]')[0].text_content()
    assert "Sample data" in hero and "days measured" in hero and "flagged nights" in hero and "Highest overnight use" in hero
    # Nothing the signed-in page does not have.
    for gone in ("kWh", "Insights", "New insights", "Key insight", "Usage Explorer", "Appliances</span>", "Properties", "Last 30 Days", "Energy used", "↑ 4%"):
        assert gone not in preview.text_content() and gone not in hero, gone
    assert "Some utilities can send it automatically" not in html


def test_the_homepage_questions_say_only_what_is_true_today(home):
    import utility_guides
    public = home.get("/", base_url="https://homeenergywatch.com")
    page, text = lxml_html.fromstring(public.data), " ".join(lxml_html.fromstring(public.data).xpath('string(//div[contains(@class, "hew-faq")])').split())
    assert [question.strip() for question in page.xpath('//div[contains(@class, "hew-faq")]//summary/text()')] == [
        "Will this work with my electric utility?", "What do I need to get started?", "Do I need to install anything?",
        "How much history do I need?", "How often do my readings update?", "What does a flag mean, and what should I do?",
        "Can I manage more than one home?", "Who can see my account and readings?", "What can I download or print?",
    ]
    # The figures in the answers are the ones the product uses.
    assert f"download guides for {len(utility_guides.UTILITY_DOWNLOAD_GUIDES)} utilities" in text
    labels = {plan["price_label"] for plan in app.list_offered_billing_plans()}
    assert {"$9.99 / month", "$99.99 / year"} <= labels and "$9.99 a month or $99.99 a year" in text
    assert "Automatic updates aren't available yet." in text
    assert "does not prove a fault, theft or a billing error" in text
    assert "Approved reviewers at your state's utility commission can read your home's record but cannot change it, and every look is recorded." in text
    for gone in ("connect automatically", "switched on for your account", "ZIP", "everything on file", "Duke"):
        assert gone not in text, gone


def test_the_privacy_notice_says_who_at_a_commission_can_read_a_home(home, monkeypatch):
    import commission_review
    page = home.get("/privacy", base_url="https://homeenergywatch.com")
    text = " ".join(lxml_html.fromstring(page.data).xpath('string(//section[@id="commission-review"])').split())
    assert "State utility commission review" in text
    for said in (
        "Approved reviewers at the public utility commission for the state your home is in can read your home's record.",
        "You are not asked to opt in, and a commission in another state cannot read your home's record.",
        "A reviewer can add, edit or delete their own notes, but cannot edit or delete customer notes or change, upload, download or delete other account data.",
        "Home Energy Watch approves each reviewer before they can read any home.",
        "we record who they are, which commission they work for, what they opened, and when",
    ):
        assert said in text, said
    # Everything the in-app notice lists as visible or hidden is accounted for here too.
    for word in ("readings", "reports", "profile", "service address", "equipment", "breaker box", "notes", "rules", "map",
                 "sign-in", "email address", "people you gave access to", "billing"):
        assert word in text, word
    assert len(commission_review.VISIBLE) == 5 and len(commission_review.HIDDEN) == 5      # A new line there needs a line here.
    assert b"reviewers assigned to that electric account" not in page.data
    # The in-app notice no longer names a page customers do not have.
    notice = home.get("/commission-review", query_string=Q).get_data(as_text=True)
    assert "Household Guide" not in notice and "Billing, payment and subscription details" in notice
    monkeypatch.setenv("POWER_HOUSEHOLD_GUIDE", "1")
    assert "Household Guide" in home.get("/commission-review", query_string=Q).get_data(as_text=True)


def test_the_privacy_notice_carries_its_own_date_and_promises_no_archive(home):
    privacy = home.get("/privacy", base_url="https://homeenergywatch.com").get_data(as_text=True)
    assert app.CURRENT_PRIVACY_VERSION == "2026-12-09" and "Effective December 9th, 2026" in privacy
    assert "account archive" not in privacy and "You can withdraw utility-data permission and ask us to correct or delete account information." in privacy
    # The terms and the data permission did not change, so their dates did not either.
    assert (app.CURRENT_TERMS_VERSION, app.CURRENT_UTILITY_AUTHORIZATION_VERSION) == ("2026-07-21", "2026-07-21")
    assert "Effective July 21st, 2026" in home.get("/terms", base_url="https://homeenergywatch.com").get_data(as_text=True)
    assert "Effective July 21st, 2026" in home.get("/utility-data-authorization", base_url="https://homeenergywatch.com").get_data(as_text=True)
    features = home.get("/features", base_url="https://homeenergywatch.com").get_data(as_text=True)
    assert "account archive" not in features and "ZIP" not in features
    # A new customer's acceptance is recorded against the notice as it reads now.
    app.create_customer_user("new@example.com", "New Person", "customer-password-123")
    with app.get_db_connection() as conn:
        app.record_customer_policy_acceptance(conn, int(app.get_customer_user_by_email("new@example.com")["id"]),
                                              accepted_at=app.timestamp_now(), remote_hash=None, user_agent_hash=None)
        row = conn.execute("SELECT terms_version, privacy_version FROM customer_policy_acceptances ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["terms_version"], row["privacy_version"]) == ("2026-07-21", "2026-12-09")
