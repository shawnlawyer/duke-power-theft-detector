"""Admin problems list: failed utility imports, Stripe events and emails, with safe retries."""
import pytest

import app
import ops_queue
from test_app import FIXTURE, FakeStripe, FakeStripeWebhook, authorize_account, configure_tmp_paths, customer_sign_in, install_fake_stripe, sign_in

HEADERS = {"Stripe-Signature": "t=1,v1=x"}
EVENTS = {}


class FakeEvent:
    calls = []

    @classmethod
    def retrieve(cls, event_id):
        cls.calls.append(event_id)
        return EVENTS[event_id]


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_APP_SECRET", "ops-test-secret")
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_home_energy_watch")
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    FakeEvent.calls = []
    EVENTS.clear()
    monkeypatch.setattr(FakeStripe, "Event", FakeEvent, raising=False)
    app.EMAIL_OUTBOX.clear()
    admin = app.web_app.test_client()
    sign_in(admin)
    yield admin
    app.EMAIL_OUTBOX.clear()


def connection_for(account="acct-1"):
    authorize_account(account)
    return app.save_utility_connection(account, {
        "provider_name": "Duke Energy", "connection_label": "Main login", "access_method": "customer_api_key",
        "access_identifier": "https://utility.example.test/meter.xml", "access_secret": "customer-approved-key-1234",
    })


def fail_sync(monkeypatch, connection, account="acct-1"):
    monkeypatch.setattr(app, "fetch_utility_connection_export", lambda c: (_ for _ in ()).throw(RuntimeError("Utility returned 503")))
    with pytest.raises(Exception):
        app.sync_utility_connection(account, int(connection["id"]))


def webhook(event):
    EVENTS[event["id"]] = event
    FakeStripeWebhook.event = event
    return app.web_app.test_client().post("/stripe/webhook", data=b"{}", headers=HEADERS)


def audit_count(action):
    with app.get_db_connection() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM audit_events WHERE action = ?", (action,)).fetchone()["n"]


def test_failed_utility_import_is_listed_and_retried(env, monkeypatch):
    connection = connection_for()
    fail_sync(monkeypatch, connection)

    page = env.get("/admin/problems").get_data(as_text=True)
    assert "Utility data that did not come in (1)" in page and "Utility returned 503" in page and "acct-1" in page
    assert "customer-approved-key-1234" not in page                   # Never the customer's utility secret.

    monkeypatch.setattr(app, "fetch_utility_connection_export", lambda c: {"filename": "duke-history.xml", "content": FIXTURE.read_bytes()})
    done = env.post(f"/admin/problems/utility/{connection['id']}/retry", follow_redirects=True)

    assert b"was brought in" in done.data and b"Utility data that did not come in (0)" in done.data
    assert app.count_imported_files("acct-1") == 1 and audit_count("operations.utility_retry") == 1
    again = env.post(f"/admin/problems/utility/{connection['id']}/retry", follow_redirects=True)   # Pressed again from a stale page.
    assert b"not failing any more" in again.data and app.count_imported_files("acct-1") == 1


def test_utility_failure_that_needs_the_customer_has_no_retry(env, monkeypatch):
    connection = connection_for()
    fail_sync(monkeypatch, connection)
    with app.get_db_connection() as conn:
        conn.execute("UPDATE utility_connections SET last_sync_status = 'authorization_revoked', last_sync_error = 'Permission withdrawn'")
        conn.commit()

    item = ops_queue.utility_failures(app)[0]
    assert not item["can_retry"] and "Only they can reconnect" in item["advice"]
    page = env.get("/admin/problems").get_data(as_text=True)
    assert f"/admin/problems/utility/{connection['id']}/retry" not in page


def test_stripe_event_that_fails_is_listed_then_cleared_when_it_succeeds(env, monkeypatch):
    event = {"id": "evt_broken", "type": "customer.subscription.updated", "created": 100,
             "data": {"object": {"id": "sub_1", "status": "active", "metadata": {"customer_user_id": "1", "plan_id": "home"}}}}
    real = app.upsert_customer_billing
    monkeypatch.setattr(app, "upsert_customer_billing", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret detail that must not be shown")))
    assert webhook(event).status_code == 400
    assert webhook(event).status_code == 400

    listed = ops_queue.recorded(app)
    assert [(item["source"], item["failure_key"], item["attempts"], item["error_type"]) for item in listed] == [("stripe_event", "evt_broken", 2, "RuntimeError")]
    page = env.get("/admin/problems").get_data(as_text=True)
    assert "evt_broken" in page and "secret detail" not in page         # The error type, never raw error text.

    monkeypatch.setattr(app, "upsert_customer_billing", lambda *a, **k: {})
    retried = env.post(f"/admin/problems/{listed[0]['id']}/retry", follow_redirects=True)
    assert b"event was applied" in retried.data and FakeEvent.calls == ["evt_broken"]
    assert ops_queue.recorded(app) == [] and audit_count("operations.failure_retry") == 1
    # Stripe's own redelivery afterwards is recognised as already applied.
    monkeypatch.setattr(app, "upsert_customer_billing", real)
    assert webhook(event).get_json()["status"] == "duplicate"


def test_stripe_redelivery_succeeding_clears_the_item_by_itself(env, monkeypatch):
    event = {"id": "evt_flaky", "type": "customer.subscription.updated", "created": 100,
             "data": {"object": {"id": "sub_1", "status": "active", "metadata": {"customer_user_id": "1", "plan_id": "home"}}}}
    monkeypatch.setattr(app, "upsert_customer_billing", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    webhook(event)
    monkeypatch.setattr(app, "upsert_customer_billing", lambda *a, **k: {})

    assert webhook(event).status_code == 200
    assert ops_queue.recorded(app) == []


def test_a_forged_webhook_is_not_recorded(env, monkeypatch):
    monkeypatch.setattr(FakeStripeWebhook, "construct_event", classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(ValueError("bad signature"))))
    assert app.web_app.test_client().post("/stripe/webhook", data=b"{}", headers=HEADERS).status_code == 400
    assert ops_queue.recorded(app) == []


def test_retry_is_bounded_and_dismiss_is_recorded(env, monkeypatch):
    ops_queue.note_stripe_event_failure(app, "evt_gone", "invoice.paid", RuntimeError("x"))
    failure = ops_queue.recorded(app)[0]
    monkeypatch.setattr(FakeEvent, "retrieve", classmethod(lambda cls, event_id: (_ for _ in ()).throw(ConnectionError("down"))))

    for _ in range(ops_queue.MAX_RETRIES):
        assert b"failed again" in env.post(f"/admin/problems/{failure['id']}/retry", follow_redirects=True).data
    capped = env.post(f"/admin/problems/{failure['id']}/retry", follow_redirects=True)
    assert b"tried many times" in capped.data and not ops_queue.recorded(app)[0]["can_retry"]

    assert b"Marked as handled" in env.post(f"/admin/problems/{failure['id']}/dismiss", follow_redirects=True).data
    assert ops_queue.recorded(app) == [] and audit_count("operations.failure_dismiss") == 1
    assert env.post(f"/admin/problems/{failure['id']}/nonsense").status_code == 404


def test_email_failures_are_listed_without_the_message_and_clear_on_success(env, monkeypatch):
    real = app.deliver_transactional_email
    monkeypatch.setattr(app, "deliver_transactional_email", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("SES rejected the message")))
    for _ in range(2):
        with pytest.raises(RuntimeError):
            app.send_transactional_email("owner@example.com", "Confirm your email", "https://app.example/verify?token=SECRET-TOKEN")

    item = ops_queue.recorded(app)[0]
    assert (item["source"], item["summary"], item["attempts"], item["detail"]) == ("email", "Confirm your email", 2, "To o****@example.com")
    with app.get_db_connection() as conn:
        stored = repr([dict(row) for row in conn.execute("SELECT * FROM operational_failures")])
    assert "SECRET-TOKEN" not in stored and "owner@example.com" not in stored and "SES rejected" not in stored
    page = env.get("/admin/problems").get_data(as_text=True)
    assert "Emails that could not be sent (1)" in page and "/retry" not in page.split("Emails that could not be sent")[1]

    monkeypatch.setattr(app, "deliver_transactional_email", real)
    app.send_transactional_email("owner@example.com", "Confirm your email", "body")
    assert ops_queue.recorded(app) == []


def test_only_admins_can_see_or_act(env, monkeypatch):
    connection = connection_for()
    fail_sync(monkeypatch, connection)
    ops_queue.note_stripe_event_failure(app, "evt_x", "invoice.paid", RuntimeError("x"))
    failure_id = ops_queue.recorded(app)[0]["id"]
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    customer = app.web_app.test_client()
    customer_sign_in(customer)

    for client in (app.web_app.test_client(), customer):
        page = client.get("/admin/problems")
        assert page.status_code == 302 and b"evt_x" not in page.data
        for path in (f"/admin/problems/utility/{connection['id']}/retry", f"/admin/problems/{failure_id}/retry", f"/admin/problems/{failure_id}/dismiss"):
            assert client.post(path).status_code == 302
    assert FakeEvent.calls == [] and len(ops_queue.recorded(app)) == 1 and audit_count("operations.utility_retry") == 0
