"""Paid sign-ups are finished even when the customer's browser never comes back from Stripe."""
import threading

import pytest

import app
import signup_recovery
from test_app import (
    FakeStripe,
    FakeStripeCheckoutSession,
    FakeStripeWebhook,
    configure_tmp_paths,
    customer_sign_in,
    install_fake_stripe,
    sign_in,
    stub_utility_lookup,
    token_from_latest_email,
)
from test_signup_payment import FORM, FakeStripeSubscription

API = app
SESSIONS = {}
WEBHOOK_HEADERS = {"Stripe-Signature": "t=1,v1=x"}


@pytest.fixture
def paid(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch, company="Duke Energy Carolinas, LLC")
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    FakeStripeSubscription.calls = []
    monkeypatch.setattr(FakeStripe, "Subscription", FakeStripeSubscription, raising=False)
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_home_energy_watch")
    app.EMAIL_OUTBOX.clear()
    SESSIONS.clear()

    def create(**kwargs):
        FakeStripeCheckoutSession.calls.append(kwargs)
        session_id = f"cs_test_{len(SESSIONS) + 1}"
        SESSIONS[session_id] = {
            "id": session_id, "client_reference_id": kwargs["client_reference_id"], "customer": f"cus_{len(SESSIONS) + 1}",
            "subscription": {"id": f"sub_{len(SESSIONS) + 1}", "status": "active", "current_period_end": 1784505600},
            "payment_intent": {"id": "pi_1", "charges": {"data": [{"receipt_url": "https://pay.stripe.com/receipts/test"}]}},
            "payment_status": "unpaid", "amount_total": 9999, "currency": "usd", "metadata": dict(kwargs["metadata"]),
        }
        return {"id": session_id, "url": f"https://checkout.stripe.com/c/{session_id}"}

    def retrieve(session_id, expand=None):
        FakeStripeCheckoutSession.calls.append({"retrieve": session_id})
        return SESSIONS[session_id]

    monkeypatch.setattr(FakeStripeCheckoutSession, "create", staticmethod(create))
    monkeypatch.setattr(FakeStripeCheckoutSession, "retrieve", staticmethod(retrieve))
    yield app.web_app.test_client()
    app.EMAIL_OUTBOX.clear()


def start(client, base_url=None, **changes):
    """Fill in the sign-up form and get sent to Stripe. Returns the checkout session id."""
    response = client.post("/signup", data={**FORM, **changes}, base_url=base_url)
    assert response.status_code == 302, response.get_data(as_text=True)[:300]
    return response.headers["Location"].rsplit("/", 1)[1]


def pay(session_id):
    SESSIONS[session_id]["payment_status"] = "paid"


def webhook(session_id, event_id="evt_1", event_type="checkout.session.completed", created=None):
    event_object = {**SESSIONS[session_id], "subscription": SESSIONS[session_id]["subscription"]["id"]}
    FakeStripeWebhook.event = {"id": event_id, "type": event_type, "data": {"object": event_object}}
    if created is not None:
        FakeStripeWebhook.event["created"] = created
    return app.web_app.test_client().post("/stripe/webhook", data=b"{}", headers=WEBHOOK_HEADERS)


def row(session_id):
    return signup_recovery.get_by_session(API, session_id)


def count(table, where="1 = 1"):
    with app.get_db_connection() as conn:
        return conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}").fetchone()["n"]


def audit(action):
    return count("audit_events", f"action = '{action}'")


def verification_emails():
    return [mail for mail in app.EMAIL_OUTBOX if "token=" in mail["text_body"]]


def signed_in(client):
    with client.session_transaction() as session:
        return "customer_user_id" in session


def test_the_form_is_stored_encrypted_and_no_account_exists_before_payment(paid):
    session_id = start(paid)

    stored = row(session_id)
    assert stored["status"] == "started" and stored["customer_user_id"] is None
    for private in ("duke-123", "Main St", "owner@example.com", "Home Owner"):
        assert private not in stored["sealed_payload"]
    assert count("customer_users") == 0 and count("accounts", "account_number = 'duke-123'") == 0


def test_customer_who_paid_and_closed_the_tab_still_gets_their_account(paid):
    session_id = start(paid)
    pay(session_id)

    assert webhook(session_id).status_code == 200            # The browser never comes back.

    customer = app.get_customer_user_by_email("owner@example.com")
    account = app.find_account("duke-123")
    billing = app.load_customer_billing(int(customer["id"]))
    assert (billing["status"], billing["stripe_subscription_id"], billing["checkout_session_id"]) == ("active", "sub_1", session_id)
    assert FakeStripeSubscription.calls[0][1]["metadata"]["account_id"] == str(account["id"])
    assert {audit(name) for name in ("customer.signup", "customer.policy_accepted", "utility.authorization_granted", "billing.signup_paid")} == {1}
    stored = row(session_id)
    assert stored["status"] == "completed" and stored["sealed_payload"] is None   # The form is erased once used.
    # They get in the normal way: the confirmation link sent to the address they typed.
    assert len(verification_emails()) == 1 and verification_emails()[0]["recipient"] == "owner@example.com"
    visitor = app.web_app.test_client()
    confirmed = visitor.post("/customer/verify-email", data={"token": token_from_latest_email()})
    assert confirmed.headers["Location"].endswith("/customer") and signed_in(visitor)


def test_webhook_first_then_the_browser_returns(paid):
    session_id = start(paid)
    pay(session_id)
    webhook(session_id)

    page = paid.get(f"/signup/complete?session_id={session_id}")

    assert b"Check your email" in page.data
    assert count("customer_users") == 1 and count("accounts", "account_number = 'duke-123'") == 1
    assert len(verification_emails()) == 1 and audit("customer.signup") == 1 and audit("billing.signup_paid") == 1


def test_browser_returns_first_then_the_webhook_and_its_duplicates(paid):
    session_id = start(paid)
    pay(session_id)
    assert b"Check your email" in paid.get(f"/signup/complete?session_id={session_id}").data

    for event_id in ("evt_1", "evt_1", "evt_2"):             # A redelivery and a second event for the same checkout.
        assert webhook(session_id, event_id).status_code == 200
    replay = paid.get(f"/signup/complete?session_id={session_id}")

    assert replay.status_code == 302
    assert count("customer_users") == 1 and count("customer_billing", "stripe_subscription_id = 'sub_1'") == 1
    assert len(verification_emails()) == 1 and audit("customer.signup") == 1 and audit("billing.signup_paid") == 1


def test_another_browser_with_the_return_link_finishes_it_but_is_not_signed_in(paid):
    session_id = start(paid)
    pay(session_id)
    other = app.web_app.test_client()

    response = other.get(f"/signup/complete?session_id={session_id}", follow_redirects=True)

    assert app.get_customer_user_by_email("owner@example.com") is not None
    assert not signed_in(other)
    assert b"your account is ready" in response.data
    for private in (b"owner@example.com", b"duke-123", b"Main St"):
        assert private not in response.data
    assert verification_emails()[0]["recipient"] == "owner@example.com"


def test_unknown_or_unpaid_return_links_create_nothing(paid):
    session_id = start(paid)
    other = app.web_app.test_client()
    lookups = len(FakeStripeCheckoutSession.calls)

    unknown = other.get("/signup/complete?session_id=cs_made_up", follow_redirects=True)
    assert b"no longer has your sign-up details" in unknown.data
    assert len(FakeStripeCheckoutSession.calls) == lookups   # We do not ask Stripe about ids we never issued.

    unpaid = other.get(f"/signup/complete?session_id={session_id}", follow_redirects=True)
    assert b"Payment has not finished yet" in unpaid.data
    assert count("customer_users") == 0 and row(session_id)["status"] == "started"


def test_a_payment_that_clears_later_is_finished_when_stripe_says_so(paid):
    session_id = start(paid)
    assert webhook(session_id).status_code == 200            # Completed, but the bank debit has not cleared.
    assert count("customer_users") == 0

    pay(session_id)
    assert webhook(session_id, "evt_2", "checkout.session.async_payment_succeeded").status_code == 200

    assert count("customer_users") == 1 and row(session_id)["status"] == "completed"


def test_a_webhook_claiming_payment_is_not_believed_without_stripe(paid):
    session_id = start(paid)
    forged = {**SESSIONS[session_id], "payment_status": "paid"}
    FakeStripeWebhook.event = {"id": "evt_forged", "type": "checkout.session.completed", "data": {"object": forged}}

    app.web_app.test_client().post("/stripe/webhook", data=b"{}", headers=WEBHOOK_HEADERS)

    assert count("customer_users") == 0 and row(session_id)["status"] == "started"   # Stripe's lookup still says unpaid.


def test_failure_after_the_account_is_created_is_retried_without_a_second_account(paid, monkeypatch):
    session_id = start(paid)
    pay(session_id)
    real = app.apply_checkout_session_to_billing
    monkeypatch.setattr(app, "apply_checkout_session_to_billing", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database hiccup")))

    assert webhook(session_id).status_code >= 400             # Unexpected: Stripe is asked to deliver it again.

    stuck = row(session_id)
    assert stuck["status"] == "paid" and stuck["customer_user_id"] and stuck["last_error"] == "Unexpected error (RuntimeError)"
    assert count("processed_stripe_events", "event_id = 'evt_1'") == 0
    assert verification_emails() == []                        # Nobody is told it worked before it did.
    monkeypatch.setattr(app, "apply_checkout_session_to_billing", real)

    assert webhook(session_id).status_code == 200             # Stripe's redelivery.

    assert count("customer_users") == 1 and count("accounts", "account_number = 'duke-123'") == 1
    assert audit("customer.signup") == 1 and len(verification_emails()) == 1
    assert row(session_id)["status"] == "completed" and row(session_id)["attempts"] == 2


def test_a_problem_only_a_person_can_fix_goes_to_the_admin_list(paid):
    session_id = start(paid)
    pay(session_id)
    with app.get_db_connection() as conn:                     # Someone else registers that electric account meanwhile.
        app.get_or_create_account(conn, "duke-123")
        conn.commit()

    assert webhook(session_id).status_code == 200             # Not retried by Stripe: retrying cannot help.

    assert row(session_id)["status"] == "paid" and "already registered" in row(session_id)["last_error"]
    admin = app.web_app.test_client()
    sign_in(admin)
    page = admin.get("/admin/billing").get_data(as_text=True)
    assert "owner@example.com" in page and session_id in page and "already registered" in page
    retried = admin.post(f"/admin/billing/signups/{row(session_id)['id']}/retry", follow_redirects=True)
    assert b"It still could not be finished" in retried.data and audit("billing.signup_recovery_retry") == 1
    assert count("customer_users") == 0


def test_admin_retry_finishes_a_stuck_signup(paid, monkeypatch):
    session_id = start(paid)
    pay(session_id)
    real = app.record_signup_events
    monkeypatch.setattr(app, "record_signup_events", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    webhook(session_id)
    monkeypatch.setattr(app, "record_signup_events", real)
    admin = app.web_app.test_client()
    sign_in(admin)

    done = admin.post(f"/admin/billing/signups/{row(session_id)['id']}/retry", follow_redirects=True)

    assert b"The account is set up" in done.data and b"Every paid sign-up has its account" in done.data
    assert count("customer_users") == 1 and len(verification_emails()) == 1


def test_billing_admin_is_for_admins_only(paid):
    session_id = start(paid)
    pay(session_id)
    with app.get_db_connection() as conn:
        app.get_or_create_account(conn, "duke-123")
        conn.commit()
    webhook(session_id)
    signup_id = row(session_id)["id"]
    app.create_customer_user("other@example.com", "Other Person")
    customer = app.web_app.test_client()
    customer_sign_in(customer, "other@example.com")

    for client in (app.web_app.test_client(), customer):
        page = client.get("/admin/billing")
        assert page.status_code == 302 and b"owner@example.com" not in page.data
        assert client.post(f"/admin/billing/signups/{signup_id}/retry").status_code in (302, 400, 403)
        assert client.post("/admin/billing/signups/check").status_code in (302, 400, 403)
    assert audit("billing.signup_recovery_retry") == 0 and row(session_id)["attempts"] == 1


def test_two_requests_finishing_at_once_create_one_account(paid):
    session_id = start(paid)
    pay(session_id)
    barrier = threading.Barrier(4)
    outcomes = []

    def go():
        barrier.wait()
        outcomes.append(signup_recovery.finalize(API, session_id, base_url="https://app.homeenergywatch.com")["status"])

    threads = [threading.Thread(target=go) for _ in range(4)]
    [thread.start() for thread in threads]
    [thread.join(20) for thread in threads]

    assert sorted(set(outcomes)) in (["busy", "completed"], ["completed"]) and outcomes.count("completed") >= 1
    assert count("customer_users") == 1 and count("accounts", "account_number = 'duke-123'") == 1
    assert audit("customer.signup") == 1 and len(verification_emails()) == 1


def test_a_crashed_attempt_is_picked_up_again(paid):
    session_id = start(paid)
    pay(session_id)
    with app.get_db_connection() as conn:                     # A worker claimed it, then died.
        conn.execute("UPDATE pending_signups SET status = 'paid', claimed_at = '2026-01-01T00:00:00', attempts = 1")
        conn.commit()

    assert signup_recovery.reconcile(API, "https://app.homeenergywatch.com")["finished"] == 1
    assert count("customer_users") == 1


def test_webhook_is_redelivered_while_another_request_holds_the_signup(paid, monkeypatch):
    session_id = start(paid)
    pay(session_id)
    monkeypatch.setattr(signup_recovery, "wait_for", lambda api, sid, seconds=0: signup_recovery.result("busy"))
    with app.get_db_connection() as conn:                     # Another request claimed it a moment ago, then crashed.
        conn.execute("UPDATE pending_signups SET claimed_at = ?", (app.timestamp_now(),))
        conn.commit()

    assert webhook(session_id).status_code >= 400             # Not acknowledged, so Stripe tries again later.
    assert count("processed_stripe_events", "event_id = 'evt_1'") == 0 and count("customer_users") == 0

    with app.get_db_connection() as conn:                     # Later, the dead claim has gone stale.
        conn.execute("UPDATE pending_signups SET claimed_at = '2026-01-01T00:00:00'")
        conn.commit()
    assert webhook(session_id).status_code == 200 and count("customer_users") == 1


def test_reconcile_sends_a_confirmation_email_that_never_went_out(paid, monkeypatch):
    session_id = start(paid)
    pay(session_id)
    assert signup_recovery.finalize(API, session_id, notify=False)["status"] == "completed"   # The request died before emailing.
    assert verification_emails() == []
    assert signup_recovery.reconcile(API, "https://app.homeenergywatch.com")["emailed"] == 0   # Too soon: it may still be on its way.
    with app.get_db_connection() as conn:
        conn.execute("UPDATE pending_signups SET completed_at = ?", (signup_recovery._ago(3600),))
        conn.commit()

    assert signup_recovery.reconcile(API, "https://app.homeenergywatch.com")["emailed"] == 1
    assert signup_recovery.reconcile(API, "https://app.homeenergywatch.com")["emailed"] == 0
    assert len(verification_emails()) == 1


def test_reconcile_finds_missed_payments_and_erases_forms_that_can_never_be_paid(paid):
    missed = start(paid)
    abandoned = start(paid, email="gone@example.com", account_number="duke-456")
    recent = start(paid, email="still@example.com", account_number="duke-789")
    pay(missed)                                               # Paid, but the webhook never reached us.
    with app.get_db_connection() as conn:
        conn.execute("UPDATE pending_signups SET created_at = '2026-01-01T00:00:00' WHERE checkout_session_id IN (?, ?)", (missed, abandoned))
        conn.commit()

    counts = signup_recovery.reconcile(API, "https://app.homeenergywatch.com")

    assert (counts["finished"], counts["unpaid"], counts["erased"]) == (1, 1, 1)
    assert app.get_customer_user_by_email("owner@example.com") is not None
    assert (row(abandoned)["status"], row(abandoned)["sealed_payload"]) == ("expired", None)
    assert row(recent)["status"] == "started" and row(recent)["sealed_payload"]      # Too new to ask about or erase.
    assert count("customer_users") == 1


def test_an_out_of_order_event_still_finishes_the_signup(paid):
    session_id = start(paid)
    pay(session_id)
    FakeStripeWebhook.event = {
        "id": "evt_sub", "type": "customer.subscription.updated", "created": 2000,
        "data": {"object": {"id": "sub_1", "status": "active", "metadata": {}}},
    }
    app.web_app.test_client().post("/stripe/webhook", data=b"{}", headers=WEBHOOK_HEADERS)

    assert webhook(session_id, "evt_late", created=1000).status_code == 200   # Older than the event already seen.

    assert count("customer_users") == 1 and row(session_id)["status"] == "completed"


def test_signed_in_customer_adding_an_account_who_never_returns(paid):
    app.create_customer_user("owner@example.com", "Home Owner")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE customer_users SET email_verified_at = '2026-01-01T00:00:00' WHERE email = 'owner@example.com'")
        conn.commit()
    customer_sign_in(paid, "owner@example.com")
    first = start(paid, account_number="duke-111")
    second = start(paid, account_number="duke-222")
    pay(first), pay(second)

    assert webhook(first, "evt_a").status_code == 200 and webhook(second, "evt_b").status_code == 200

    customer = app.get_customer_user_by_email("owner@example.com")
    assert count("customer_users") == 1
    # Two electric accounts under one login, each with its own subscription.
    assert count("customer_billing", f"customer_user_id = {customer['id']} AND stripe_subscription_id IN ('sub_1', 'sub_2')") == 2
    assert verification_emails() == []                        # Already verified; nothing to confirm.

    # Someone else holding the return link gets nothing from it.
    app.create_customer_user("nosy@example.com", "Nosy Neighbor")
    nosy = app.web_app.test_client()
    customer_sign_in(nosy, "nosy@example.com")
    nosy.get(f"/signup/complete?session_id={first}")
    assert b"duke-111" not in nosy.get("/customer", follow_redirects=True).data


def test_stripe_being_unreachable_changes_nothing_and_is_retried(paid, monkeypatch):
    session_id = start(paid)
    pay(session_id)
    real = FakeStripeCheckoutSession.retrieve
    monkeypatch.setattr(FakeStripeCheckoutSession, "retrieve", staticmethod(lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down"))))

    assert webhook(session_id).status_code >= 400             # Not a 2xx, so Stripe delivers it again.
    assert count("customer_users") == 0 and row(session_id)["status"] == "started"
    monkeypatch.setattr(FakeStripeCheckoutSession, "retrieve", real)

    assert webhook(session_id).status_code == 200
    assert count("customer_users") == 1


def test_affiliate_commission_is_recorded_once_however_the_signup_finishes(paid):
    affiliate = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat-1", "10")
    paid.get("/r/pat-1", base_url="https://app.homeenergywatch.com", headers={"User-Agent": "Mozilla/5.0 Safari/605"})
    session_id = start(paid, base_url="https://app.homeenergywatch.com")
    pay(session_id)

    webhook(session_id)
    paid.get(f"/signup/complete?session_id={session_id}", base_url="https://app.homeenergywatch.com")
    webhook(session_id, "evt_2")

    assert count("affiliate_commissions", f"affiliate_id = {affiliate['id']}") == 1
