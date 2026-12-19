"""Utility commission review: a commission reads the homes in its own state, read-only, and every look is recorded."""
import re

import pandas as pd
import pytest

import app
import commission_directory
import commission_review
import home_compare
from test_access_control import COMMISSION_EMAIL, commission_sign_in, nc_account, sc_account
from test_app import authorize_account, bootstrap_staff, configure_tmp_paths, customer_sign_in, email_token_sign_in, sign_in


@pytest.fixture
def site(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "off"})
    # No address lookups leave the test: a home has a position only when the test saves one.
    monkeypatch.setattr(app.weather_noaa, "locate", lambda *args, **kwargs: None)
    app.ensure_data_dirs()
    return app


def nc_commission_id():
    return next(int(item["id"]) for item in app.list_commission_organizations() if item["jurisdiction_code"] == "NC")


def add_readings(account, first="2024-04-01", days=10, watts=1000):
    moment = pd.Timestamp(first, tz="America/New_York")
    end = moment + pd.Timedelta(days=days)
    with app.get_db_connection() as conn:
        while moment < end:
            conn.execute(
                "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, 3600, ?, 'x.csv', '2024-12-01T00:00:00')",
                (account["id"], int(moment.timestamp()), watts))
            moment = moment + pd.Timedelta(hours=1)
        conn.commit()


def actions():
    return [event["action"] for event in app.list_audit_events(page=1)["events"]]


def reviews(**wanted):
    """What the review record holds, oldest first, optionally only the entries matching some fields."""
    found = [event for event in reversed(app.list_audit_events(action="commission.review", per_page=100)["events"])]
    return [event["metadata"] | {"account_number": event["account_number"], "actor_type": event["actor_type"]}
            for event in found if all(event["metadata"].get(key) == value for key, value in wanted.items())]


# --- A commission reads the homes in its own state; nobody is asked ----------------------------


def test_a_reviewer_sees_every_home_in_their_state_without_anyone_opting_in(site):
    nc_account("acct-raleigh")
    nc_account("acct-asheville")
    sc_account("acct-columbia")
    client = app.web_app.test_client()
    reviewer = commission_sign_in(client)

    listed = {item["account_number"] for item in app.list_commission_accounts(int(reviewer["id"]))}
    assert listed == {"acct-raleigh", "acct-asheville"}
    assert app.commission_can_view_account(int(reviewer["id"]), "acct-raleigh") is True
    assert b"1 E Edenton St" in client.get("/account", query_string={"account_number": "acct-raleigh"}).data
    # There is no permission to give: no table for it, and nothing on the home's page to tick.
    with app.get_db_connection() as conn:
        assert not app.table_exists(conn, "commission_consents")


def test_a_home_in_another_state_is_out_of_reach(site):
    nc_account("acct-raleigh")
    sc_account("acct-columbia")
    app.save_account_profile("acct-columbia", display_name="Palmetto House")
    client = app.web_app.test_client()
    reviewer = commission_sign_in(client)

    assert app.commission_can_view_account(int(reviewer["id"]), "acct-columbia") is False
    for path in ("/", "/days", "/account", "/inventory", "/notes"):
        response = client.get(path, query_string={"account_number": "acct-columbia"})
        assert response.status_code == 200, path          # They are shown their own first home instead.
        assert b"Gervais" not in response.data and b"Palmetto House" not in response.data, path
    for path in ("/day-report", "/breaker-box", "/compare-homes", "/period-report/month", "/whats-normal", "/alert-rules"):
        response = client.get(path, query_string={"account_number": "acct-columbia"})
        assert response.status_code == 403, path
        assert b"Gervais" not in response.data and b"Palmetto House" not in response.data, path
    assert client.get("/api/day-detail", query_string={"account_number": "acct-columbia", "date": "2024-04-01"}).status_code == 403


def test_a_home_with_no_state_or_a_closed_account_is_on_no_commissions_list(site):
    authorize_account("acct-nowhere", email="owner@example.com")
    app.save_household_profile("acct-nowhere", {"address": "9 Pine Rd", "zip_code": "27601"})      # A ZIP code alone picks nobody.
    nc_account("acct-closed")
    nc_account("acct-open")
    app.set_account_disabled("acct-closed", True)
    client = app.web_app.test_client()
    reviewer = commission_sign_in(client)

    assert [item["account_number"] for item in app.list_commission_accounts(int(reviewer["id"]))] == ["acct-open"]
    assert app.commission_can_view_account(int(reviewer["id"]), "acct-nowhere") is False
    assert app.commission_can_view_account(int(reviewer["id"]), "acct-closed") is False
    assert client.get("/breaker-box", query_string={"account_number": "acct-closed"}).status_code == 403


def test_an_address_at_the_commission_is_not_enough_without_approval(site):
    nc_account("acct-raleigh")
    client = app.web_app.test_client()
    reviewer = commission_sign_in(client, approve=False)

    assert app.commission_can_view_account(int(reviewer["id"]), "acct-raleigh") is False
    assert app.list_commission_accounts(int(reviewer["id"])) == []
    waiting = client.get("/")
    assert b"Your access is waiting for approval" in waiting.data
    assert b"acct-raleigh" not in waiting.data and b"Edenton" not in waiting.data
    assert client.get("/breaker-box", query_string={"account_number": "acct-raleigh"}).status_code == 403
    assert b"Edenton" not in client.get("/account", query_string={"account_number": "acct-raleigh"}).data

    commission_review.approve(app, int(reviewer["id"]), by_email="owner@example.com")
    assert b"1 E Edenton St" in client.get("/account", query_string={"account_number": "acct-raleigh"}).data


def test_lookalike_and_shared_domains_match_no_commission(site):
    app.ensure_data_dirs()
    with app.get_db_connection():
        pass
    assert app.get_commission_for_email("someone@ncuc.gov")["jurisdiction_code"] == "NC"
    for email in ("someone@ncuc.gov.example.com", "someone@notncuc.gov", "someone@ncuc.gov.co", "someone@mail.ncuc.gov",
                  "someone@ky.gov", "someone@nd.gov", "someone@wyo.gov", "someone@delaware.gov", "someone@wisconsin.gov",
                  "someone@nc.gov", "someone@gmail.com"):
        assert app.get_commission_for_email(email) is None, email


# --- The household is told, not asked ----------------------------------------------------------


def test_the_homes_page_says_which_commission_can_read_it_and_what_it_sees(site):
    nc_account("acct-raleigh", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)

    page = client.get("/commission-review", query_string={"account_number": "acct-raleigh"})
    assert page.status_code == 200
    assert b"North Carolina Utilities Commission" in page.data and b"Can read this home" in page.data
    assert b"South Carolina" not in page.data                       # Only the commission for the home's own state.
    assert b"Household Guide" not in page.data                           # The Guide is off, so it is not named.
    for line in commission_review.VISIBLE + tuple(line for line in commission_review.HIDDEN if "Household Guide" not in line):
        assert line.split(":")[0][:40].replace("'", "&#39;").encode() in page.data
    assert b"Every page a reviewer opens is recorded" in page.data
    # Nothing to tick, allow or stop: the page has no form of its own and takes no changes.
    assert b"Allow North Carolina" not in page.data and b'name="commission_id"' not in page.data
    assert client.post("/commission-review", data={"account_number": "acct-raleigh", "action": "stop"}).status_code == 405
    assert app.commission_can_view_account(int(commission_sign_in(app.web_app.test_client())["id"]), "acct-raleigh") is True


def test_staff_and_viewers_see_the_same_notice_and_strangers_do_not(site):
    nc_account("acct-raleigh", email="owner@example.com")
    app.create_customer_user("viewer@example.com", "A Viewer", "customer-password-123")
    app.add_account_access_email("acct-raleigh", "viewer@example.com", access_level="Viewer")
    query = {"account_number": "acct-raleigh"}

    viewer = app.web_app.test_client()
    customer_sign_in(viewer, email="viewer@example.com")
    assert b"Can read this home" in viewer.get("/commission-review", query_string=query).data
    staff = app.web_app.test_client()
    sign_in(staff)
    assert b"Can read this home" in staff.get("/commission-review", query_string=query).data

    stranger = app.web_app.test_client()
    authorize_account("acct-elsewhere", email="stranger@example.com")
    customer_sign_in(stranger, email="stranger@example.com")
    response = stranger.get("/commission-review", query_string=query, follow_redirects=False)
    assert response.status_code in (302, 403, 404) and b"North Carolina" not in response.data


def test_a_home_with_no_state_in_its_address_is_told_no_commission_can_read_it(site):
    authorize_account("acct-nowhere", email="owner@example.com")
    app.save_household_profile("acct-nowhere", {"address": "9 Pine Rd", "zip_code": "27601"})
    client = app.web_app.test_client()
    customer_sign_in(client)
    page = client.get("/commission-review", query_string={"account_number": "acct-nowhere"})
    assert b"We cannot tell which state this home is in, so no commission can read it" in page.data
    assert b"Can read this home" not in page.data

    sc_account("acct-columbia", email="owner@example.com")
    other = client.get("/commission-review", query_string={"account_number": "acct-columbia"})
    assert b"Public Service Commission of South Carolina" in other.data and b"North Carolina" not in other.data


# --- Moving away, or a reviewer's approval being taken back, takes effect at once ---------------


def test_a_home_that_moves_to_another_state_leaves_the_old_commission(site):
    nc_account("acct-moving")
    client = app.web_app.test_client()
    reviewer = commission_sign_in(client)
    assert app.commission_can_view_account(int(reviewer["id"]), "acct-moving") is True

    app.save_household_profile("acct-moving", {"address": "1100 Gervais St, Columbia, SC", "zip_code": "29201"})

    assert app.commission_can_view_account(int(reviewer["id"]), "acct-moving") is False
    assert client.get("/day-report", query_string={"account_number": "acct-moving"}).status_code == 403
    assert b"Gervais" not in client.get("/account", query_string={"account_number": "acct-moving"}).data


def test_the_owner_approves_reviewers_and_can_take_it_back(site):
    nc_account("acct-raleigh")
    reviewer_client = app.web_app.test_client()
    reviewer = commission_sign_in(reviewer_client, approve=False)
    owner = app.web_app.test_client()
    sign_in(owner)

    listing = owner.get("/admin/commission-preview")
    assert COMMISSION_EMAIL.encode() in listing.data and b"Waiting for you" in listing.data

    owner.post(f"/admin/commission-reviewers/{reviewer['id']}", data={"action": "approve"})
    assert reviewer_client.get("/breaker-box", query_string={"account_number": "acct-raleigh"}).status_code == 200
    assert b"1 E Edenton St" in reviewer_client.get("/account", query_string={"account_number": "acct-raleigh"}).data

    owner.post(f"/admin/commission-reviewers/{reviewer['id']}", data={"action": "withdraw"})
    assert reviewer_client.get("/breaker-box", query_string={"account_number": "acct-raleigh"}).status_code == 403
    assert b"Your access is waiting for approval" in reviewer_client.get("/account", query_string={"account_number": "acct-raleigh"}).data
    assert "commission.reviewer_approved" in actions() and "commission.reviewer_withdrawn" in actions()

    # A reviewer cannot approve anyone, themselves included.
    commission_review.approve(app, int(reviewer["id"]), by_email="owner@example.com")
    commission_review.withdraw(app, int(reviewer["id"]))
    reviewer_client.post(f"/admin/commission-reviewers/{reviewer['id']}", data={"action": "approve"})
    assert app.commission_can_view_account(int(reviewer["id"]), "acct-raleigh") is False


# --- What a reviewer can open, and what they cannot do --------------------------------------


def test_a_reviewer_reads_everything_about_an_allowed_home(site):
    account = nc_account("acct-raleigh")
    add_readings(account)
    app.add_load_item("acct-raleigh", "Basement dehumidifier", 1, 480, True)
    client = app.web_app.test_client()
    commission_sign_in(client)
    query = {"account_number": "acct-raleigh"}

    pages = {
        "/": b"acct-raleigh", "/alerts": b"Spike intervals", "/days": b"2024-04-0", "/hourly": b"hour",
        "/day-report": b"2024", "/period-report/week": b"with readings", "/period-report/month": b"April 2024",
        "/period-report/year": b"2024", "/whats-normal": b"normal", "/compare": b"Compare",
        "/account": b"1 E Edenton St", "/inventory": b"Basement dehumidifier", "/breaker-box": b"breaker",
        "/notes": b"otes", "/alert-rules": b"What counts as unusual", "/compare-homes": b"Where they are",
    }
    for path, expected in pages.items():
        response = client.get(path, query_string=query)
        assert response.status_code == 200, path
        assert expected in response.data, path

    menu = client.get("/", query_string=query).data
    for label in (b"Inventory", b"Breaker box", b"Compare homes", b"Profile"):
        assert label in menu
    for hidden in (b">Upload<", b">Team<", b">Billing<", b"Commission review</span>", b"Household Guide", b">People<"):
        assert hidden not in menu

    # What the household was told stays hidden is refused outright, not just left off the menu.
    for path in ("/people", "/utility", "/history", "/get-history", "/home-setup", "/ask", "/setup", "/commission-review"):
        response = client.get(path, query_string=query)
        assert response.status_code == 403, path
        assert b"owner" not in response.data and b"Edenton" not in response.data, path


def test_a_reviewer_cannot_change_take_away_or_administer_anything(site):
    account = nc_account("acct-raleigh", email="owner@example.com")
    add_readings(account, days=2)
    report = app.OUTPUT_DIR / "raleigh-report.csv"
    report.write_text("date,flagged\n")
    app.register_report_artifacts("acct-raleigh", [report])
    client = app.web_app.test_client()
    commission_sign_in(client)
    account_field = {"account_number": "acct-raleigh"}

    writes = [
        ("/alert-rules", {**account_field, "tz": "America/Chicago"}),
        ("/breaker-box/main", {**account_field, "main_amps": "200"}),
        ("/day-report/labels", {**account_field, "date": "2024-04-01", "kind": "laundry"}),
        ("/commission-review", account_field),
        ("/account-access", {**account_field, "email": "friend@example.com"}),
        ("/household-profile", {**account_field, "address": "2 Other St, Raleigh, NC"}),
        ("/setup", {**account_field, "step": "home", "address": "2 Other St, Raleigh, NC"}),
        ("/upload", account_field),
        ("/api/household-assistant", account_field),
    ]
    for path, form in writes:
        assert client.post(path, data=form).status_code in (403, 404, 405), path
    assert app.load_household_profile("acct-raleigh")["address"] == "1 E Edenton St, Raleigh, NC"
    assert app.alert_rules.for_account(app, "acct-raleigh")["tz"] == "America/New_York"

    assert client.get(f"/reports/{report.name}").status_code == 404
    assert client.get("/api/files").status_code == 403
    assert client.get("/audit/export.csv", follow_redirects=False).status_code in (302, 403)
    assert client.get("/commission-review", query_string=account_field).status_code == 403
    for path in ("/staff", "/admin", "/admin/team", "/admin/billing", "/admin/commission-preview", "/audit", "/data-requests"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code in (302, 403), path
        assert b"owner@example.com" not in response.data, path

    # The household's sign-in details and the people it shared with stay out of sight.
    for path in ("/", "/account", "/days"):
        assert b"owner@example.com" not in client.get(path, query_string=account_field).data, path


def test_the_three_kinds_of_sign_in_stay_separate(site):
    nc_account("acct-raleigh", email="owner@example.com")
    # The same address being given customer access to a home does not make a reviewer a manager of it.
    app.add_account_access_email("acct-raleigh", COMMISSION_EMAIL, access_level="Manager")
    client = app.web_app.test_client()
    commission_sign_in(client)

    assert client.post("/alert-rules", data={"account_number": "acct-raleigh", "tz": "America/Chicago"}).status_code == 403
    assert client.get("/customer", follow_redirects=False).status_code in (302, 403)
    assert client.get("/admin/commission-preview", follow_redirects=False).status_code in (302, 403)
    assert app.alert_rules.for_account(app, "acct-raleigh")["tz"] == "America/New_York"


# --- Every look is written down ----------------------------------------------------------------


def test_each_page_a_reviewer_opens_is_recorded_with_who_what_and_which_days(site):
    account = nc_account("acct-raleigh")
    behind = nc_account("acct-behind")
    sc_account("acct-columbia")
    add_readings(account)
    add_readings(behind, first="2024-04-03")
    client = app.web_app.test_client()
    reviewer = commission_sign_in(client)
    query = {"account_number": "acct-raleigh"}

    client.get("/day-report", query_string={**query, "date": "2024-04-04"})
    client.get("/day-report", query_string=query)                                        # No day named: the latest one is shown.
    client.get("/period-report/month", query_string=query)
    client.get("/compare", query_string={**query, "left_start": "2024-04-01", "left_end": "2024-04-03", "right_start": "2024-04-05", "right_end": "2024-04-07"})
    client.get("/compare-homes", query_string={**query, "home": ["acct-behind"]})
    client.get("/inventory", query_string=query)
    client.get("/breaker-box", query_string={"account_number": "acct-columbia"})          # Another state: refused.
    client.get("/people", query_string=query)                                             # Closed to reviewers: refused.
    client.post("/alert-rules", data={**query, "tz": "America/Chicago"})                   # A change: refused.
    client.get("/inventory", query_string={"account_number": "acct-columbia"})            # Shown their own home instead.

    seen = reviews()
    assert all(entry["reviewer"] == COMMISSION_EMAIL and entry["commission"] == "North Carolina Utilities Commission" for entry in seen)
    assert all(entry["commission_id"] == nc_commission_id() and entry["actor_type"] == "commission" for entry in seen)
    by_page = {}
    for entry in seen:
        by_page.setdefault(entry["page"], []).append(entry)

    named, latest = by_page["day_report_page"]
    assert (named["account"], named["from"], named["to"], named["outcome"]) == ("acct-raleigh", "2024-04-04", "2024-04-04", "shown")
    assert (latest["from"], latest["to"]) == ("2024-04-10", "2024-04-10")                 # The day that was actually on the screen.
    month = by_page["period_report_page"][0]
    assert (month["period"], month["outcome"], month["account_number"]) == ("month", "shown", "acct-raleigh") and "from" not in month
    assert (by_page["compare_page"][0]["from"], by_page["compare_page"][0]["to"]) == ("2024-04-01", "2024-04-07")
    homes = by_page["compare_homes_page"][0]
    assert homes["homes"] == ["acct-raleigh", "acct-behind"] and (homes["from"], homes["to"]) == ("2024-04-03", "2024-04-10")

    refused = by_page["breaker_box_page"][0]
    assert (refused["account"], refused["outcome"], refused["status"]) == ("acct-columbia", "refused", 403)
    assert (by_page["people_page"][0]["outcome"], by_page["people_page"][0]["status"]) == ("refused", 403)
    change = by_page["alert_rules_page"][0]
    assert (change["method"], change["outcome"]) == ("POST", "refused")
    own, swapped = by_page["inventory_page"]
    assert (own["account"], own["outcome"]) == ("acct-raleigh", "shown") and "asked_for" not in own
    assert (swapped["asked_for"], swapped["outcome"]) == ("acct-columbia", "shown") and swapped["account"] in ("acct-raleigh", "acct-behind")

    # Names, numbers and dates only: nothing from the readings or the profile is copied into the record.
    assert not any("Edenton" in str(entry) or "kWh" in str(entry) for entry in seen)
    assert app.verify_audit_chain()["valid"] is True

    owner = app.web_app.test_client()
    sign_in(owner)
    history = owner.get("/admin/commission-preview").data.decode()
    assert "Review history" in history and COMMISSION_EMAIL in history
    assert "/day-report" in history and "2024-04-04" in history and "2024-04-03 to 2024-04-10" in history
    assert "<strong>Refused</strong>" in history and "asked for acct-columbia" in history
    assert len(reviews()) == len(seen)                     # The owner reading the history is not itself a review.
    assert reviewer["email"] == COMMISSION_EMAIL


def test_a_reviewer_waiting_for_approval_and_an_owner_previewing_are_told_apart(site):
    nc_account("acct-raleigh")
    waiting = app.web_app.test_client()
    commission_sign_in(waiting, approve=False)
    waiting.get("/", query_string={"account_number": "acct-raleigh"})
    waiting.get("/breaker-box", query_string={"account_number": "acct-raleigh"})
    assert [entry["outcome"] for entry in reviews(reviewer=COMMISSION_EMAIL)][-2:] == ["waiting for approval", "refused"]

    before = len(reviews())
    owner = app.web_app.test_client()
    sign_in(owner)
    owner.post("/admin/commission-preview", data={"commission_id": nc_commission_id()})
    owner.get("/", query_string={"account_number": "acct-raleigh"})
    owner.get("/inventory", query_string={"account_number": "acct-raleigh"})
    assert len(reviews()) == before                         # The owner trying the commission view is not a reviewer.


# --- Comparing homes, with pins ---------------------------------------------------------------


def test_a_reviewer_compares_only_homes_in_their_state(site):
    first = nc_account("acct-front")
    second = nc_account("acct-behind")
    elsewhere = sc_account("acct-columbia")
    for account, watts in ((first, 1000), (second, 3000), (elsewhere, 500)):
        add_readings(account, watts=watts)
    app.save_account_profile("acct-columbia", display_name="Palmetto House")
    app.save_household_weather_location("acct-front", 35.78050, -78.63900, "Raleigh")
    app.save_household_weather_location("acct-behind", 35.78085, -78.63900, "Raleigh")     # About 130 ft due north.
    app.save_household_weather_location("acct-columbia", 34.00070, -81.03480, "Columbia")
    client = app.web_app.test_client()
    commission_sign_in(client)

    page = client.get("/compare-homes", query_string={"account_number": "acct-front", "home": ["acct-behind", "acct-columbia"]})
    text = page.data.decode()

    assert page.status_code == 200
    assert "2 homes side by side" in text
    assert "Account acct-front" in text and "Account acct-behind" in text
    assert "Palmetto House" not in text and "acct-columbia" not in text and "Gervais" not in text   # Asked for by number, still not shown.
    assert text.count('class="map-pin"') == 2
    assert "basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/16/" in text
    assert re.search(r"1[23]0 ft", text) and "2 is north of 1" in text
    assert "24.0 kWh" in text and "72.0 kWh" in text                             # 1 kW and 3 kW for 24 hours.
    assert "April 1st, 2024 to April 10th, 2024" in text
    assert "commission.homes_compared" in actions()
    assert "35.78" not in text and "-78.63" not in text                          # Pins, not coordinates.


def test_staff_and_households_get_the_same_page_for_the_homes_they_can_open(site):
    mine = nc_account("acct-mine", email="owner@example.com")
    other = nc_account("acct-rental", email="owner@example.com")
    nc_account("acct-stranger", email="someone@example.com")
    add_readings(mine)
    add_readings(other, first="2024-04-05", watts=2000)
    app.save_household_weather_location("acct-mine", 35.7805, -78.6390, "Raleigh")

    household = app.web_app.test_client()
    customer_sign_in(household)
    page = household.get("/compare-homes", query_string={"account_number": "acct-mine", "home": ["acct-rental", "acct-stranger"]}).data.decode()
    assert "2 homes side by side" in page
    assert "Account acct-mine" in page and "Account acct-rental" in page and "acct-stranger" not in page
    assert "April 5th, 2024 to April 10th, 2024" in page, re.findall(r"Every home is measured[^.]*", page)   # The days both homes have.
    assert "Not on the map" in page and "Account acct-rental" in page.split("Not on the map")[1][:200]
    assert page.count('class="map-pin"') == 1
    assert household.get("/compare-homes", query_string={"account_number": "acct-stranger"}, follow_redirects=False).status_code in (302, 403, 404)

    staff = app.web_app.test_client()
    sign_in(staff)
    alone = staff.get("/compare-homes", query_string={"account_number": "acct-mine"}).data.decode()
    assert "Compare this home with others" in alone and "acct-stranger" in alone       # Staff choose from every home.
    photo = staff.get("/compare-homes", query_string={"account_number": "acct-mine", "home": ["acct-stranger"], "layer": "photo"}).data.decode()
    assert "USGSImageryOnly/MapServer/tile/" in photo and "2 homes side by side" in photo


def test_the_map_places_pins_where_the_homes_are():
    front = {"n": 1, "name": "Front", "latitude": 35.78050, "longitude": -78.63900}
    behind = {"n": 2, "name": "Behind", "latitude": 35.78085, "longitude": -78.63900}
    far = {"n": 3, "name": "Across town", "latitude": 35.90000, "longitude": -78.50000}

    near = home_compare.build_map([front, behind])
    assert near["tiles"] and all("/tile/16/" in tile["href"] for tile in near["tiles"])      # Neighbours: the deepest level there is.
    one, two = near["pins"]
    assert abs(one["x"] - two["x"]) < 0.5 and two["y"] < one["y"]                            # Same street line, north is up.
    assert 100 < one["y"] - two["y"] < 500                                                   # Far enough apart to tell them from each other.
    assert all(0 < pin["x"] < home_compare.VIEW_W and 0 < pin["y"] < home_compare.VIEW_H for pin in near["pins"])
    # Web Mercator at level 16: 35.7805 N, 78.639 W falls in row 25784, column 18452 (worked by hand from the tile formula).
    assert any(tile["href"].endswith("/tile/16/25784/18452") for tile in near["tiles"])

    wide = home_compare.build_map([front, behind, far])
    zoom = int(wide["tiles"][0]["href"].split("/tile/")[1].split("/")[0])
    assert zoom < 16 and len(wide["tiles"]) <= 30
    assert all(0 < pin["x"] < home_compare.VIEW_W and 0 < pin["y"] < home_compare.VIEW_H for pin in wide["pins"])

    same = home_compare.build_map([front, {**front, "n": 2, "name": "Upstairs flat"}])
    assert same["pins"][0]["x"] != same["pins"][1]["x"] and same["pins"][1]["stacked"]       # Both pins can be seen.
    assert home_compare.build_map([{"n": 1, "name": "No address", "latitude": None, "longitude": None}]) is None
    assert home_compare.build_map([front], "satellite-from-somewhere")["layer"] == "streets"


def test_distance_and_direction_between_homes():
    front, behind = (35.78050, -78.63900), (35.78085, -78.63900)
    assert 38 < home_compare.distance_m(front, behind) < 40
    assert home_compare.direction(front, behind) == "north" and home_compare.direction(behind, front) == "south"
    assert home_compare.direction(front, (35.78050, -78.63800)) == "east"
    assert home_compare.direction(front, (35.78120, -78.63815)) == "north-east"
    assert home_compare.distance_text(39) == "130 ft"
    assert home_compare.distance_text(1609.344 * 2.5) == "2.50 mi"
    found = home_compare.pairs([
        {"n": 1, "name": "A", "latitude": front[0], "longitude": front[1]},
        {"n": 2, "name": "B", "latitude": 35.9, "longitude": -78.5},
        {"n": 3, "name": "C", "latitude": behind[0], "longitude": behind[1]},
        {"n": 4, "name": "D", "latitude": None, "longitude": None},
    ])
    assert [(pair["from_n"], pair["to_n"]) for pair in found] == [(1, 3), (1, 2), (2, 3)] or [(pair["from_n"], pair["to_n"]) for pair in found][0] == (1, 3)
    assert len(found) == 3 and found[0]["direction"] == "north"


def test_the_days_compared_are_days_every_home_has():
    a = [f"2024-03-{day:02d}" for day in range(1, 32)] + [f"2024-04-{day:02d}" for day in range(1, 31)]
    b = [f"2024-04-{day:02d}" for day in range(10, 21)]
    assert home_compare.shared_range([a, b], None, None) == ("2024-04-10", "2024-04-20")
    assert home_compare.shared_range([a], None, None) == ("2024-04-01", "2024-04-30")           # Thirty days at most.
    assert home_compare.shared_range([a, b], "2024-03-05", "2024-03-07") == ("2024-03-05", "2024-03-07")
    assert home_compare.shared_range([a, b], "2024-03-09", "2024-03-07") == ("2024-04-10", "2024-04-20")   # Backwards: ignored.
    assert home_compare.shared_range([[], []], None, None) == (None, None)

    rows = [{"date": "2024-04-10", "total_kwh": 20.0, "max_kw": 4.0, "suspicious": True},
            {"date": "2024-04-12", "total_kwh": 40.0, "max_kw": 9.5, "suspicious": False},
            {"date": "2024-05-01", "total_kwh": 99.0, "max_kw": 99.0, "suspicious": True}]
    figures = home_compare.summarise(rows, "2024-04-10", "2024-04-20")
    assert (figures["days_measured"], figures["days_in_range"], figures["total_kwh"], figures["average_kwh"]) == (2, 11, 60.0, 30.0)
    assert (figures["peak_kw"], figures["flagged_days"], figures["highest_day"], figures["highest_kwh"]) == (9.5, 1, "2024-04-12", 40.0)
    assert home_compare.summarise([], "2024-04-10", "2024-04-20")["total_kwh"] is None


# --- The directory ----------------------------------------------------------------------------


def test_every_state_and_dc_has_one_commission_with_a_recorded_source(site):
    entries = commission_directory.ENTRIES
    assert len(entries) == 51
    assert {entry["jurisdiction_code"] for entry in entries} == set(commission_review.STATES)
    assert len({entry["key"] for entry in entries}) == 51 and len({entry["name"] for entry in entries}) == 51
    shared = {"ky.gov", "nd.gov", "wyo.gov", "delaware.gov", "wisconsin.gov", "nc.gov", "virginia.gov", "ok.gov", "dc.gov", "gmail.com"}
    for entry in entries:
        assert entry["website"].startswith("http") and entry["source_url"].startswith("https://"), entry["key"]
        assert entry["verified_on"] == commission_directory.VERIFIED_ON and entry["coverage_note"]
        assert not shared & set(entry["domains"]), entry["key"]
        if entry["domains"]:
            assert entry["domain_source"], entry["key"]              # A sign-in domain always says where it was seen.
        if entry["contact"]:
            assert "@" in entry["contact"]

    with app.get_db_connection() as conn:
        rows = conn.execute("SELECT registry_key, website, source_url, verified_on FROM commission_organizations").fetchall()
        domains = {row["domain"] for row in conn.execute("SELECT domain FROM commission_domains").fetchall()}
    assert len(rows) == 51 and all(row["website"] and row["source_url"] and row["verified_on"] for row in rows)
    assert domains == {"ncuc.gov", "psncuc.gov", "psc.dc.gov", "occ.ok.gov", "scc.virginia.gov"}
    # Listing the commissions makes nobody a reviewer.
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM staff_commission_access").fetchone()["n"] == 0


@pytest.mark.parametrize("address, state", [
    ("1 E Edenton St, Raleigh, NC", "NC"),
    ("1 E Edenton St, Raleigh, NC 27601", "NC"),
    ("1 E Edenton St, Raleigh NC 27601-1234", "NC"),
    ("12 Oak Ln, Portland, OR 97201", "OR"),
    ("5 Main St, Charleston, West Virginia", "WV"),
    ("5 Main St, Richmond, Virginia 23219", "VA"),
    ("1600 Pennsylvania Ave NW, Washington, DC 20500", "DC"),
    ("22 Elm St, Olympia, Washington", "WA"),
    ("10 Indiana Ave, Lubbock, TX 79415", "TX"),
    ("10 Indiana Ave, Lubbock", None),
    ("100 Washington St", None),
    ("4 Me And In Or Court", None),
    ("9 Pine Rd", None),
    ("", None),
    (None, None),
])
def test_the_state_is_read_from_how_the_address_ends(address, state):
    assert commission_review.state_from_address(address) == state


def test_homes_saved_before_every_state_was_known_get_their_state_filled_in(site):
    authorize_account("acct-older", email="owner@example.com")
    app.save_household_profile("acct-older", {"address": "12 Oak Ln, Portland, OR 97201", "zip_code": "97201"})
    with app.get_db_connection() as conn:
        conn.execute("UPDATE household_profiles SET jurisdiction_code = NULL")
        conn.commit()
        commission_review.ensure_tables(app, conn)
        conn.commit()
    sharing = commission_review.for_account(app, "acct-older")
    assert sharing["state"] == "OR" and sharing["commissions"][0]["name"] == "Oregon Public Utility Commission"
