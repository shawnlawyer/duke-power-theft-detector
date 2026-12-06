"""Applicant emails, the affiliate agreement, throwaway-email screening and monthly statements."""
import time
from datetime import date

import pytest

import app
from test_affiliate_portal import admin_client, approved_affiliate, last_link, set_up_portal
from test_app import bootstrap_staff, configure_tmp_paths

MARKETING = "https://homeenergywatch.com"
APP = "http://localhost"


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.delenv("POWER_AFFILIATE_NOTIFY_EMAIL", raising=False)
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    yield tmp_path
    app.EMAIL_OUTBOX.clear()


def apply(client, **fields):
    stamp = app.affiliate_form_serializer().dumps({"shown": int(time.time()) - 30})
    data = {"name": "Maria Lopez", "email": "maria@example.com", "note": "Asheville homeowners group", "form_stamp": stamp, "website": "", "agree_terms": "yes"}
    data.update(fields)
    return client.post("/affiliate/apply", base_url=MARKETING, data=data)


def mail_to(recipient):
    return [mail for mail in app.EMAIL_OUTBOX if mail["recipient"] == recipient]


def test_application_emails_the_applicant_and_the_admins(env):
    bootstrap_staff()
    client = app.web_app.test_client()

    apply(client)

    receipt = mail_to("maria@example.com")
    assert len(receipt) == 1 and receipt[0]["subject"] == "We got your Home Energy Watch affiliate application"
    notice = mail_to("commission@example.gov")
    assert len(notice) == 1 and notice[0]["subject"] == "New affiliate application: Maria Lopez"
    assert "Asheville homeowners group" in notice[0]["text_body"] and "/admin/partners" in notice[0]["text_body"]


def test_notify_address_can_be_configured_and_floods_send_few_emails(env, monkeypatch):
    bootstrap_staff()
    monkeypatch.setenv("POWER_AFFILIATE_NOTIFY_EMAIL", "shawn@example.com")
    monkeypatch.setattr(app, "AFFILIATE_APPLY_LIMIT_PER_HOUR", 100)
    monkeypatch.setattr(app, "AFFILIATE_APPLY_LIMIT_PER_DAY", 100)
    client = app.web_app.test_client()

    for n in range(app.AFFILIATE_NOTIFY_LIMIT_PER_HOUR + 4):
        apply(client, email=f"person{n}@example.com")

    assert len(app.list_affiliate_accounts()) == app.AFFILIATE_NOTIFY_LIMIT_PER_HOUR + 4  # All are saved.
    assert len(mail_to("shawn@example.com")) == app.AFFILIATE_NOTIFY_LIMIT_PER_HOUR      # But the inbox isn't flooded.
    assert mail_to("commission@example.gov") == []


def test_spam_and_throwaway_emails_get_no_email_at_all(env):
    bootstrap_staff()
    client = app.web_app.test_client()

    apply(client, email="bot@mailinator.com")
    apply(client, email="bot2@sub.yopmail.com")
    apply(client, email="bot3@example.com", website="http://spam.example")

    assert app.list_affiliate_accounts() == []
    assert app.EMAIL_OUTBOX == []
    assert b"Thanks for applying." in client.get("/affiliate", base_url=MARKETING).data


def test_applying_requires_agreeing_to_the_terms_and_records_it(env):
    client = app.web_app.test_client()
    page = client.get("/affiliate", base_url=MARKETING).get_data(as_text=True)
    assert 'name="agree_terms"' in page and "/affiliate/terms" in page
    terms = client.get("/affiliate/terms", base_url=MARKETING)
    assert terms.status_code == 200 and b"most recent one is credited" in terms.data and b"60 days" in terms.data

    refused = apply(client, agree_terms="")
    assert refused.status_code == 302 and app.list_affiliate_accounts() == []
    assert b"agree to the affiliate terms" in client.get("/affiliate", base_url=MARKETING).data

    apply(client)
    saved = app.list_affiliate_accounts()[0]
    assert saved["terms_version"] == app.AFFILIATE_TERMS_VERSION and saved["terms_agreed_at"]


def test_partners_added_by_an_admin_agree_when_they_set_up_or_later(env):
    admin = admin_client()
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)  # Created directly: no agreement yet.
    link = last_link("setup")
    pat = app.web_app.test_client()
    assert b'name="agree_terms"' in pat.get(link, base_url=APP).data

    form = {"username": "pat.partner", "password": "affiliate-pass-123", "confirm_password": "affiliate-pass-123"}
    refused = pat.post(link, base_url=APP, data=form, follow_redirects=True)
    assert b"agree to the affiliate terms" in refused.data
    assert app.authenticate_affiliate("pat.partner", "affiliate-pass-123") is None

    assert pat.post(link, base_url=APP, data={**form, "agree_terms": "yes"}).status_code == 302
    assert app.get_affiliate(affiliate["id"])["terms_version"] == app.AFFILIATE_TERMS_VERSION
    assert b"Please review the affiliate terms." not in pat.get("/affiliates", base_url=APP).data

    # When the terms change, existing partners are asked again on their dashboard.
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_accounts SET terms_version = 'older' WHERE id = ?", (affiliate["id"],))
        conn.commit()
    assert b"Please review the affiliate terms." in pat.get("/affiliates", base_url=APP).data
    agreed = pat.post("/affiliates/agree", base_url=APP, data={"agree_terms": "yes"}, follow_redirects=True)
    assert b"Your agreement is recorded." in agreed.data and b"Please review the affiliate terms." not in agreed.data
    assert f"Agreed {date.today().isoformat()[:4]}" in admin.get(f"/admin/affiliates/{affiliate['id']}", base_url=APP).get_data(as_text=True)


def test_reject_emails_only_when_asked_and_only_the_selected(env):
    people = [app.create_affiliate_account(f"Person {n}", f"p{n}@example.com", f"p-{n}", "10", status="pending") for n in range(3)]
    admin = admin_client()
    app.EMAIL_OUTBOX.clear()

    quiet = admin.post("/admin/affiliates/reject", base_url=APP, data={"affiliate_id": [people[0]["id"]]}, follow_redirects=True)
    assert b"Rejected 1 application." in quiet.data and app.EMAIL_OUTBOX == []

    told = admin.post("/admin/affiliates/reject", base_url=APP, data={"affiliate_id": [people[1]["id"]], "notify": "yes"}, follow_redirects=True)
    assert b"Emailed 1." in told.data
    assert [mail["recipient"] for mail in app.EMAIL_OUTBOX] == ["p1@example.com"]
    assert "aren't able to approve" in app.EMAIL_OUTBOX[0]["text_body"]

    # "Reject all" never emails, even if the form is tampered with.
    admin.post("/admin/affiliates/reject", base_url=APP, data={"scope": "all_pending", "notify": "yes"})
    assert len(app.EMAIL_OUTBOX) == 1


def test_monthly_statement_is_sent_once_and_only_when_there_is_something_to_say(env):
    busy = app.create_affiliate_account("Busy Partner", "busy@example.com", "busy", "10")
    quiet = app.create_affiliate_account("Quiet Partner", "quiet@example.com", "quiet", "10")
    opted_out = app.create_affiliate_account("No Mail", "nomail@example.com", "nomail", "10")
    buyer = app.create_customer_user("buyer@example.com", "Buyer")
    month = app.previous_month()
    for partner in (busy, opted_out):
        app.record_affiliate_commission(partner, f"evt_{partner['id']}", buyer["id"], 9999, "usd")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_commissions SET created_at = ?", (f"{month}-15T10:00:00",))
        conn.execute("INSERT INTO affiliate_clicks (affiliate_id, source_tag, click_date, clicks) VALUES (?, '', ?, 7)", (busy["id"], f"{month}-10"))
        conn.execute("UPDATE affiliate_accounts SET statement_emails = 0 WHERE id = ?", (opted_out["id"],))
        conn.commit()

    first = app.send_affiliate_statements(portal_url="https://app.homeenergywatch.com/affiliates")
    second = app.send_affiliate_statements(portal_url="https://app.homeenergywatch.com/affiliates")

    assert first == {"sent": 1, "skipped": 2, "failed": 0}
    assert second == {"sent": 0, "skipped": 3, "failed": 0}
    assert [mail["recipient"] for mail in app.EMAIL_OUTBOX] == ["busy@example.com"]
    body = app.EMAIL_OUTBOX[0]["text_body"]
    assert "Link clicks: 7" in body and "New customers: 1" in body and "Commissions recorded: $10.00" in body
    assert "Pending (held while refunds are possible): $10.00" in body
    assert "buyer@example.com" not in body
    assert quiet["id"] and app.get_affiliate(quiet["id"])["last_statement_month"] is None
    with pytest.raises(ValueError, match="month that has ended"):
        app.send_affiliate_statements(date.today().strftime("%Y-%m"))


def test_admin_can_send_statements_and_partner_can_turn_them_off(env):
    admin = admin_client()
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    pat = app.web_app.test_client()
    set_up_portal(pat, "pat.partner")

    sent = admin.post("/admin/affiliates/statements", base_url=APP, follow_redirects=True)
    assert b"Statements for last month: 0 sent, 1 not needed." in sent.data
    assert app.web_app.test_client().post("/admin/affiliates/statements", base_url=APP).status_code == 302

    off = pat.post("/affiliates/statement-emails", base_url=APP, data={}, follow_redirects=True)
    assert b"Monthly statement emails are off." in off.data
    assert app.get_affiliate(affiliate["id"])["statement_emails"] == 0
    on = pat.post("/affiliates/statement-emails", base_url=APP, data={"statement_emails": "yes"}, follow_redirects=True)
    assert b"Monthly statement emails are on." in on.data
