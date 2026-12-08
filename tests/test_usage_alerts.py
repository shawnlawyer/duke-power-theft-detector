"""Email alerts customers opt into: unusual overnight use, and data that stopped arriving."""
import re
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import app
import usage_alerts
from test_app import authorize_account, configure_tmp_paths, customer_sign_in

TZ = ZoneInfo("America/New_York")
BASE = "https://app.homeenergywatch.com"
NOW = datetime(2026, 12, 6, 9, 0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("POWER_USAGE_ALERT_EMAILS_ENABLED", "1")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", BASE)
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    account = authorize_account("acct-1", email="owner@example.com")
    verify("owner@example.com")
    owner = app.get_customer_user_by_email("owner@example.com")
    yield {"account": account, "owner": owner}
    app.EMAIL_OUTBOX.clear()


def verify(email):
    with app.get_db_connection() as conn:
        conn.execute("UPDATE customer_users SET email_verified_at = '2026-01-01T00:00:00' WHERE email = ?", (email,))
        conn.commit()


def readings(account, days_back_from, days_back_to, spike_nights=()):
    """Hourly readings: 0.4 kW normally, 3 kW from 1am to 3am on the given nights (days before NOW)."""
    rows = []
    for back in range(days_back_from, days_back_to - 1, -1):
        day = (NOW - timedelta(days=back)).date()
        for hour in range(24):
            start = datetime(day.year, day.month, day.day, hour, tzinfo=TZ)
            kw = 3.0 if back in spike_nights and hour in (1, 2, 3) else 0.4
            rows.append((account["id"], int(start.timestamp()), 3600, kw * 1000.0, "test", "2026-01-01T00:00:00"))
    with app.get_db_connection() as conn:
        for row in rows:
            conn.execute(
                "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", row,
            )
        conn.commit()


def opt_in(env, since="2026-11-01T00:00:00", **kinds):
    usage_alerts.save_preferences(app, env["owner"]["id"], env["account"]["id"], kinds)
    with app.get_db_connection() as conn:
        conn.execute("UPDATE usage_alert_preferences SET unusual_usage_since = ?, stale_data_since = ?", (since, since))
        conn.commit()


def run(now=NOW):
    return usage_alerts.run(app, BASE, now=now)


def age_deliveries(hours=30):
    with app.get_db_connection() as conn:
        conn.execute("UPDATE usage_alert_deliveries SET sent_at = ?", ((datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds"),))
        conn.commit()


def test_nothing_is_offered_or_sent_until_it_is_switched_on_and_chosen(env, monkeypatch):
    readings(env["account"], 20, 1, spike_nights=(2,))
    client = app.web_app.test_client()
    customer_sign_in(client, "owner@example.com")

    assert run()["checked"] == 0 and app.EMAIL_OUTBOX == []           # Nobody has opted in.
    assert "Tell me when something needs a look" in client.get("/customer/account?account_number=acct-1").get_data(as_text=True)

    monkeypatch.setenv("POWER_USAGE_ALERT_EMAILS_ENABLED", "")
    assert "Tell me when something needs a look" not in client.get("/customer/account?account_number=acct-1").get_data(as_text=True)
    refused = client.post("/customer/alerts", data={"account_number": "acct-1", "unusual_usage": "yes"}, follow_redirects=True)
    assert b"not available yet" in refused.data
    opt_in(env, unusual_usage=True)
    assert run() == {"enabled": False, "checked": 0, "unusual_usage": 0, "stale_data": 0, "failed": 0, "skipped_no_permission": 0}
    assert app.EMAIL_OUTBOX == []


def test_each_login_chooses_for_itself_per_account(env):
    authorize_account("cabin-2", email="owner@example.com")
    app.create_customer_user("partner@example.com", "Partner Person", "customer-password-456")
    app.add_account_access_email("acct-1", "partner@example.com", full_name="Partner Person", access_level="Viewer")
    client = app.web_app.test_client()
    customer_sign_in(client, "owner@example.com")

    saved = client.post("/customer/alerts", data={"account_number": "acct-1", "unusual_usage": "yes"}, follow_redirects=True)

    assert b"Email alerts saved." in saved.data
    page = client.get("/customer/account?account_number=acct-1").get_data(as_text=True)
    assert re.search(r'name="unusual_usage" value="yes" checked', page) and not re.search(r'name="stale_data" value="yes" checked', page)
    assert usage_alerts.preferences(app, env["owner"]["id"], app.find_account("cabin-2")["id"]) == {"unusual_usage": False, "stale_data": False}
    partner = app.get_customer_user_by_email("partner@example.com")
    assert usage_alerts.preferences(app, partner["id"], env["account"]["id"]) == {"unusual_usage": False, "stale_data": False}
    # An account this login cannot see cannot be subscribed to.
    authorize_account("stranger-9", email="someone@example.com")
    assert client.post("/customer/alerts", data={"account_number": "stranger-9", "unusual_usage": "yes"}).status_code == 404
    off = client.post("/customer/alerts", data={"account_number": "acct-1"}, follow_redirects=True)
    assert b"Email alerts are off for this account." in off.data


def test_unusual_nights_are_grouped_into_one_modest_email_and_sent_once(env):
    readings(env["account"], 20, 1, spike_nights=(2, 3))
    opt_in(env, unusual_usage=True)

    assert run()["unusual_usage"] == 1
    assert run()["unusual_usage"] == 0 and len(app.EMAIL_OUTBOX) == 1  # A second run sends nothing.

    mail = app.EMAIL_OUTBOX[0]
    assert mail["recipient"] == "owner@example.com" and mail["subject"] == "Unusual overnight electricity use at your home"
    body = mail["text_body"]
    assert "Night of December 3: 3 readings" in body and "Night of December 4: 3 readings" in body
    assert "not proof of theft, a meter fault or a billing error" in body
    assert "acct-1" not in body and "kW" not in body and "3.0" not in body      # No account number, no readings.
    assert f"{BASE}/customer\n" in body and f"{BASE}/alerts/unsubscribe?token=" in body
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM audit_events WHERE action = 'customer.usage_alert_emailed'").fetchone()["n"] == 1


def test_nights_before_opting_in_and_old_nights_are_not_emailed(env):
    readings(env["account"], 30, 1, spike_nights=(2, 12))
    opt_in(env, since="2026-12-05T08:00:00", unusual_usage=True)     # Turned on after the night of the 4th.
    assert run()["unusual_usage"] == 0

    opt_in(env, since="2026-11-01T00:00:00", unusual_usage=True)
    run()
    assert "December 4" in app.EMAIL_OUTBOX[0]["text_body"] and "November 24" not in app.EMAIL_OUTBOX[0]["text_body"]   # Twelve days ago is too old.


def test_at_most_one_email_a_day_and_a_later_night_gets_its_own(env):
    readings(env["account"], 20, 2, spike_nights=(3,))
    opt_in(env, unusual_usage=True)
    run()
    readings(env["account"], 1, 1, spike_nights=(1,))                 # Another unusual night arrives a few hours later.

    assert run()["unusual_usage"] == 0                                # Too soon after the last email.
    age_deliveries()
    assert run()["unusual_usage"] == 1

    assert len(app.EMAIL_OUTBOX) == 2
    assert "December 5" in app.EMAIL_OUTBOX[1]["text_body"] and "December 3" not in app.EMAIL_OUTBOX[1]["text_body"]


def test_missing_data_is_a_separate_email_sent_once_per_gap(env):
    readings(env["account"], 20, 6)                                   # Last reading is from six days ago.
    opt_in(env, stale_data=True, unusual_usage=True)

    counts = run()
    assert (counts["stale_data"], counts["unusual_usage"]) == (1, 0)
    mail = app.EMAIL_OUTBOX[0]
    assert mail["subject"] == "No new electricity data for your home since November 30"
    assert "missing data, not about how much electricity you used" in mail["text_body"] and "acct-1" not in mail["text_body"]
    age_deliveries()
    assert run()["stale_data"] == 0                                   # Still the same gap: no reminder spam.

    readings(env["account"], 5, 5)                                    # A little data arrives, then it stops again.
    assert run(NOW + timedelta(days=6))["stale_data"] == 1 and len(app.EMAIL_OUTBOX) == 2


def test_fresh_data_or_no_data_at_all_is_not_missing(env):
    opt_in(env, stale_data=True)
    assert run()["stale_data"] == 0                                   # Nothing has ever been imported.
    readings(env["account"], 10, 1)
    assert run()["stale_data"] == 0 and app.EMAIL_OUTBOX == []


@pytest.mark.parametrize("change", ["access_removed", "login_off", "unconfirmed", "permission_withdrawn", "account_disabled"])
def test_people_who_may_no_longer_see_the_account_get_nothing(env, change):
    readings(env["account"], 20, 1, spike_nights=(2,))
    opt_in(env, unusual_usage=True, stale_data=True)
    with app.get_db_connection() as conn:
        if change == "access_removed":
            conn.execute("DELETE FROM account_access_emails WHERE email = 'owner@example.com'")
        elif change == "login_off":
            conn.execute("UPDATE customer_users SET is_active = 0")
        elif change == "unconfirmed":
            conn.execute("UPDATE customer_users SET email_verified_at = NULL")
        elif change == "account_disabled":
            conn.execute("UPDATE accounts SET disabled_at = '2026-12-01T00:00:00'")
        conn.commit()
    if change == "permission_withdrawn":
        app.revoke_account_data_authorization("acct-1", env["owner"]["id"])

    counts = run()

    assert app.EMAIL_OUTBOX == [] and counts["unusual_usage"] == 0
    assert counts["skipped_no_permission"] == (1 if change == "permission_withdrawn" else 0)


def test_an_email_that_fails_to_send_is_tried_again_next_time(env, monkeypatch):
    readings(env["account"], 20, 1, spike_nights=(2,))
    opt_in(env, unusual_usage=True)
    real = app.deliver_transactional_email
    monkeypatch.setattr(app, "deliver_transactional_email", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mail down")))

    assert run()["failed"] == 1 and app.EMAIL_OUTBOX == []
    monkeypatch.setattr(app, "deliver_transactional_email", real)

    assert run()["unusual_usage"] == 1 and len(app.EMAIL_OUTBOX) == 1


def test_two_runs_at_once_send_one_email(env):
    readings(env["account"], 20, 1, spike_nights=(2,))
    opt_in(env, unusual_usage=True)
    barrier = threading.Barrier(3)

    def go():
        barrier.wait()
        run()

    threads = [threading.Thread(target=go) for _ in range(3)]
    [thread.start() for thread in threads]
    [thread.join(30) for thread in threads]

    assert len(app.EMAIL_OUTBOX) == 1


def test_the_link_in_the_email_stops_that_kind_only_without_signing_in(env):
    readings(env["account"], 20, 1, spike_nights=(2,))
    opt_in(env, unusual_usage=True, stale_data=True)
    run()
    token = re.search(r"unsubscribe\?token=(\S+)", app.EMAIL_OUTBOX[0]["text_body"]).group(1)
    visitor = app.web_app.test_client()

    looked = visitor.get(f"/alerts/unsubscribe?token={token}")       # Opening the link (or a mail scanner doing so) changes nothing.
    assert b"Stop emails about unusual overnight use?" in looked.data
    assert usage_alerts.preferences(app, env["owner"]["id"], env["account"]["id"])["unusual_usage"] is True

    done = visitor.post("/alerts/unsubscribe", data={"token": token})
    assert b"Those emails are off" in done.data
    assert usage_alerts.preferences(app, env["owner"]["id"], env["account"]["id"]) == {"unusual_usage": False, "stale_data": True}
    with visitor.session_transaction() as session:
        assert "customer_user_id" not in session                      # The link does not sign anyone in.
    for bad in ("", "nonsense", token[:-4] + "abcd"):
        assert visitor.get(f"/alerts/unsubscribe?token={bad}").status_code == 400
        assert visitor.post("/alerts/unsubscribe", data={"token": bad}).status_code == 400


# --- the missing-data email explains itself the same way for every provider --------------------

import ops_queue

SITUATIONS = [
    ("no connection, files uploaded by hand", None, None, "no newer file has been uploaded"),
    ("connection needs the customer", "failed", "The utility did not return a usable connection. Connect again.", "needs to be connected again"),
    ("permission withdrawn at the utility", "authorization_revoked", "Permission withdrawn", "needs to be connected again"),
    ("utility not switched on", "failed", "Xcel automatic updates are not available yet. You can still upload your history.", "are not available yet, so new data arrives only when you upload"),
    ("utility unavailable", "failed", "National Grid is unavailable. Please try again later.", "not something you did"),
    ("utility sent unusable data", "failed", "National Grid returned paginated data. No partial history was imported.", "not something you did"),
    ("connection healthy but quiet", "success", None, "may simply be late publishing"),
]


@pytest.mark.parametrize("method", ["customer_api_key", app.DUKE_OAUTH_ACCESS_METHOD, app.national_grid.METHOD, app.xcel.METHOD, app.coned_oru.METHOD])
@pytest.mark.parametrize("situation, status, error, expected", SITUATIONS)
def test_missing_data_email_says_why_for_every_connection_type(env, method, situation, status, error, expected):
    readings(env["account"], 20, 6)
    opt_in(env, stale_data=True)
    if status is not None:
        connection = app.save_utility_connection("acct-1", {
            "provider_name": "Utility", "connection_label": "Main", "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/meter.xml", "access_secret": "customer-approved-key-1234",
        })
        with app.get_db_connection() as conn:
            conn.execute("UPDATE utility_connections SET access_method = ?, last_sync_status = ?, last_sync_error = ? WHERE id = ?", (method, status, error, connection["id"]))
            conn.commit()

    assert run()["stale_data"] == 1, situation

    body = app.EMAIL_OUTBOX[0]["text_body"]
    assert expected in body, situation
    assert sum(text in body for text in usage_alerts.STALE_REASONS.values()) == 1      # Exactly one explanation.
    assert (error or "no-error-text") not in body and "customer-approved-key" not in body  # Never the raw error or a secret.
