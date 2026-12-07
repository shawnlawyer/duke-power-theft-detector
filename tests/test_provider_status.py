"""Every electric company a customer can choose gets a truthful answer about how its data arrives."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import app
import provider_status
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in
from utility_guides import UTILITY_DOWNLOAD_GUIDES, get_utility_download_guide

TZ = ZoneInfo("America/New_York")


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    for name in ("POWER_XCEL_ENABLED", "POWER_NATIONAL_GRID_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def account_for(company, number="acct-1"):
    account = authorize_account(number, email="owner@example.com")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE accounts SET energy_company = ? WHERE id = ?", (company, account["id"]))
        conn.commit()
    return {**account, "energy_company": company}


def add_readings(account, last_days_ago):
    start = datetime.now(TZ).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=last_days_ago)
    with app.get_db_connection() as conn:
        for back in range(3):
            conn.execute(
                "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, 3600, 400, 'test', '2026-01-01T00:00:00')",
                (account["id"], int((start - timedelta(days=back)).timestamp())),
            )
        conn.commit()


def test_every_company_customers_can_choose_gets_a_clear_and_truthful_answer(env):
    companies = app.list_energy_companies()
    assert len(companies) > 100
    account = account_for("placeholder")
    seen = set()
    for company in companies:
        status = provider_status.for_account(app, {**account, "energy_company": company})
        seen.add(status["state"])
        assert status["state"] in ("available", "optional", "not_switched_on", "file", "unknown"), company
        assert status["headline"] and status["detail"] and "{" not in status["headline"] + status["detail"], company
        # Nothing claims automatic updates unless a connector is switched on right now.
        connector = provider_status.connector(app, company)
        assert ("Automatic updates are available" in status["headline"]) == bool(connector and connector["available"] and not connector.get("optional")), company
        # A company with a download guide always links to it.
        assert bool(status["guide_slug"]) == (get_utility_download_guide(company) is not None), company
    assert seen >= {"file", "unknown", "not_switched_on"}
    # Every download guide's own company name resolves to that guide and to a known state.
    for guide in UTILITY_DOWNLOAD_GUIDES:
        status = provider_status.for_account(app, {**account, "energy_company": guide.provider})
        assert status["guide_slug"] == guide.slug and status["state"] != "unknown"


def test_what_customers_are_told_follows_the_switch_not_the_staff_list(env, monkeypatch):
    account = account_for("Xcel Energy")
    assert provider_status.for_account(app, account)["state"] == "not_switched_on"
    with app.get_db_connection() as conn:                             # Staff record it as verified, but nothing is switched on.
        conn.execute("UPDATE utility_onboarding SET connection = 'verified' WHERE id = 'xcel'")
        conn.commit()
    status = provider_status.for_account(app, account)
    assert status["state"] == "not_switched_on" and "not switched on yet" in status["headline"]

    monkeypatch.setattr(app.xcel, "available", lambda: True)          # Now it really is switched on.
    with app.get_db_connection() as conn:
        conn.execute("UPDATE utility_onboarding SET connection = 'not_started' WHERE id = 'xcel'")
        conn.commit()
    assert provider_status.for_account(app, account)["state"] == "available"
    check = provider_status.mismatches(app)                            # And staff are told the list is behind.
    assert [row["utility_id"] for row in check["rows"]] == ["xcel"] and "does not record it as tested or working" in check["rows"][0]["problem"]


def test_staff_see_where_the_list_claims_more_than_the_product_does(env):
    with app.get_db_connection() as conn:
        conn.execute("UPDATE utility_onboarding SET connection = 'verified' WHERE id = 'national_grid'")
        conn.commit()

    check = provider_status.mismatches(app)

    assert [(row["utility_id"], row["connection"]) for row in check["rows"]] == [("national_grid", "verified")]
    assert "customers are not offered one" in check["rows"][0]["problem"]
    assert check["offered"] == len(app.list_energy_companies()) and len(check["offered_not_listed"]) > 50
    assert "Hydro One" in check["listed_not_offered"]
    admin = app.web_app.test_client()
    sign_in(admin)
    report = admin.get("/staff/utilities/requirements/report").get_data(as_text=True)
    assert "Where the product and this list disagree" in report and "customers are not offered one" in report


@pytest.mark.parametrize("company, state, expected", [
    ("PECO", "file", "PECO data comes in by file for now."),
    ("Xcel Energy", "not_switched_on", "Automatic updates for Xcel Energy are not switched on yet."),
    ("Duke Energy Carolinas, LLC", "optional", "Uploading a file works for Duke Energy. Automatic updates are optional."),
    ("Haywood EMC", "unknown", "We do not have step-by-step instructions for Haywood EMC yet."),
    ("", "unset", "Choose your electric company to see how to bring in its data."),
])
def test_the_utility_page_says_it_for_each_kind_of_company(env, company, state, expected):
    account_for(company)
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123") if app.get_customer_user_by_email("owner@example.com") is None else None
    client = app.web_app.test_client()
    customer_sign_in(client, "owner@example.com")

    page = client.get("/customer/utility?account_number=acct-1").get_data(as_text=True)

    assert f'data-provider-state="{state}"' in page and expected in page
    assert "No readings yet." in page and "Upload a file" in page
    assert ("How to download from" in page) == (state in ("file", "not_switched_on", "available", "optional"))
    for internal in ("Prior registration unverified", "Not built", "Collection disabled", "approvals/status.json"):
        assert internal not in page                                   # Staff notes never reach the customer.


def test_freshness_is_shown_and_missing_data_is_explained(env):
    account = account_for("PECO")
    add_readings(account, last_days_ago=1)
    fresh = provider_status.for_account(app, account)
    assert (fresh["days_since"], fresh["stale"], fresh["stale_reason"]) == (1, False, "")

    with app.get_db_connection() as conn:
        conn.execute("DELETE FROM interval_readings")
        conn.commit()
    add_readings(account, last_days_ago=9)
    stale = provider_status.for_account(app, account)
    assert stale["days_since"] == 9 and stale["stale"] and "no newer file has been uploaded" in stale["stale_reason"]

    connection = app.save_utility_connection("acct-1", {
        "provider_name": "PECO", "connection_label": "Main", "access_method": "customer_api_key",
        "access_identifier": "https://utility.example.test/meter.xml", "access_secret": "customer-approved-key-1234",
    })
    with app.get_db_connection() as conn:
        conn.execute("UPDATE utility_connections SET last_sync_status = 'failed', last_sync_error = 'The utility did not return a usable connection. Connect again.', last_sync_at = '2026-11-20T02:15:00' WHERE id = ?", (connection["id"],))
        conn.commit()
    broken = provider_status.for_account(app, account)
    assert "needs to be connected again" in broken["stale_reason"] and broken["last_success"] == "2026-11-20"
    client = app.web_app.test_client()
    customer_sign_in(client, "owner@example.com")
    page = client.get("/customer/utility?account_number=acct-1").get_data(as_text=True)
    assert "No new data has arrived for 9 days." in page and "needs to be connected again" in page and "Last automatic update: 2026-11-20" in page
