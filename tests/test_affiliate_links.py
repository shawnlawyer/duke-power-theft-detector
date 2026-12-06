"""Referral links: 60-day credit, click counts, tracked links, link names and QR codes."""
import pytest

import app
from test_affiliate_portal import admin_client, approved_affiliate, set_up_portal
from test_app import configure_tmp_paths

APP = "https://app.homeenergywatch.com"
SITE = "https://homeenergywatch.com"
LOCAL = "http://localhost"
BROWSER = {"User-Agent": "Mozilla/5.0 (Macintosh) AppleWebKit/605 Safari/605"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    yield tmp_path
    app.EMAIL_OUTBOX.clear()


def partner(slug="pat-1", email="pat@example.com", name="Pat Partner"):
    return app.create_affiliate_account(name, email, slug, "10")


def portal_client(slug="pat-1", email="pat@example.com", name="Pat Partner", username="pat.partner"):
    affiliate = approved_affiliate(name, email, slug, admin_client())
    client = app.web_app.test_client()
    set_up_portal(client, username)
    return client, affiliate


def referral_seen_by(client, base_url):
    with app.web_app.test_request_context("/", base_url=base_url, headers={"Cookie": cookie_header(client)}):
        return app.current_referral()


def cookie_header(client):
    cookie = client.get_cookie(app.REFERRAL_COOKIE, domain="homeenergywatch.com")
    return f"{app.REFERRAL_COOKIE}={cookie.value}" if cookie else ""


def test_click_is_remembered_for_60_days_across_the_site_and_the_app(env):
    partner()
    visitor = app.web_app.test_client()

    response = visitor.get("/r/pat-1?src=Facebook Group", base_url=APP, headers=BROWSER)

    assert response.headers["Location"] == SITE + "/"
    set_cookie = next(value for value in response.headers.getlist("Set-Cookie") if value.startswith(app.REFERRAL_COOKIE))
    assert "Domain=homeenergywatch.com" in set_cookie.replace("Domain=.", "Domain=")
    assert f"Max-Age={60 * 24 * 60 * 60}" in set_cookie
    assert "HttpOnly" in set_cookie and "Secure" in set_cookie
    # The visitor comes back later on either host, with no session left: credit still stands.
    assert referral_seen_by(visitor, SITE) == ("pat-1", "facebook-group")
    assert referral_seen_by(visitor, APP) == ("pat-1", "facebook-group")


def test_most_recent_partner_link_wins(env):
    partner()
    partner("sam-2", "sam@example.com", "Sam Sharer")
    visitor = app.web_app.test_client()

    visitor.get("/r/pat-1", base_url=APP, headers=BROWSER)
    visitor.get("/r/sam-2?src=newsletter", base_url=APP, headers=BROWSER)

    assert referral_seen_by(visitor, APP) == ("sam-2", "newsletter")


def test_forged_or_expired_referral_cookie_gives_no_credit(env, monkeypatch):
    partner()
    with app.web_app.test_request_context("/", base_url=APP, headers={"Cookie": f"{app.REFERRAL_COOKIE}=pat-1"}):
        assert app.current_referral() == ("", "")
    visitor = app.web_app.test_client()
    visitor.get("/r/pat-1", base_url=APP, headers=BROWSER)
    monkeypatch.setattr(app, "REFERRAL_COOKIE_DAYS", -1)
    assert referral_seen_by(visitor, APP) == ("", "")


def test_landing_choice_and_unknown_or_paused_partners(env):
    affiliate = partner()
    visitor = app.web_app.test_client()

    assert visitor.get("/r/pat-1?to=pricing", base_url=APP, headers=BROWSER).headers["Location"] == SITE + "/pricing"
    assert visitor.get("/r/pat-1?to=signup", base_url=APP, headers=BROWSER).headers["Location"].endswith("/signup")
    assert visitor.get("/r/pat-1?to=https://evil.example", base_url=APP, headers=BROWSER).headers["Location"] == SITE + "/"

    stranger = app.web_app.test_client()
    unknown = stranger.get("/r/nobody", base_url=APP, headers=BROWSER)
    assert unknown.status_code == 302 and not any(v.startswith(app.REFERRAL_COOKIE) for v in unknown.headers.getlist("Set-Cookie"))

    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_accounts SET status = 'paused' WHERE id = ?", (affiliate["id"],))
        conn.commit()
    paused = stranger.get("/r/pat-1", base_url=APP, headers=BROWSER)
    assert not any(v.startswith(app.REFERRAL_COOKIE) for v in paused.headers.getlist("Set-Cookie"))


def test_clicks_are_counted_per_link_and_bots_are_not(env):
    affiliate = partner()
    visitor = app.web_app.test_client()

    for _ in range(3):
        visitor.get("/r/pat-1", base_url=APP, headers=BROWSER)
    visitor.get("/r/pat-1?src=flyer", base_url=APP, headers=BROWSER)
    visitor.get("/r/pat-1/electric-bill-birthday?src=flyer", base_url=APP, headers=BROWSER)
    visitor.get("/r/pat-1", base_url=APP, headers={"User-Agent": "facebookexternalhit/1.1"})
    visitor.get("/r/pat-1", base_url=APP, headers={"User-Agent": "Googlebot/2.1"})
    visitor.get("/r/pat-1", base_url=APP, headers={"User-Agent": ""})

    summary = app.affiliate_click_summary(affiliate["id"])
    assert summary["total"] == 5 and summary["recent"] == 5
    assert {item["label"]: item["total"] for item in summary["sources"]} == {"Main link": 3, "flyer": 2}
    with app.get_db_connection() as conn:
        columns = set(app.table_columns(conn, "affiliate_clicks"))
    assert columns == {"id", "affiliate_id", "source_tag", "click_date", "clicks"}  # Counts only, nothing about visitors.


def test_commission_carries_the_link_label_and_dashboard_shows_it(env):
    pat, affiliate = portal_client()
    app.record_affiliate_click(affiliate["id"], "flyer")
    customer = app.create_customer_user("buyer@example.com", "Buyer")
    app.record_affiliate_commission(app.get_affiliate(affiliate["id"]), "evt_1", customer["id"], 999, "usd", source_tag="Flyer")

    page = pat.get("/affiliates", base_url=LOCAL).get_data(as_text=True)

    assert "Where your clicks come from" in page
    assert "<td>flyer</td><td>1</td><td>1</td><td>1</td>" in page
    assert "credited to you for 60 days" in page


def test_checkout_metadata_uses_the_cookie_when_the_session_is_gone(env):
    partner()
    visitor = app.web_app.test_client()
    visitor.get("/r/pat-1?src=podcast", base_url=APP, headers=BROWSER)
    customer = app.create_customer_user("buyer@example.com", "Buyer")
    plan = app.get_billing_plan(app.DEFAULT_BILLING_PLAN_ID)

    with app.web_app.test_request_context("/", base_url=APP, headers={"Cookie": cookie_header(visitor)}):
        metadata = app.build_stripe_metadata(customer, plan)

    assert metadata["affiliate_slug"] == "pat-1" and metadata["affiliate_tag"] == "podcast"


def test_partner_can_rename_their_link_and_old_links_keep_working(env):
    pat, affiliate = portal_client()
    partner("sam-2", "sam@example.com", "Sam Sharer")

    for bad, message in [("ab", b"3 to 40"), ("Admin", b"reserved"), ("sam-2", b"already taken"), ("no spaces", b"3 to 40")]:
        response = pat.post("/affiliates/link-name", base_url=LOCAL, data={"link_name": bad}, follow_redirects=True)
        assert message in response.data, bad
    renamed = pat.post("/affiliates/link-name", base_url=LOCAL, data={"link_name": "maria"}, follow_redirects=True)
    assert b"Your link is now /r/maria." in renamed.data

    assert app.get_affiliate(affiliate["id"])["slug"] == "maria"
    assert app.get_affiliate_by_slug("pat-1")["id"] == affiliate["id"]  # The old link still credits Pat.
    assert app.get_affiliate_by_slug("maria")["id"] == affiliate["id"]
    # Nobody else can take Pat's old name, by renaming or by a new account.
    with pytest.raises(ValueError, match="already taken"):
        app.rename_affiliate_slug(app.get_affiliate_by_slug("sam-2")["id"], "pat-1")
    with pytest.raises(ValueError, match="already in use"):
        app.create_affiliate_account("Copycat", "copy@example.com", "pat-1", "10")
    # Pat can go back to the old name.
    assert app.rename_affiliate_slug(affiliate["id"], "pat-1") == "pat-1"
    assert app.get_affiliate_by_slug("maria")["id"] == affiliate["id"]


def test_link_builder_and_qr_code(env):
    pat, _ = portal_client()

    page = pat.get("/affiliates/share?label=Church Flyer&to=pricing", base_url=LOCAL).get_data(as_text=True)
    assert "/r/pat-1?to=pricing&amp;src=church-flyer" in page
    assert "/affiliates/qr.svg?label=church-flyer&amp;to=pricing" in page

    qr = pat.get("/affiliates/qr.svg?label=church-flyer&to=pricing", base_url=LOCAL)
    assert qr.status_code == 200 and qr.headers["Content-Type"] == "image/svg+xml"
    assert qr.data.lstrip().startswith(b"<?xml") or b"<svg" in qr.data[:200]
    download = pat.get("/affiliates/qr.svg?download=1", base_url=LOCAL)
    assert "attachment" in download.headers["Content-Disposition"]

    stranger = app.web_app.test_client()
    assert stranger.get("/affiliates/qr.svg", base_url=LOCAL).status_code == 302
