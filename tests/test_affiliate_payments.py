"""Commission ledger: first payments, renewals, refunds and disputes, in any delivery order."""
import itertools

import pytest

import app
import affiliate_payments
from test_app import configure_tmp_paths

_ids = itertools.count(1)


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.delenv("POWER_AFFILIATE_COMMISSION_BASE", raising=False)
    app.web_app.config["TESTING"] = True
    yield tmp_path


def event(event_type, obj, created=None, event_id=None):
    n = next(_ids)
    return {"id": event_id or f"evt_{n}", "type": event_type, "created": created if created is not None else 1_800_000_000 + n, "data": {"object": obj}}


def send(event_type, obj, **kwargs):
    return app.process_stripe_event(event(event_type, obj, **kwargs))


def invoice(invoice_id, subscription, amount=999, reason="subscription_cycle", metadata=None, old_shape=False, **extra):
    body = {"id": invoice_id, "object": "invoice", "status": "paid", "amount_paid": amount, "currency": "usd", "billing_reason": reason, **extra}
    if old_shape:  # Pre-2025 API versions.
        body["subscription"] = subscription
        body["subscription_details"] = {"metadata": metadata or {}}
    else:
        body["parent"] = {"type": "subscription_details", "subscription_details": {"subscription": subscription, "metadata": metadata or {}}}
    return body


def checkout(session_id, subscription, invoice_id, customer, affiliate_slug, amount=999, tag="", account_id=None):
    metadata = {"customer_user_id": str(customer["id"]), "plan_id": "home-monthly", "affiliate_slug": affiliate_slug}
    if tag:
        metadata["affiliate_tag"] = tag
    metadata["account_id"] = str(account_id or app.load_account(f"acct-{session_id}")["id"])  # Each subscription is one electric account.
    return {"id": session_id, "object": "checkout.session", "payment_status": "paid", "amount_total": amount, "currency": "usd",
            "subscription": subscription, "invoice": invoice_id, "customer": "cus_1", "metadata": metadata}


def charge(payment_intent, amount=999, refunded=0, charge_id="ch_1"):
    return {"id": charge_id, "object": "charge", "payment_intent": payment_intent, "amount": amount, "amount_refunded": refunded}


def dispute(payment_intent, status, amount=999, dispute_id="dp_1", charge_id="ch_1"):
    return {"id": dispute_id, "object": "dispute", "payment_intent": payment_intent, "charge": charge_id, "amount": amount, "status": status}


def invoice_payment(invoice_id, payment_intent):
    return {"id": f"inpay_{invoice_id}", "object": "invoice_payment", "invoice": invoice_id, "status": "paid",
            "payment": {"type": "payment_intent", "payment_intent": payment_intent}}


def commissions(affiliate_id=None):
    with app.get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM affiliate_commissions ORDER BY id").fetchall()
    return [dict(row) for row in rows if affiliate_id is None or row["affiliate_id"] == affiliate_id]


def adjustments():
    with app.get_db_connection() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM affiliate_adjustments ORDER BY id").fetchall()]


def setup_first_payment(slug="pat", email="pat@example.com", sub="sub_1", inv="in_1", session="cs_1", buyer_email="buyer@example.com", tag=""):
    partner = app.get_affiliate_by_slug(slug) or app.create_affiliate_account("Pat Partner", email, slug, "10")
    buyer = app.get_customer_user_by_email(buyer_email) or app.create_customer_user(buyer_email, "Buyer")
    send("checkout.session.completed", checkout(session, sub, inv, buyer, slug, tag=tag))
    return partner, buyer


# --- first payment and renewals -------------------------------------------------------------

def test_first_payment_is_credited_once_whichever_event_arrives_first(env):
    partner, buyer = setup_first_payment()
    metadata = {"customer_user_id": str(buyer["id"]), "affiliate_slug": "pat"}
    send("invoice.paid", invoice("in_1", "sub_1", reason="subscription_create", metadata=metadata))
    send("invoice.payment_succeeded", invoice("in_1", "sub_1", reason="subscription_create", metadata=metadata))
    assert [(c["commission_amount"], c["stripe_invoice_id"], c["billing_reason"]) for c in commissions()] == [(100, "in_1", "subscription_create")]

    # The other order: the invoice event beats checkout completion.
    other = app.create_customer_user("second@example.com", "Second")
    meta2 = {"customer_user_id": str(other["id"]), "affiliate_slug": "pat", "affiliate_tag": "flyer"}
    send("invoice.paid", invoice("in_2", "sub_2", reason="subscription_create", metadata=meta2))
    send("checkout.session.completed", checkout("cs_2", "sub_2", "in_2", other, "pat", tag="flyer"))
    rows = commissions()
    assert len(rows) == 2 and rows[1]["stripe_invoice_id"] == "in_2" and rows[1]["source_tag"] == "flyer"


def test_checkout_without_an_invoice_id_is_matched_by_subscription(env):
    partner = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat", "10")
    buyer = app.create_customer_user("buyer@example.com", "Buyer")
    session = checkout("cs_1", "sub_1", None, buyer, "pat")
    send("checkout.session.completed", session)
    send("invoice.paid", invoice("in_1", "sub_1", reason="subscription_create", metadata={"affiliate_slug": "pat"}))
    assert [(c["stripe_invoice_id"], c["commission_amount"]) for c in commissions()] == [("in_1", 100)]


@pytest.mark.parametrize("old_shape", [False, True])
def test_every_renewal_earns_at_the_rate_in_force_when_it_is_paid(env, old_shape):
    partner, buyer = setup_first_payment(tag="podcast")
    send("invoice.paid", invoice("in_2", "sub_1", old_shape=old_shape))
    app.update_affiliate_rate(partner["id"], "15")
    send("invoice.paid", invoice("in_3", "sub_1", old_shape=old_shape))
    send("invoice.paid", invoice("in_3", "sub_1", old_shape=old_shape))  # A redelivery under a new event id.

    rows = commissions()
    assert [(c["stripe_invoice_id"], c["commission_percent"], c["commission_amount"]) for c in rows] == [("in_1", 10, 100), ("in_2", 10, 100), ("in_3", 15, 150)]
    assert {c["source_tag"] for c in rows} == {"podcast"} and {c["customer_user_id"] for c in rows} == {buyer["id"]}
    board = app.affiliate_dashboard(partner["id"])
    assert board["referred_customers"] == 1 and board["totals"]["USD"]["pending"] == 350
    assert [item["kind"] for item in board["commissions"]] == ["Renewal", "Renewal", "First payment"]


def test_each_subscription_follows_its_own_partner_even_for_one_customer(env):
    pat, buyer = setup_first_payment(slug="pat", sub="sub_1", inv="in_1", session="cs_1")
    sam = app.create_affiliate_account("Sam Sharer", "sam@example.com", "sam", "20")
    send("checkout.session.completed", checkout("cs_2", "sub_2", "in_2", buyer, "sam"))   # Second electric account, another partner.
    send("checkout.session.completed", checkout("cs_3", "sub_3", "in_3", buyer, ""))  # Third, no referral.

    for n, sub in enumerate(("sub_1", "sub_2", "sub_3"), start=10):
        send("invoice.paid", invoice(f"in_{n}", sub))

    assert [(c["stripe_subscription_id"], c["commission_amount"]) for c in commissions(pat["id"])] == [("sub_1", 100), ("sub_1", 100)]
    assert [(c["stripe_subscription_id"], c["commission_amount"]) for c in commissions(sam["id"])] == [("sub_2", 200), ("sub_2", 200)]
    assert len(commissions()) == 4  # The unreferred subscription earns nobody anything.


def test_paused_ended_zero_dollar_self_referral_and_renamed_links(env):
    partner, buyer = setup_first_payment()
    app.set_affiliate_partner_status(partner["id"], "pause")
    send("invoice.paid", invoice("in_2", "sub_1"))                      # Paused: nothing.
    app.set_affiliate_partner_status(partner["id"], "resume")
    send("invoice.paid", invoice("in_3", "sub_1", amount=0))            # $0 invoice: nothing.
    app.rename_affiliate_slug(partner["id"], "patricia")
    send("invoice.paid", invoice("in_4", "sub_1"))                      # Renamed link: still Pat's.
    app.set_affiliate_partner_status(partner["id"], "end")
    send("invoice.paid", invoice("in_5", "sub_1"))                      # Ended: nothing.
    assert [c["stripe_invoice_id"] for c in commissions()] == ["in_1", "in_4"]

    me = app.create_customer_user("pat+home@example.com", "Pat")        # The partner's own mailbox.
    app.set_affiliate_partner_status(partner["id"], "resume")
    send("checkout.session.completed", checkout("cs_9", "sub_9", "in_9", me, "patricia"))
    send("invoice.paid", invoice("in_10", "sub_9", metadata={"customer_user_id": str(me["id"]), "affiliate_slug": "patricia"}))
    assert [c["stripe_invoice_id"] for c in commissions()] == ["in_1", "in_4"]


def test_rounding_is_half_up_in_cents_and_base_excludes_tax_by_default(env, monkeypatch):
    assert affiliate_payments.commission_for(999, 10) == 100      # 99.9 -> 100
    assert affiliate_payments.commission_for(1005, 10) == 101     # 100.5 -> 101 (not banker's rounding)
    assert affiliate_payments.commission_for(1004, 12.5) == 126   # 125.5 -> 126
    assert affiliate_payments.proportional(100, 333, 999) == 33 and affiliate_payments.proportional(100, 5000, 999) == 100
    partner, buyer = setup_first_payment()
    send("invoice.paid", invoice("in_2", "sub_1", amount=1070, total_taxes=[{"amount": 70}]))   # Tax is left out by default.
    assert commissions()[-1]["gross_amount"] == 1000 and commissions()[-1]["commission_amount"] == 100
    send("invoice.paid", invoice("in_3", "sub_1", amount=999))                                   # No tax charged: no difference.
    assert commissions()[-1]["gross_amount"] == 999
    taxed = app.create_customer_user("taxed@example.com", "Taxed")                            # First payment via checkout, with tax.
    send("checkout.session.completed", {**checkout("cs_5", "sub_5", "in_5", taxed, "pat", amount=1070), "total_details": {"amount_tax": 70}})
    assert commissions()[-1]["gross_amount"] == 1000
    monkeypatch.setenv("POWER_AFFILIATE_COMMISSION_BASE", "paid")
    send("invoice.paid", invoice("in_4", "sub_1", amount=1070, total_taxes=[{"amount": 70}]))
    assert commissions()[-1]["gross_amount"] == 1070 and commissions()[-1]["commission_amount"] == 107


# --- refunds --------------------------------------------------------------------------------

def test_full_refund_reverses_and_replays_change_nothing(env):
    partner, _ = setup_first_payment()
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    refund = charge("pi_1", refunded=999)
    send("charge.refunded", refund, created=1_900_000_000)
    send("charge.refunded", refund, created=1_900_000_000)   # Stripe retry with a new event id.

    row = commissions()[0]
    assert (row["status"], row["refund_reversed"], row["stripe_payment_intent_id"], row["stripe_charge_id"]) == ("reversed", 100, "pi_1", "ch_1")
    assert [(a["kind"], a["amount"], a["after_payout"]) for a in adjustments()] == [("refund", -100, 0)]
    totals = app.affiliate_dashboard(partner["id"])["totals"]["USD"]
    assert totals["pending"] == 0 and totals["reversed"] == 100


def test_partial_refunds_add_up_and_late_older_events_are_ignored(env):
    setup_first_payment()
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    send("charge.refunded", charge("pi_1", refunded=300), created=100)
    assert (commissions()[0]["status"], commissions()[0]["refund_reversed"]) == ("pending", 30)
    send("charge.refunded", charge("pi_1", refunded=600), created=200)
    send("charge.refunded", charge("pi_1", refunded=300), created=100, event_id="evt_late_copy")  # Older state arriving late.
    assert commissions()[0]["refund_reversed"] == 60
    send("charge.refunded", charge("pi_1", refunded=999), created=300)
    assert (commissions()[0]["status"], commissions()[0]["refund_reversed"]) == ("reversed", 100)
    assert [a["amount"] for a in adjustments()] == [-30, -30, -40] and sum(a["amount"] for a in adjustments()) == -100


@pytest.mark.parametrize("order", [("refund", "link", "invoice"), ("refund", "invoice", "link"), ("link", "refund", "invoice"), ("invoice", "refund", "link")])
def test_refund_arriving_before_the_commission_or_its_payment_link_still_lands(env, order):
    partner = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat", "10")
    steps = {
        "refund": lambda: send("charge.refunded", charge("pi_7", refunded=999)),
        "link": lambda: send("invoice_payment.paid", invoice_payment("in_7", "pi_7")),
        "invoice": lambda: send("invoice.paid", invoice("in_7", "sub_7", reason="subscription_create", metadata={"affiliate_slug": "pat"})),
    }
    for step in order:
        steps[step]()
    assert [(c["status"], c["refund_reversed"]) for c in commissions()] == [("reversed", 100)]
    assert sum(a["amount"] for a in adjustments()) == -100


def test_refund_of_another_payment_touches_nothing(env):
    setup_first_payment()
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    send("charge.refunded", charge("pi_other", refunded=999))
    assert (commissions()[0]["status"], commissions()[0]["refund_reversed"]) == ("pending", 0)


# --- disputes -------------------------------------------------------------------------------

def test_dispute_holds_the_commission_and_a_win_gives_it_back(env):
    setup_first_payment()
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    send("charge.dispute.created", dispute("pi_1", "needs_response"), created=100)
    assert (commissions()[0]["status"], commissions()[0]["dispute_reversed"]) == ("reversed", 100)
    send("charge.dispute.closed", dispute("pi_1", "won"), created=200)
    send("charge.dispute.updated", dispute("pi_1", "under_review"), created=150, event_id="evt_stale")  # Late, older.
    assert (commissions()[0]["status"], commissions()[0]["dispute_reversed"]) == ("pending", 0)
    assert [(a["kind"], a["amount"]) for a in adjustments()] == [("dispute", -100), ("dispute_won", 100)]


def test_lost_dispute_stays_reversed_and_refund_plus_dispute_never_exceed_the_credit(env):
    setup_first_payment()
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    send("charge.refunded", charge("pi_1", refunded=600), created=100)
    send("charge.dispute.created", dispute("pi_1", "needs_response", amount=999), created=110)
    row = commissions()[0]
    assert (row["refund_reversed"], row["dispute_reversed"], row["status"]) == (60, 40, "reversed")
    send("charge.dispute.closed", dispute("pi_1", "lost", amount=999), created=120)
    send("charge.refunded", charge("pi_1", refunded=999), created=130)
    row = commissions()[0]
    assert row["refund_reversed"] + row["dispute_reversed"] == 100 and row["status"] == "reversed"
    assert sum(a["amount"] for a in adjustments()) == -100


def test_take_back_after_payout_keeps_paid_history_and_is_marked(env):
    partner, _ = setup_first_payment()
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_commissions SET status = 'paid'")
        conn.commit()
    send("charge.refunded", charge("pi_1", refunded=999))
    row = commissions()[0]
    assert (row["status"], row["commission_amount"], row["refund_reversed"]) == ("paid", 100, 100)  # Paid history is not rewritten.
    assert [(a["kind"], a["amount"], a["after_payout"]) for a in adjustments()] == [("refund", -100, 1)]


# --- webhook plumbing -----------------------------------------------------------------------

def test_same_event_id_is_applied_once_and_other_partners_are_untouched(env):
    pat, _ = setup_first_payment()
    sam = app.create_affiliate_account("Sam Sharer", "sam@example.com", "sam", "10")
    other = app.create_customer_user("other@example.com", "Other")
    send("checkout.session.completed", checkout("cs_2", "sub_2", "in_2", other, "sam"))
    renewal = event("invoice.paid", invoice("in_3", "sub_1"))
    assert app.process_stripe_event(renewal) == "processed"
    assert app.process_stripe_event(renewal) == "duplicate"
    send("invoice_payment.paid", invoice_payment("in_3", "pi_3"))
    send("charge.refunded", charge("pi_3", refunded=999))
    assert [c["status"] for c in commissions(pat["id"])] == ["pending", "reversed"]
    assert [c["status"] for c in commissions(sam["id"])] == ["pending"]


def test_statement_uses_amounts_after_refunds(env):
    partner, _ = setup_first_payment()
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    send("charge.refunded", charge("pi_1", refunded=500))
    month = commissions()[0]["created_at"][:7]
    statement = app.affiliate_statement(partner["id"], month)
    assert statement["earned"] == 50 and statement["pending"] == 50


def test_wording_changes_only_when_recurring_is_switched_on(env, monkeypatch):
    client = app.web_app.test_client()
    before = client.get("/affiliate", base_url="https://homeenergywatch.com").get_data(as_text=True)
    assert "qualifying initial payments" in before and "including renewals" not in before
    monkeypatch.setenv("POWER_AFFILIATE_RECURRING_ACTIVE", "1")
    after = client.get("/affiliate", base_url="https://homeenergywatch.com").get_data(as_text=True)
    assert "including renewals" in after and "qualifying initial payments" not in after
    assert "Bank payout setup is not available yet." in after


def set_status(status):
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_commissions SET status = ?", (status,))
        conn.commit()


@pytest.mark.parametrize("status", ["pending", "approved"])
def test_dashboard_subtracts_a_partial_take_back_exactly_once(env, status):
    """Regression: the row was reduced and then the total reduced it a second time (1000 less 200 showed 600)."""
    partner = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat", "10")
    buyer = app.create_customer_user("buyer@example.com", "Buyer")
    send("checkout.session.completed", checkout("cs_1", "sub_1", "in_1", buyer, "pat", amount=10000))   # Commission: 1000.
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    set_status(status)
    send("charge.refunded", charge("pi_1", amount=10000, refunded=1000), created=100)                    # 10% refunded: 100 back.
    send("charge.dispute.created", dispute("pi_1", "needs_response", amount=1000), created=110)          # 10% disputed: 100 back.

    board = app.affiliate_dashboard(partner["id"])
    row = board["commissions"][0]
    assert (row["credited_amount"], row["taken_back"], row["commission_amount"]) == (1000, 200, 800)
    totals = board["totals"]["USD"]
    assert totals[status] == 800 and totals["reversed"] == 200
    assert sum(totals.values()) == 1000                      # Every credited cent is in exactly one total.
    assert (row["taken_back_before_payout"], row["taken_back_after_payout"]) == (200, 0)


def test_dashboard_totals_for_paid_commissions_with_take_backs_before_and_after_payout(env):
    partner = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat", "10")
    buyer = app.create_customer_user("buyer@example.com", "Buyer")
    send("checkout.session.completed", checkout("cs_1", "sub_1", "in_1", buyer, "pat", amount=10000))
    send("invoice_payment.paid", invoice_payment("in_1", "pi_1"))
    send("charge.refunded", charge("pi_1", amount=10000, refunded=2000), created=100)    # 200 back before any payout.
    set_status("paid")                                                                    # Paid out at 800.
    send("charge.refunded", charge("pi_1", amount=10000, refunded=5000), created=200)    # 300 more back after payout.

    board = app.affiliate_dashboard(partner["id"])
    row = board["commissions"][0]
    assert row["commission_amount"] == 800                                               # The row shows what was paid.
    assert (row["taken_back_before_payout"], row["taken_back_after_payout"], row["taken_back"]) == (200, 300, 500)
    totals = board["totals"]["USD"]
    assert (totals["paid"], totals["reversed"], totals["pending"], totals["approved"]) == (800, 500, 0, 0)

    page_amounts = app.affiliate_dashboard(partner["id"])                                # Calling it again changes nothing.
    assert page_amounts["totals"] == board["totals"]
