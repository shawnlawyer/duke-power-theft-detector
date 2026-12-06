"""Admin billing view: one row per electric account, honest status, read-only checks with Stripe."""
import pytest

import app
import billing_support
from test_app import FakeStripe, FakeStripeCheckoutSession, authorize_account, configure_tmp_paths, customer_sign_in, install_fake_stripe, sign_in

SUBSCRIPTIONS = {}


class FakeSubscription:
    calls = []

    @classmethod
    def retrieve(cls, subscription_id, **kwargs):
        cls.calls.append(("retrieve", subscription_id))
        return SUBSCRIPTIONS[subscription_id]

    @classmethod
    def modify(cls, subscription_id, **kwargs):
        cls.calls.append(("modify", subscription_id))
        return {"id": subscription_id}


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    FakeSubscription.calls = []
    SUBSCRIPTIONS.clear()
    monkeypatch.setattr(FakeStripe, "Subscription", FakeSubscription, raising=False)
    owner = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    other = app.create_customer_user("pat@example.com", "Pat Renter", "customer-password-456")
    house = authorize_account("house-1", email="owner@example.com")
    cabin = authorize_account("cabin-2", email="owner@example.com")
    flat = authorize_account("flat-3", email="pat@example.com")
    ids = {name: app.find_account(name)["id"] for name in ("house-1", "cabin-2", "flat-3")}
    app.upsert_customer_billing(int(owner["id"]), "home", "active", account_id=ids["house-1"], stripe_customer_id="cus_1", stripe_subscription_id="sub_house", current_period_end="2099-01-01T00:00:00+00:00")
    app.upsert_customer_billing(int(owner["id"]), "home-monthly", "past_due", account_id=ids["cabin-2"], stripe_customer_id="cus_1", stripe_subscription_id="sub_cabin")
    app.upsert_customer_billing(int(other["id"]), "home", "checkout_started", account_id=ids["flat-3"], checkout_session_id="cs_flat")
    admin = app.web_app.test_client()
    sign_in(admin)
    return admin, ids, owner, other


def billing_row(account_id):
    with app.get_db_connection() as conn:
        return dict(conn.execute("SELECT * FROM customer_billing WHERE account_id = ?", (account_id,)).fetchone())


def test_one_row_per_electric_account_with_plain_status(env):
    admin, ids, owner, other = env

    page = admin.get("/admin/billing").get_data(as_text=True)

    assert page.count("owner@example.com") == 2 and "house-1" in page and "cabin-2" in page and "flat-3" in page
    assert "Payment failed" in page and "Stripe could not collect the last payment." in page
    assert "https://dashboard.stripe.com/test/subscriptions/sub_house" in page
    assert "Checked: never" in page
    overview = billing_support.overview(app)
    assert overview["total"] == 3 and overview["attention_total"] == 1
    assert dict(overview["counts"]) == {"Active": 1, "Payment failed": 1, "Went to pay, did not finish": 1}


def test_search_and_filters(env):
    admin, ids, owner, other = env

    assert [row["account_number"] for row in billing_support.overview(app, search="PAT@")["page"]["rows"]] == ["flat-3"]
    assert [row["account_number"] for row in billing_support.overview(app, search="sub_cabin")["page"]["rows"]] == ["cabin-2"]
    assert [row["account_number"] for row in billing_support.overview(app, show="attention")["page"]["rows"]] == ["cabin-2"]
    assert [row["account_number"] for row in billing_support.overview(app, show="active")["page"]["rows"]] == ["house-1"]
    filtered = admin.get("/admin/billing?show=attention").get_data(as_text=True)
    assert "cabin-2" in filtered and "flat-3" not in filtered


def test_stale_and_inconsistent_records_are_called_out(env):
    admin, ids, owner, other = env
    with app.get_db_connection() as conn:
        conn.execute("UPDATE customer_billing SET current_period_end = '2020-01-01T00:00:00+00:00' WHERE account_id = ?", (ids["house-1"],))
        conn.execute("UPDATE customer_billing SET updated_at = '2026-01-01T00:00:00' WHERE account_id = ?", (ids["flat-3"],))
        conn.execute("UPDATE customer_billing SET subscription_status = 'active', stripe_subscription_id = NULL WHERE account_id = ?", (ids["cabin-2"],))
        conn.commit()

    notes = {row["account_number"]: row["attention"] for row in billing_support.rows(app)}

    assert "may be out of date" in notes["house-1"]
    assert "did not finish" in notes["flat-3"]
    assert "no Stripe subscription on record" in notes["cabin-2"]


def test_check_with_stripe_updates_our_copy_and_only_reads(env):
    admin, ids, owner, other = env
    SUBSCRIPTIONS["sub_cabin"] = {"id": "sub_cabin", "status": "active", "customer": "cus_1",
                                  "items": {"data": [{"current_period_end": 1900000000}]},
                                  "metadata": {"customer_user_id": str(owner["id"]), "account_id": str(ids["cabin-2"])}}

    done = admin.post(f"/admin/billing/accounts/{ids['cabin-2']}/refresh", follow_redirects=True)

    assert b"Changed from Payment failed to Active" in done.data
    row = billing_row(ids["cabin-2"])
    assert row["subscription_status"] == "active" and row["current_period_end"].startswith("2030-") and row["stripe_checked_at"]
    assert FakeSubscription.calls == [("retrieve", "sub_cabin")]                  # Nothing was changed at Stripe.
    assert billing_row(ids["house-1"])["subscription_status"] == "active"         # The other account under the same login is untouched.
    with app.get_db_connection() as conn:
        audit = dict(conn.execute("SELECT actor_type, metadata_json FROM audit_events WHERE action = 'billing.admin_refresh'").fetchone())
    assert audit["actor_type"] == "staff" and '"after":"active"' in audit["metadata_json"]


def test_a_subscription_stripe_says_is_someone_elses_is_not_applied(env):
    admin, ids, owner, other = env
    SUBSCRIPTIONS["sub_cabin"] = {"id": "sub_cabin", "status": "canceled", "metadata": {"customer_user_id": str(other["id"]), "account_id": str(ids["flat-3"])}}

    refused = admin.post(f"/admin/billing/accounts/{ids['cabin-2']}/refresh", follow_redirects=True)

    assert b"belongs to a different login or electric account" in refused.data
    assert billing_row(ids["cabin-2"])["subscription_status"] == "past_due" and billing_row(ids["cabin-2"])["stripe_checked_at"] is None


def test_checking_an_unfinished_checkout(env):
    admin, ids, owner, other = env
    FakeStripeCheckoutSession.retrieve_result = {"id": "cs_flat", "client_reference_id": str(other["id"]), "payment_status": "unpaid", "status": "expired", "metadata": {}}
    unpaid = admin.post(f"/admin/billing/accounts/{ids['flat-3']}/refresh", follow_redirects=True)
    assert b"No change: Went to pay, did not finish" in unpaid.data

    FakeStripeCheckoutSession.retrieve_result = {
        "id": "cs_flat", "client_reference_id": str(other["id"]), "payment_status": "paid", "customer": "cus_9",
        "subscription": {"id": "sub_flat", "status": "active", "current_period_end": 1900000000}, "metadata": {"account_id": str(ids["flat-3"])},
    }
    paid = admin.post(f"/admin/billing/accounts/{ids['flat-3']}/refresh", follow_redirects=True)
    assert b"to Active" in paid.data and billing_row(ids["flat-3"])["stripe_subscription_id"] == "sub_flat"


def test_stripe_being_down_changes_nothing(env, monkeypatch):
    admin, ids, owner, other = env
    monkeypatch.setattr(FakeSubscription, "retrieve", classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(ConnectionError("down"))))

    response = admin.post(f"/admin/billing/accounts/{ids['house-1']}/refresh", follow_redirects=True)

    assert b"reach Stripe, so nothing was changed" in response.data and billing_row(ids["house-1"])["stripe_checked_at"] is None


def test_only_admins_see_billing_or_can_check(env):
    admin, ids, owner, other = env
    customer = app.web_app.test_client()
    customer_sign_in(customer, "owner@example.com")

    for client in (app.web_app.test_client(), customer):
        page = client.get("/admin/billing")
        assert page.status_code == 302 and b"pat@example.com" not in page.data
        assert client.post(f"/admin/billing/accounts/{ids['flat-3']}/refresh").status_code == 302
    assert FakeSubscription.calls == [] and billing_row(ids["flat-3"])["stripe_checked_at"] is None


def test_long_lists_are_paged(env):
    admin, ids, owner, other = env
    for number in range(billing_support.PAGE_SIZE + 3):
        authorize_account(f"extra-{number}", email="owner@example.com")
        app.upsert_customer_billing(int(owner["id"]), "home", "active", account_id=app.find_account(f"extra-{number}")["id"], stripe_subscription_id=f"sub_x{number}")

    first = admin.get("/admin/billing").get_data(as_text=True)

    assert f"1–{billing_support.PAGE_SIZE} of {billing_support.PAGE_SIZE + 6}" in first and "Page 1 of 2" in first
    assert "Page 2 of 2" in admin.get("/admin/billing?page=2").get_data(as_text=True)
