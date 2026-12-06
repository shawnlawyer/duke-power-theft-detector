"""Submitting the same form twice does the work once, and never charges twice."""
import threading
import time

import pytest

import app
import signup_recovery
import submit_guard
from test_app import (
    FakeStripe,
    FakeStripeCheckoutSession,
    authorize_account,
    configure_tmp_paths,
    customer_sign_in,
    install_fake_stripe,
    stub_utility_lookup,
    token_from_latest_email,
)
from test_signup_payment import FORM

SUBMIT = "a1b2c3d4e5f6a7b8c9d0e1f2"
OTHER = "ffffeeeeddddccccbbbbaaaa"


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    authorize_account("acct-1", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)
    return client


def note(client, body="Furnace serviced", submit_id=SUBMIT, **extra):
    data = {"account_number": "acct-1", "note_date": "2024-01-02", "body": body, **extra}
    if submit_id:
        data["_submit_id"] = submit_id
    return client.post("/account/notes", data=data)


def notes():
    return [item["body"] for item in app.list_account_notes("acct-1")]


def flashes(client):
    with client.session_transaction() as session:
        return [message for _category, message in session.get("_flashes", [])]


def test_the_same_submission_twice_is_done_once_and_answered_the_same_way(env):
    first = note(env)
    second = note(env)

    assert notes() == ["Furnace serviced"]
    assert (second.status_code, second.headers["Location"]) == (303, first.headers["Location"])
    assert flashes(env) == ["Note saved."]                  # The original message, once.


def test_a_changed_form_a_fresh_page_or_no_id_is_a_new_submission(env):
    note(env)
    note(env, body="Changed the filter")                    # Same page, different values.
    note(env, submit_id=OTHER)                              # A freshly loaded page.
    note(env, submit_id=None), note(env, submit_id=None)    # No script: behaves as it always did.

    assert sorted(notes()) == ["Changed the filter"] + ["Furnace serviced"] * 4


def test_another_person_with_the_same_id_is_not_mistaken_for_a_repeat(env):
    app.create_customer_user("second@example.com", "Second Manager", "customer-password-456")
    app.add_account_access_email("acct-1", "second@example.com", full_name="Second Manager", access_level="Manager")
    second = app.web_app.test_client()
    customer_sign_in(second, "second@example.com")

    note(env), note(second)

    assert len(notes()) == 2


def test_a_crash_or_a_page_of_errors_is_not_remembered(env, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(app, "customer_can_manage_own_history_without_data_permission", boom)
    assert note(env).status_code == 500
    monkeypatch.setattr(app, "customer_can_manage_own_history_without_data_permission", lambda *a, **k: True)
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM form_submissions").fetchone()["n"] == 0

    note(env)                                               # The same click again now goes through.
    assert notes() == ["Furnace serviced"]


def test_a_request_that_signs_someone_in_is_never_answered_from_memory(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.EMAIL_OUTBOX.clear()
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    client = app.web_app.test_client()
    client.post("/login", data={"email": "owner@example.com"})
    token = token_from_latest_email()
    client.get("/login/token", query_string={"token": token})

    signed_in = client.post("/login/token", data={"token": token, "_submit_id": SUBMIT})

    with client.session_transaction() as session:
        assert session.get("customer_user_id")
    assert signed_in.status_code == 302
    # The redirect alone would not carry the sign-in, so nothing is kept to replay.
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM form_submissions").fetchone()["n"] == 0


def test_two_copies_arriving_together_do_the_work_once(env, monkeypatch):
    real = app.add_customer_account_note
    entered = threading.Event()

    def slow(*args, **kwargs):
        entered.set()
        time.sleep(0.6)
        return real(*args, **kwargs)

    monkeypatch.setattr(app, "add_customer_account_note", slow)
    cookie = env.get_cookie("home_energy_watch_session").value
    results = []

    def send():
        client = app.web_app.test_client()
        client.set_cookie("home_energy_watch_session", cookie)
        results.append(note(client).status_code)

    first = threading.Thread(target=send)
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=send)                  # Arrives while the first is still working.
    second.start()
    first.join(10), second.join(10)

    assert notes() == ["Furnace serviced"] and sorted(results) == [302, 303]


def test_a_repeat_that_cannot_wait_any_longer_is_told_so_and_does_nothing(env, monkeypatch):
    key_holder = {}
    real_begin = submit_guard.begin
    monkeypatch.setattr(submit_guard, "begin", lambda api, key, endpoint: key_holder.setdefault("state", real_begin(api, key, endpoint)))
    note(env)                                               # First copy: claims, runs, finishes.
    monkeypatch.setattr(submit_guard, "begin", lambda api, key, endpoint: ("running", None))
    monkeypatch.setattr(submit_guard, "wait", lambda api, key, seconds=0: ("running", None))

    stuck = note(env)

    assert stuck.status_code == 409 and b"Nothing was done twice" in stuck.data and notes() == ["Furnace serviced"]


def test_old_results_are_not_replayed_forever(env):
    note(env)
    with app.get_db_connection() as conn:
        conn.execute("UPDATE form_submissions SET created_at = '2026-01-01T00:00:00'")
        conn.commit()

    note(env)                                               # Same page left open for an hour, then used again.

    assert len(notes()) == 2


# --- Money: these do not depend on the script or the id. -----------------------------------------

@pytest.fixture
def billing(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    authorize_account("duke-checkout", email="owner@example.com")
    app.record_customer_plan_selection(int(customer["id"]), "home")
    client = app.web_app.test_client()
    customer_sign_in(client)
    return client, customer


def creates():
    return [call for call in FakeStripeCheckoutSession.calls if "mode" in call]


def open_session(**changes):
    return {"id": "cs_test_123", "client_reference_id": "1", "status": "open", "payment_status": "unpaid",
            "url": "https://checkout.stripe.com/c/cs_test_123", "metadata": {"customer_user_id": "1", "plan_id": "home"}, **changes}


def test_starting_checkout_twice_leads_to_one_payment_page(billing):
    client, customer = billing
    first = client.post("/billing/checkout", data={"plan_id": "home"})
    FakeStripeCheckoutSession.retrieve_result = open_session(client_reference_id=str(customer["id"]))

    second = client.post("/billing/checkout", data={"plan_id": "home"})     # Second click, or a second tab.

    assert len(creates()) == 1
    assert second.headers["Location"] == first.headers["Location"] == "https://checkout.stripe.com/c/cs_test_123"


def test_an_expired_or_foreign_earlier_checkout_is_not_reused(billing):
    client, customer = billing
    client.post("/billing/checkout", data={"plan_id": "home"})

    FakeStripeCheckoutSession.retrieve_result = open_session(client_reference_id=str(customer["id"]), status="expired", url=None)
    client.post("/billing/checkout", data={"plan_id": "home"})
    FakeStripeCheckoutSession.retrieve_result = open_session(client_reference_id="999")
    client.post("/billing/checkout", data={"plan_id": "home"})

    assert len(creates()) == 3


def test_checkout_already_paid_is_applied_instead_of_charging_again(billing):
    client, customer = billing
    client.post("/billing/checkout", data={"plan_id": "home"})
    FakeStripeCheckoutSession.retrieve_result = {
        **open_session(client_reference_id=str(customer["id"]), status="complete", payment_status="paid", url=None),
        "customer": "cus_123", "subscription": {"id": "sub_123", "status": "active", "current_period_end": 1784505600},
    }

    again = client.post("/billing/checkout", data={"plan_id": "home"}, follow_redirects=True)

    assert len(creates()) == 1 and b"already went through" in again.data
    assert app.load_customer_billing(int(customer["id"]))["status"] == "active"
    # And once active, a third try is refused outright.
    third = client.post("/billing/checkout", data={"plan_id": "home"}, follow_redirects=True)
    assert len(creates()) == 1 and b"already has an active plan" in third.data


@pytest.fixture
def signup(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch, company="Duke Energy Carolinas, LLC")
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    return app.web_app.test_client()


def test_signing_up_twice_with_the_same_form_opens_one_payment_page(signup):
    first = signup.post("/signup", data=FORM)
    reference = creates()[0]["client_reference_id"]
    FakeStripeCheckoutSession.retrieve_result = open_session(client_reference_id=reference)

    second = signup.post("/signup", data=FORM)

    assert len(creates()) == 1 and second.headers["Location"] == first.headers["Location"]

    different = signup.post("/signup", data={**FORM, "address": "9 Other Rd Charlotte NC"})   # A real change is a new checkout.
    assert different.status_code == 302 and len(creates()) == 2


def test_same_form_after_paying_goes_to_finish_instead_of_paying_again(signup):
    signup.post("/signup", data=FORM)
    reference = creates()[0]["client_reference_id"]
    FakeStripeCheckoutSession.retrieve_result = open_session(client_reference_id=reference, status="complete", payment_status="paid")

    again = signup.post("/signup", data=FORM)

    assert len(creates()) == 1 and again.headers["Location"].endswith("/signup/complete?session_id=cs_test_123")


def test_an_electric_account_already_paid_for_cannot_be_paid_for_again(signup, monkeypatch):
    signup.post("/signup", data=FORM)
    with app.get_db_connection() as conn:                   # Paid, account not created yet (for example, waiting on a retry).
        conn.execute("UPDATE pending_signups SET status = 'paid'")
        conn.commit()
    other_browser = app.web_app.test_client()

    refused = other_browser.post("/signup", data={**FORM, "email": "partner@example.com", "account_number": " DUKE-123 "})

    assert refused.status_code == 200 and b"already been received" in refused.data and len(creates()) == 1
    assert signup_recovery.paid_for_account(app, "duke-123") and not signup_recovery.paid_for_account(app, "duke-999")
    with app.get_db_connection() as conn:                   # The account number itself is not stored in the clear.
        stored = dict(conn.execute("SELECT * FROM pending_signups").fetchone())
    assert "duke-123" not in repr(stored).lower()
