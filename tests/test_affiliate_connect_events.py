"""Events about partners' own Stripe accounts, and transfers that Stripe reversed."""
from types import SimpleNamespace

import pytest

import affiliate_payouts
import app
from test_affiliate_payouts import API, FakeStripe, earn, ready_partner
from test_affiliate_portal import admin_client, set_up_portal
from test_app import configure_tmp_paths, sign_in

SECRET = "whsec_connect_test"
GOOD = {"Stripe-Signature": "good"}
EVENT = {}


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    monkeypatch.setenv("STRIPE_CONNECT_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    fake = FakeStripe()

    def construct_event(payload, signature, secret):
        if signature != "good" or secret != SECRET:
            raise ValueError("bad signature")
        return dict(EVENT)

    fake.Webhook = SimpleNamespace(construct_event=construct_event)
    monkeypatch.setattr(app, "stripe", fake)
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    EVENT.clear()
    yield fake
    app.EMAIL_OUTBOX.clear()


def deliver(event_type, obj, account="acct_pat", event_id="evt_c1", created=1000, headers=GOOD):
    EVENT.clear()
    EVENT.update({"id": event_id, "type": event_type, "account": account, "created": created, "data": {"object": obj}})
    return app.web_app.test_client().post("/stripe/connect-webhook", data=b"{}", headers=headers)


def bank_payout(status="paid", amount=3000, payout_id="po_1", **extra):
    return {"id": payout_id, "object": "payout", "amount": amount, "currency": "usd", "status": status, "arrival_date": 1767225600, **extra}


def sent_payout(env, partner, cents=3000):
    earn(partner, cents, days_ago=45)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)
    return affiliate_payouts.send_payout(API, payout["id"], 1)


def test_endpoint_needs_its_own_secret_and_a_valid_signature(env, monkeypatch):
    ready_partner(env)
    assert deliver("payout.paid", bank_payout(), headers={"Stripe-Signature": "forged"}).status_code == 400
    monkeypatch.delenv("STRIPE_CONNECT_WEBHOOK_SECRET")
    assert deliver("payout.paid", bank_payout()).status_code == 400
    monkeypatch.setenv("STRIPE_CONNECT_WEBHOOK_SECRET", "")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)          # The platform endpoint's secret is not accepted here.
    assert deliver("payout.paid", bank_payout()).status_code == 400
    assert affiliate_payouts.bank_payouts(API, 1) == []


def test_setup_status_follows_stripe_for_our_accounts_only(env):
    partner = ready_partner(env)
    blocked = {"id": "acct_pat", "details_submitted": True, "capabilities": {"transfers": "inactive"}, "payouts_enabled": False,
               "requirements": {"currently_due": ["external_account"], "disabled_reason": "requirements.past_due"}}

    assert deliver("account.updated", blocked).get_json()["status"] == "handled"

    account = affiliate_payouts.connect_account(API, partner["id"])
    assert not affiliate_payouts.connect_ready(account) and account["requirements_due"] == 1 and account["disabled_reason"] == "requirements.past_due"
    # An account we did not create, and an event whose object is a different account, change nothing.
    assert deliver("account.updated", {"id": "acct_stranger", "details_submitted": True}, account="acct_stranger", event_id="evt_c2").get_json()["status"] == "ignored"
    assert deliver("account.updated", {"id": "acct_other", "details_submitted": False}, event_id="evt_c3").get_json()["status"] == "ignored"
    assert affiliate_payouts.connect_account(API, partner["id"])["details_submitted"] == 1


def test_bank_payouts_are_recorded_in_order_and_once(env):
    partner = ready_partner(env)

    assert deliver("payout.created", bank_payout("in_transit"), event_id="evt_1", created=1000).get_json()["status"] == "handled"
    assert deliver("payout.paid", bank_payout("paid"), event_id="evt_2", created=2000).get_json()["status"] == "handled"
    assert deliver("payout.updated", bank_payout("in_transit"), event_id="evt_0", created=1500).get_json()["status"] == "stale"   # Arrived late.
    assert deliver("payout.paid", bank_payout("paid"), event_id="evt_2", created=2000).get_json()["status"] == "duplicate"

    rows = affiliate_payouts.bank_payouts(API, partner["id"])
    assert [(row["stripe_payout_id"], row["status"], row["amount"], row["status_label"]) for row in rows] == [("po_1", "paid", 3000, "Paid to the bank")]
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM audit_events WHERE action = 'affiliate.connect_webhook_processed'").fetchone()["n"] == 2


def test_partner_and_admin_see_bank_payouts_and_failures(env):
    partner = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat", "10", status="pending")
    admin = admin_client()
    admin.post(f"/admin/affiliates/{partner['id']}/approve")
    with app.get_db_connection() as conn:
        conn.execute("INSERT INTO affiliate_connect_accounts (affiliate_id, livemode, stripe_account_id, details_submitted, transfers_active, payouts_enabled, created_at, updated_at) VALUES (?, 0, 'acct_pat', 1, 1, 1, 'now', 'now')", (partner["id"],))
        conn.commit()
    other = ready_partner(env, "Sam Sharer", "sam@example.com", "sam")
    portal = app.web_app.test_client()
    set_up_portal(portal, "pat.partner")
    deliver("payout.failed", bank_payout("failed", failure_code="account_closed", failure_message="The bank account has been closed."), event_id="evt_1")
    deliver("payout.paid", bank_payout("paid", amount=9900, payout_id="po_sam"), account="acct_sam", event_id="evt_2")

    page = portal.get("/affiliates/payouts", base_url="http://localhost").get_data(as_text=True)
    assert "From Stripe to your bank" in page and "The bank account has been closed." in page and "$30.00" in page
    assert "$99.00" not in page                                   # Another partner's payment is never shown.
    detail = admin.get(f"/admin/affiliates/{partner['id']}").get_data(as_text=True)
    assert "payments to their bank" in detail and "The bank did not accept it" in detail
    assert len(affiliate_payouts.bank_payouts(API, other["id"])) == 1


def test_disconnected_account_is_no_longer_ready(env):
    partner = ready_partner(env)
    deliver("account.application.deauthorized", {"id": "ca_app", "object": "application"})
    account = affiliate_payouts.connect_account(API, partner["id"])
    assert not affiliate_payouts.connect_ready(account) and account["disabled_reason"] == "disconnected"


def test_this_endpoint_never_touches_the_payout_ledger(env):
    partner = ready_partner(env)
    payout = sent_payout(env, partner)
    forged = {"id": payout["stripe_transfer_id"], "amount": 3000, "amount_reversed": 3000, "reversals": {"data": [{"id": "trr_x", "amount": 3000}]}}

    assert deliver("transfer.reversed", forged).get_json()["status"] == "ignored"
    assert affiliate_payouts.get_payout(API, payout["id"])["reversed_amount"] == 0


# --- transfers Stripe reversed (platform events) ---------------------------------------------

def reversed_transfer(payout, total, *parts):
    return {"id": payout["stripe_transfer_id"], "amount": payout["amount"], "amount_reversed": total,
            "reversals": {"data": [{"id": reversal_id, "amount": amount} for reversal_id, amount in parts]}}


def test_a_reversal_is_recorded_but_changes_nothing_owed_until_the_owner_decides(env):
    partner = ready_partner(env)
    payout = sent_payout(env, partner)
    before = affiliate_payouts.balance(API, partner["id"])

    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1000, ("trr_1", 1000)))
    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1000, ("trr_1", 1000)))   # Delivered twice.

    after = affiliate_payouts.balance(API, partner["id"])
    assert (before["sent"], after["sent"]) == (3000, 2000)        # "Sent" reflects what the partner actually has.
    assert after["payable"] == before["payable"] == 0             # Nothing is owed again by itself.
    listed = affiliate_payouts.list_payouts(API, partner["id"])[0]
    assert listed["reversed_amount"] == 1000 and [(r["stripe_reversal_id"], r["amount"], r["decision"]) for r in listed["reversals"]] == [("trr_1", 1000, None)]
    # A transfer this app did not make is ignored.
    assert affiliate_payouts.note_transfer_reversed(API, {"id": "tr_unknown", "amount_reversed": 500}) == 0


def test_owner_can_make_the_money_owed_again_exactly_once(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_MIN_PAYOUT_CENTS", "500")
    partner = ready_partner(env)
    payout = sent_payout(env, partner)
    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 3000, ("trr_1", 1000), ("trr_2", 2000)))

    decided = affiliate_payouts.decide_reversal(API, "trr_1", 1, "payable_again")
    with pytest.raises(ValueError, match="already decided"):
        affiliate_payouts.decide_reversal(API, "trr_1", 1, "payable_again")
    with pytest.raises(ValueError, match="already decided"):
        affiliate_payouts.decide_reversal(API, "trr_1", 1, "kept")
    affiliate_payouts.decide_reversal(API, "trr_2", 1, "kept")

    balance = affiliate_payouts.balance(API, partner["id"])
    assert decided["decision"] == "payable_again" and decided["adjustment_id"]
    assert (balance["carried"], balance["payable"], balance["sent"]) == (1000, 1000, 0)
    again = affiliate_payouts.send_payout(API, affiliate_payouts.approve_payout(API, partner["id"], 1)["id"], 1)
    assert (again["status"], again["amount"]) == ("sent", 1000) and env.transfers[-1]["amount"] == 1000
    assert affiliate_payouts.balance(API, partner["id"])["payable"] == 0


def test_stripe_total_without_a_list_is_still_recorded(env):
    partner = ready_partner(env)
    payout = sent_payout(env, partner)

    affiliate_payouts.handle_event(API, "transfer.reversed", {"id": payout["stripe_transfer_id"], "amount": 3000, "amount_reversed": 1200})
    affiliate_payouts.handle_event(API, "transfer.reversed", {"id": payout["stripe_transfer_id"], "amount": 3000, "amount_reversed": 1200})

    reversals = affiliate_payouts.list_payouts(API, partner["id"])[0]["reversals"]
    assert [row["amount"] for row in reversals] == [1200] and ledger(payout) and affiliate_payouts.get_payout(API, payout["id"])["reversed_amount"] == 1200


def ledger(payout):
    """Every reversal row for a payout, plus the checks that must always hold."""
    with app.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute("SELECT * FROM affiliate_transfer_reversals WHERE payout_id = ? ORDER BY stripe_reversal_id", (payout["id"],))]
        credited = conn.execute("SELECT COALESCE(SUM(amount), 0) AS total FROM affiliate_adjustments WHERE kind = 'transfer_reversed'").fetchone()["total"]
    current = affiliate_payouts.get_payout(API, payout["id"])
    assert sum(row["amount"] for row in rows) == current["reversed_amount"] <= current["amount"]
    assert credited <= current["reversed_amount"]
    return {row["stripe_reversal_id"]: (row["amount"], row["decision"]) for row in rows}


def total_only(payout, total):
    return {"id": payout["stripe_transfer_id"], "amount": payout["amount"], "amount_reversed": total}


def test_details_arriving_after_a_total_replace_it_instead_of_adding(env):
    partner = ready_partner(env)
    payout = sent_payout(env, partner)

    affiliate_payouts.handle_event(API, "transfer.reversed", total_only(payout, 1000))
    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1000, ("trr_1", 1000)))

    rows = ledger(payout)
    assert rows["trr_1"] == (1000, None) and sum(amount for amount, _ in rows.values()) == 1000
    shown = affiliate_payouts.list_payouts(API, partner["id"])[0]["reversals"]
    assert [(row["stripe_reversal_id"], row["amount"]) for row in shown] == [("trr_1", 1000)]      # One thing to decide, not two.
    affiliate_payouts.decide_reversal(API, "trr_1", 1, "payable_again")
    with pytest.raises(ValueError, match="already decided"):                                         # The emptied total row cannot be decided.
        affiliate_payouts.decide_reversal(API, f"{payout['stripe_transfer_id']}:not-itemised:1", 1, "payable_again")
    assert affiliate_payouts.balance(API, partner["id"])["payable"] == 1000 and ledger(payout)


def test_a_decision_made_before_the_details_arrive_is_not_repeated(env):
    partner = ready_partner(env)
    payout = sent_payout(env, partner)
    affiliate_payouts.handle_event(API, "transfer.reversed", total_only(payout, 1000))
    affiliate_payouts.decide_reversal(API, f"{payout['stripe_transfer_id']}:not-itemised:1", 1, "payable_again")

    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1000, ("trr_1", 1000)))

    rows = ledger(payout)
    assert rows["trr_1"] == (0, None)                                 # Already covered by the earlier decision.
    with pytest.raises(ValueError, match="already decided"):
        affiliate_payouts.decide_reversal(API, "trr_1", 1, "payable_again")
    assert affiliate_payouts.balance(API, partner["id"])["payable"] == 1000
    assert [row["stripe_reversal_id"] for row in affiliate_payouts.list_payouts(API, partner["id"])[0]["reversals"]] == [f"{payout['stripe_transfer_id']}:not-itemised:1"]

    # A later, genuine second reversal is still seen and can be decided, for its own amount only.
    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1800, ("trr_1", 1000), ("trr_2", 800)))
    rows = ledger(payout)
    assert sorted(amount for amount, decision in rows.values() if decision is None and amount) == [800]
    undecided = next(key for key, (amount, decision) in rows.items() if decision is None and amount)
    affiliate_payouts.decide_reversal(API, undecided, 1, "payable_again")
    assert affiliate_payouts.balance(API, partner["id"])["payable"] == 1800 and ledger(payout)


def test_partial_lists_and_out_of_order_events_keep_the_ledger_at_stripes_total(env):
    partner = ready_partner(env)
    payout = sent_payout(env, partner)

    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1500, ("trr_2", 500)))       # Stripe listed only one of two.
    rows = ledger(payout)
    assert rows["trr_2"] == (500, None) and sorted(amount for amount, _ in rows.values()) == [500, 1000]
    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1000, ("trr_1", 1000)))      # An older event, arriving late.
    rows = ledger(payout)
    assert rows["trr_1"] == (1000, None) and rows["trr_2"] == (500, None) and sum(amount for amount, _ in rows.values()) == 1500
    affiliate_payouts.handle_event(API, "transfer.reversed", total_only(payout, 700))                                # Older still: changes nothing.
    assert sum(amount for amount, _ in ledger(payout).values()) == 1500
    # Stripe can never be credited with reversing more than the transfer itself.
    affiliate_payouts.handle_event(API, "transfer.reversed", total_only(payout, 999999))
    assert affiliate_payouts.get_payout(API, payout["id"])["reversed_amount"] == 3000 and ledger(payout)


def test_events_arriving_together_and_a_decision_in_between_never_over_credit(env):
    import threading
    partner = ready_partner(env)
    payout = sent_payout(env, partner)
    events = [total_only(payout, 1000), reversed_transfer(payout, 1000, ("trr_1", 1000)), reversed_transfer(payout, 1000, ("trr_1", 1000)), total_only(payout, 1000)]
    barrier = threading.Barrier(len(events) + 2)
    errors = []

    def deliver_event(event):
        barrier.wait()
        try:
            affiliate_payouts.handle_event(API, "transfer.reversed", event)
        except Exception as exc:
            errors.append(exc)

    def decide_everything():
        barrier.wait()
        for _ in range(20):
            for key in (f"{payout['stripe_transfer_id']}:not-itemised:1", "trr_1"):
                try:
                    affiliate_payouts.decide_reversal(API, key, 1, "payable_again")
                except ValueError:
                    pass

    threads = [threading.Thread(target=deliver_event, args=(event,)) for event in events] + [threading.Thread(target=decide_everything) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join(30) for thread in threads]
    for key in (f"{payout['stripe_transfer_id']}:not-itemised:1", "trr_1"):      # Whatever is still open, decide it now.
        try:
            affiliate_payouts.decide_reversal(API, key, 1, "payable_again")
        except ValueError:
            pass

    assert errors == []
    ledger(payout)
    assert affiliate_payouts.balance(API, partner["id"])["payable"] == 1000      # Exactly the amount Stripe reversed, once.


@pytest.mark.parametrize("seed", range(25))
def test_any_order_of_events_and_decisions_credits_exactly_what_stripe_reversed(env, seed):
    """Random histories: snapshots of the same transfer delivered in any order, with or without the
    itemised list, repeated, and with the Owner deciding at random moments in between."""
    import random
    rng = random.Random(seed)
    partner = ready_partner(env)
    payout = sent_payout(env, partner)
    amounts = [rng.choice([100, 250, 400, 700]) for _ in range(rng.randint(1, 4))]
    while sum(amounts) > payout["amount"]:
        amounts.pop()
    real = [(f"trr_{index}", amount) for index, amount in enumerate(amounts, 1)]
    snapshots = []
    for count in range(1, len(real) + 1):                    # What Stripe would say after each reversal.
        so_far = real[:count]
        for _ in range(rng.randint(1, 3)):
            listed = rng.sample(so_far, rng.randint(0, len(so_far)))
            snapshots.append(reversed_transfer(payout, sum(amount for _, amount in so_far), *listed) if listed else total_only(payout, sum(amount for _, amount in so_far)))
    rng.shuffle(snapshots)

    def decide_some(everything=False):
        for key, (amount, decision) in ledger(payout).items():
            if decision is None and amount and (everything or rng.random() < 0.4):
                affiliate_payouts.decide_reversal(API, key, 1, "payable_again")

    seen = 0
    for snapshot in snapshots:
        affiliate_payouts.handle_event(API, "transfer.reversed", snapshot)
        seen = max(seen, snapshot["amount_reversed"])
        decide_some()
        ledger(payout)                                       # Rows add up to the reversed total at every step...
        assert affiliate_payouts.balance(API, partner["id"])["payable"] <= seen   # ...and credit never runs ahead of Stripe.
    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, sum(amounts), *real))
    decide_some(everything=True)

    assert affiliate_payouts.balance(API, partner["id"])["payable"] == sum(amounts)
    assert affiliate_payouts.get_payout(API, payout["id"])["reversed_amount"] == sum(amounts) and ledger(payout)


def test_only_the_owner_decides_a_reversal(env):
    partner = ready_partner(env)
    payout = sent_payout(env, partner)
    affiliate_payouts.handle_event(API, "transfer.reversed", reversed_transfer(payout, 1000, ("trr_1", 1000)))
    owner = app.web_app.test_client()
    sign_in(owner)
    app.invite_staff_user("admin@example.gov", "Second Admin", "Admin", 1)
    with app.get_db_connection() as conn:
        conn.execute("UPDATE staff_users SET role = 'Admin' WHERE email = 'commission@example.gov'")
        conn.commit()
    form = {"affiliate_id": partner["id"], "reversal_id": "trr_1", "decision": "payable_again"}

    refused = owner.post("/admin/affiliates/reversals/decide", data=form, follow_redirects=True)
    assert b"Only the Owner" in refused.data and affiliate_payouts.balance(API, partner["id"])["payable"] == 0
    assert app.web_app.test_client().post("/admin/affiliates/reversals/decide", data=form).status_code == 302

    with app.get_db_connection() as conn:
        conn.execute("UPDATE staff_users SET role = 'Owner' WHERE email = 'commission@example.gov'")
        conn.commit()
    page = owner.get(f"/admin/affiliates/{partner['id']}").get_data(as_text=True)
    assert "Stripe took back $10.00 of this transfer." in page and "It was a mistake: owe it again" in page
    done = owner.post("/admin/affiliates/reversals/decide", data=form, follow_redirects=True)
    assert b"owed to this partner again" in done.data and affiliate_payouts.balance(API, partner["id"])["payable"] == 1000
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM audit_events WHERE action = 'affiliate.transfer_reversal_decided'").fetchone()["n"] == 1
