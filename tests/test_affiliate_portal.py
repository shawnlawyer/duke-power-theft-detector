"""Affiliate portal: its own sign-ins and sessions, approval, and each affiliate sees only their own data."""
import re

import pytest

import app
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in

APP = "http://localhost"


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    yield tmp_path
    app.EMAIL_OUTBOX.clear()


def last_link(kind):
    body = app.EMAIL_OUTBOX[-1]["text_body"]
    return re.search(rf"(/affiliates/{kind}/[A-Za-z0-9_-]+)", body).group(1)


def approved_affiliate(name, email, slug, admin_client):
    app.create_affiliate_account(name, email, slug, "10", status="pending")
    affiliate = next(a for a in app.list_affiliate_accounts() if a["slug"] == slug)
    response = admin_client.post(f"/admin/affiliates/{affiliate['id']}/approve", base_url=APP)
    assert response.status_code == 302
    return affiliate


def set_up_portal(client, username, password="affiliate-pass-123"):
    link = last_link("setup")
    page = client.get(link, base_url=APP)
    assert page.status_code == 200
    response = client.post(link, base_url=APP, data={"username": username, "password": password, "confirm_password": password, "agree_terms": "yes"})
    assert response.status_code == 302 and response.headers["Location"].endswith("/affiliates")
    return response


def admin_client():
    client = app.web_app.test_client()
    sign_in(client)
    return client


def test_application_needs_approval_then_invite_creates_a_separate_sign_in(env):
    admin = admin_client()
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    assert app.get_affiliate(affiliate["id"])["status"] == "active"
    assert app.EMAIL_OUTBOX[-1]["recipient"] == "pat@example.com"

    pat = app.web_app.test_client()
    set_up_portal(pat, "pat.partner")
    dashboard = pat.get("/affiliates", base_url=APP)
    assert dashboard.status_code == 200
    assert b"Welcome, Pat Partner" in dashboard.data and b"/r/pat-1" in dashboard.data
    assert dashboard.headers["Cache-Control"] == "no-store"

    # The invite works once.
    used = pat.get(last_link("setup"), base_url=APP)
    assert used.status_code == 410
    # The session cookie is scoped to the portal and never shared with customer/staff sessions.
    cookie = pat.get_cookie(app.AFFILIATE_SESSION_COOKIE, domain="localhost", path="/affiliates")
    assert cookie is not None and cookie.http_only
    with pat.session_transaction(base_url=APP) as flask_session:
        assert not any(key in flask_session for key in ("customer_user_id", "staff_user_id", "customer_email"))


def test_affiliate_session_grants_nothing_outside_the_portal_and_the_reverse(env):
    admin = admin_client()
    approved_affiliate("Pat Partner", "owner@example.com", "pat-1", admin)  # same email as a customer
    pat = app.web_app.test_client()
    set_up_portal(pat, "pat")
    for path in ("/customer", "/customer/account", "/admin/team", "/admin/partners", "/", "/api/files", "/audit"):
        response = pat.get(path, base_url=APP)
        assert response.status_code in (302, 401, 403), path
        assert b"Invite staff member" not in response.data
    # A customer with the same email is not signed in to the portal.
    authorize_account("acct-1", email="owner@example.com")
    customer = app.web_app.test_client()
    customer_sign_in(customer)
    assert customer.get("/affiliates", base_url=APP).headers["Location"].endswith("/affiliates/sign-in")
    # Nor is staff.
    assert admin.get("/affiliates", base_url=APP).headers["Location"].endswith("/affiliates/sign-in")
    # A forged or tampered cookie is ignored.
    forged = app.web_app.test_client()
    forged.set_cookie(app.AFFILIATE_SESSION_COOKIE, "eyJ1aWQiOjF9.bad.sig", domain="localhost", path="/affiliates")
    assert forged.get("/affiliates", base_url=APP).status_code == 302


def test_each_affiliate_sees_only_their_own_commissions(env):
    admin = admin_client()
    pat = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    pat_client = app.web_app.test_client()
    set_up_portal(pat_client, "pat")
    lee = approved_affiliate("Lee Linker", "lee@example.com", "lee-1", admin)
    lee_client = app.web_app.test_client()
    set_up_portal(lee_client, "lee")

    app.record_affiliate_commission(app.get_affiliate(pat["id"]), "evt_pat_1", None, 999, "usd", "pi_pat")
    app.record_affiliate_commission(app.get_affiliate(lee["id"]), "evt_lee_1", None, 9999, "usd", "pi_lee")

    pat_page = pat_client.get("/affiliates", base_url=APP).get_data(as_text=True)
    assert "$1.00" in pat_page and "$10.00" not in pat_page and "pi_lee" not in pat_page
    lee_page = lee_client.get("/affiliates", base_url=APP).get_data(as_text=True)
    assert "$10.00" in lee_page and "pi_pat" not in lee_page
    # No affiliate page takes an affiliate id from the request.
    for path in ("/affiliates", "/affiliates/payouts", "/affiliates/share", "/affiliates/account"):
        page = pat_client.get(path, base_url=APP, query_string={"affiliate_id": lee["id"], "slug": "lee-1"}).get_data(as_text=True)
        assert "Lee" not in page and "lee-1" not in page, path


def test_sign_in_lockout_and_password_reset(env):
    admin = admin_client()
    approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    pat = app.web_app.test_client()
    set_up_portal(pat, "pat", "first-password-123")
    pat.post("/affiliates/sign-out", base_url=APP)
    assert pat.get("/affiliates", base_url=APP).status_code == 302

    for _ in range(app.AFFILIATE_LOCK_AFTER_FAILURES):
        assert app.authenticate_affiliate("pat", "wrong-password!!") is None
    assert app.authenticate_affiliate("pat", "first-password-123") is None  # locked for now
    assert app.authenticate_affiliate("nobody", "first-password-123") is None

    # Recovery never says whether the username exists, and emails only a real match.
    before = len(app.EMAIL_OUTBOX)
    unknown = pat.post("/affiliates/forgot", base_url=APP, data={"identifier": "nobody@example.com"}, follow_redirects=True)
    assert len(app.EMAIL_OUTBOX) == before
    known = pat.post("/affiliates/forgot", base_url=APP, data={"identifier": "PAT"}, follow_redirects=True)
    assert len(app.EMAIL_OUTBOX) == before + 1 and unknown.data.count(b"If that matches") == known.data.count(b"If that matches")
    reset = last_link("reset")
    pat.post(reset, base_url=APP, data={"password": "second-password-123", "confirm_password": "second-password-123"})
    assert app.authenticate_affiliate("pat", "second-password-123") is not None
    assert pat.get(reset, base_url=APP).status_code == 410


def test_old_sessions_end_when_the_password_changes(env):
    admin = admin_client()
    approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    laptop = app.web_app.test_client()
    set_up_portal(laptop, "pat", "first-password-123")
    phone = app.web_app.test_client()
    phone.post("/affiliates/sign-in", base_url=APP, data={"username": "pat", "password": "first-password-123"})
    assert phone.get("/affiliates", base_url=APP).status_code == 200
    laptop.post("/affiliates/account", base_url=APP, data={
        "current_password": "first-password-123", "new_password": "second-password-123", "confirm_password": "second-password-123"})
    assert laptop.get("/affiliates", base_url=APP).status_code == 200
    assert phone.get("/affiliates", base_url=APP).status_code == 302


def test_commission_rules_skip_self_referrals_and_zero_payments(env):
    authorize_account("acct-1", email="owner@example.com")
    customer = app.get_customer_user_by_email("owner@example.com")
    affiliate = app.create_affiliate_account("Self", "owner@example.com", "self-1", "10")
    app.record_affiliate_commission(affiliate, "evt_self", int(customer["id"]), 999, "usd")
    other = app.create_affiliate_account("Other", "other@example.com", "other-1", "10")
    app.record_affiliate_commission(other, "evt_zero", int(customer["id"]), 0, "usd")
    app.record_affiliate_commission(other, "evt_paid", int(customer["id"]), 9999, "usd")
    app.record_affiliate_commission(other, "evt_paid", int(customer["id"]), 9999, "usd")  # duplicate event
    assert app.affiliate_dashboard(affiliate["id"])["commissions"] == []
    rows = app.affiliate_dashboard(other["id"])["commissions"]
    assert [(r["gross_amount"], r["commission_amount"]) for r in rows] == [(9999, 1000)]


def test_only_owner_and_admins_can_approve(env):
    app.create_affiliate_account("Pat Partner", "pat@example.com", "pat-1", "10", status="pending")
    affiliate = app.list_affiliate_accounts()[0]
    outsider = app.web_app.test_client()
    assert outsider.post(f"/admin/affiliates/{affiliate['id']}/approve", base_url=APP).status_code == 302
    assert app.get_affiliate(affiliate["id"])["status"] == "pending"


def test_reset_token_cannot_be_claimed_twice_after_a_stale_read(env, monkeypatch):
    admin = admin_client()
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-race", admin)
    pat = app.web_app.test_client()
    set_up_portal(pat, "pat.race", "first-password-123")
    token = app.issue_affiliate_token(affiliate["id"], "reset", app.timedelta(minutes=60))
    stale = app.peek_affiliate_token(token, "reset")
    app.reset_affiliate_password(token, "second-password-123")
    monkeypatch.setattr(app, "peek_affiliate_token", lambda *_: stale)
    with pytest.raises(ValueError, match="expired or was already used"):
        app.reset_affiliate_password(token, "third-password-123")
    assert app.authenticate_affiliate("pat.race", "second-password-123") is not None
