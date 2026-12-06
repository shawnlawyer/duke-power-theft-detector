"""Admin tools for partners: pause/resume/end, rate, search, detail page, cleanup, export, self-referrals."""
import csv
import io
from datetime import datetime, timedelta

import pytest

import app
from test_affiliate_portal import admin_client, approved_affiliate, set_up_portal
from test_app import configure_tmp_paths

APP = "http://localhost"
BROWSER = {"User-Agent": "Mozilla/5.0 Safari/605"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    yield tmp_path
    app.EMAIL_OUTBOX.clear()


def test_pause_resume_and_end_a_partner(env):
    admin = admin_client()
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    pat = app.web_app.test_client()
    set_up_portal(pat, "pat.partner")
    visitor = app.web_app.test_client()
    status = lambda move: admin.post(f"/admin/affiliates/{affiliate['id']}/status", base_url=APP, data={"move": move}, follow_redirects=True)

    paused = status("pause")
    assert b"Pat Partner is paused." in paused.data
    assert app.get_affiliate_by_slug("pat-1") is None  # The link earns nothing while paused.
    assert not any(v.startswith(app.REFERRAL_COOKIE) for v in visitor.get("/r/pat-1", base_url=APP, headers=BROWSER).headers.getlist("Set-Cookie"))
    dashboard = pat.get("/affiliates", base_url=APP)
    assert dashboard.status_code == 200 and b"Your partnership is paused" in dashboard.data

    assert b"is active again" in status("resume").data
    assert app.get_affiliate_by_slug("pat-1")["id"] == affiliate["id"]

    ended = status("end")
    assert b"ended and signed out" in ended.data
    assert pat.get("/affiliates", base_url=APP).status_code == 302  # Signed out.
    assert app.authenticate_affiliate("pat.partner", "affiliate-pass-123") is None
    status("pause")
    assert app.get_affiliate(affiliate["id"])["status"] == "ended"  # Ended can only be made active again.
    assert b"is active again" in status("resume").data


def test_rate_change_applies_to_future_commissions_only(env):
    admin = admin_client()
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    buyer = app.create_customer_user("buyer@example.com", "Buyer")
    app.record_affiliate_commission(app.get_affiliate(affiliate["id"]), "evt_old", buyer["id"], 1000, "usd")

    changed = admin.post(f"/admin/affiliates/{affiliate['id']}/rate", base_url=APP, data={"commission_percent": "15"}, follow_redirects=True)
    assert b"Rate is now 15% for future payments." in changed.data
    admin.post(f"/admin/affiliates/{affiliate['id']}/rate", base_url=APP, data={"commission_percent": "250"})
    assert float(app.get_affiliate(affiliate["id"])["commission_percent"]) == 15  # An impossible rate is refused.

    app.record_affiliate_commission(app.get_affiliate(affiliate["id"]), "evt_new", buyer["id"], 1000, "usd")
    amounts = {item["commission_amount"] for item in app.affiliate_dashboard(affiliate["id"])["commissions"]}
    assert amounts == {100, 150}


def test_partner_page_shows_clicks_commissions_and_history(env):
    admin = admin_client()
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    app.record_affiliate_click(affiliate["id"], "flyer")
    admin.post(f"/admin/affiliates/{affiliate['id']}/status", base_url=APP, data={"move": "pause"})

    page = admin.get(f"/admin/affiliates/{affiliate['id']}", base_url=APP).get_data(as_text=True)

    assert "Pat Partner" in page and "Paused" in page
    assert "<td>flyer</td><td>1</td><td>1</td><td>0</td>" in page
    assert "<td>Admin</td><td>Paused</td>" in page and "<td>Admin</td><td>Approved</td>" in page
    assert admin.get("/admin/affiliates/99999", base_url=APP).status_code == 404
    assert app.web_app.test_client().get(f"/admin/affiliates/{affiliate['id']}", base_url=APP).status_code == 302


def test_search_filters_every_list_and_hides_the_all_buttons(env):
    for n in range(3):
        app.create_affiliate_account(f"Bot {n}", f"bot{n}@spam.example", f"bot-{n}", "10", status="pending")
    app.create_affiliate_account("Maria Lopez", "maria@example.com", "maria-1", "10", status="pending")
    app.create_affiliate_account("Marianne Active", "marianne@example.com", "marianne", "10")
    admin = admin_client()

    everything = admin.get("/admin/partners", base_url=APP).get_data(as_text=True)
    assert "Reject all 4 waiting" in everything

    found = admin.get("/admin/partners?q=MARIA", base_url=APP).get_data(as_text=True)
    assert "Waiting for approval (1)" in found and "Affiliates (1)" in found
    assert "maria@example.com" in found and "bot0@spam.example" not in found
    assert "Reject all" not in found and "Delete all" not in found  # "All" would act on rows the search is hiding.
    assert "No affiliates match that search." in admin.get("/admin/partners?q=zzzz", base_url=APP).get_data(as_text=True)


def test_old_rejected_applications_delete_themselves(env, monkeypatch):
    old = app.create_affiliate_account("Old Spam", "old@example.com", "old-spam", "10", status="pending")
    recent = app.create_affiliate_account("New Spam", "new@example.com", "new-spam", "10", status="pending")
    waiting = app.create_affiliate_account("Still Waiting", "wait@example.com", "waiting", "10", status="pending")
    app.reject_affiliate_applications([old["id"], recent["id"]], 1)
    long_ago = (datetime.now() - timedelta(days=200)).isoformat(timespec="seconds")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_accounts SET updated_at = ? WHERE id IN (?, ?)", (long_ago, old["id"], waiting["id"]))
        conn.commit()
    admin = admin_client()

    page = admin.get("/admin/partners", base_url=APP).get_data(as_text=True)

    emails = {item["email"] for item in app.list_affiliate_accounts()}
    assert emails == {"new@example.com", "wait@example.com"}  # Only old *rejected* ones go.
    assert "deleted automatically after 90 days" in page

    monkeypatch.setenv("POWER_AFFILIATE_REJECTED_RETENTION_DAYS", "0")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_accounts SET updated_at = ? WHERE id = ?", (long_ago, recent["id"]))
        conn.commit()
    admin.get("/admin/partners", base_url=APP)
    assert "new@example.com" in {item["email"] for item in app.list_affiliate_accounts()}  # 0 turns cleanup off.


def test_commission_export_is_admin_only_and_safe_for_spreadsheets(env):
    affiliate = app.create_affiliate_account("=HYPERLINK(evil)", "pat@example.com", "pat-1", "10")
    buyer = app.create_customer_user("buyer@example.com", "Buyer")
    app.record_affiliate_commission(affiliate, "evt_1", buyer["id"], 9999, "usd", "pi_123", source_tag="flyer")
    admin = admin_client()

    response = admin.get("/admin/affiliates/commissions.csv", base_url=APP)

    assert response.status_code == 200 and response.mimetype == "text/csv"
    assert "attachment" in response.headers["Content-Disposition"]
    rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))
    assert len(rows) == 1
    assert rows[0]["Partner"] == "'=HYPERLINK(evil)"
    assert rows[0]["Payment"] == "99.99" and rows[0]["Commission"] == "10.00" and rows[0]["Link label"] == "flyer"
    assert "buyer@example.com" not in response.get_data(as_text=True)

    none = admin.get("/admin/affiliates/commissions.csv?from=2000-01-01&to=2000-12-31", base_url=APP)
    assert len(list(csv.DictReader(io.StringIO(none.get_data(as_text=True))))) == 0
    assert app.web_app.test_client().get("/admin/affiliates/commissions.csv", base_url=APP).status_code == 302


@pytest.mark.parametrize("customer_email, earns", [
    ("pat.partner@gmail.com", False),
    ("patpartner+home@gmail.com", False),
    ("PatPartner@googlemail.com", False),
    ("someone.else@gmail.com", True),
])
def test_self_referral_check_sees_through_email_variations(env, customer_email, earns):
    affiliate = app.create_affiliate_account("Pat Partner", "patpartner@gmail.com", "pat-1", "10")
    customer = app.create_customer_user(customer_email, "Buyer")

    app.record_affiliate_commission(affiliate, "evt_1", customer["id"], 1000, "usd")

    assert bool(app.affiliate_dashboard(affiliate["id"])["commissions"]) is earns
