"""Payout ledger and Stripe Connect setup. Stripe is faked: no test here can move money."""
import threading
from datetime import datetime, timedelta

import pytest

import app
import affiliate_payouts
from test_affiliate_portal import admin_client, approved_affiliate, set_up_portal
from test_app import configure_tmp_paths

APP = "http://localhost"


class FakeInvalidRequest(Exception):
    user_message = "No such destination."


class FakeIdempotencyConflict(Exception):
    """Stripe's 409: a request with this idempotency key is still being processed."""


class FakeStripe:
    """Records every call. Transfers honour idempotency keys and transfer groups like Stripe does.

    - A second request with a key whose first request is still running gets a conflict, not a transfer.
    - `pause` holds Transfer.create open so a test can act while the request is in flight.
    - `visible = False` models a transfer that exists but is not yet returned by a listing.
    """

    class error:
        InvalidRequestError = FakeInvalidRequest
        IdempotencyError = FakeIdempotencyConflict

    def __init__(self):
        self.accounts, self.transfers, self.calls, self.by_key = {}, [], [], {}
        self.fail_next = None        # "refuse" or "timeout" (after creating) or "timeout_before"
        self.in_flight, self.visible = set(), True
        self.pause, self.entered, self.lock = None, threading.Event(), threading.Lock()
        self.list_calls, self.list_pause_on, self.list_pause, self.list_entered = 0, None, threading.Event(), threading.Event()
        outer = self

        class Account:
            @staticmethod
            def create(**kwargs):
                outer.calls.append(("Account.create", kwargs))
                key = kwargs.get("idempotency_key")
                if key in outer.by_key:
                    return outer.by_key[key]
                account = {"id": f"acct_{len(outer.accounts) + 1}", "details_submitted": False, "payouts_enabled": False,
                           "capabilities": {"transfers": "inactive"}, "requirements": {"currently_due": ["external_account", "tos_acceptance.date"]}}
                outer.accounts[account["id"]] = account
                outer.by_key[key] = account
                return account

            @staticmethod
            def retrieve(account_id):
                outer.calls.append(("Account.retrieve", account_id))
                return outer.accounts[account_id]

        class AccountLink:
            @staticmethod
            def create(**kwargs):
                outer.calls.append(("AccountLink.create", kwargs))
                return {"url": f"https://connect.stripe.com/setup/e/{kwargs['account']}"}

        class Transfer:
            @staticmethod
            def create(**kwargs):
                outer.calls.append(("Transfer.create", kwargs))
                mode, outer.fail_next = outer.fail_next, None
                if mode == "refuse":
                    raise FakeInvalidRequest("refused")
                if mode == "timeout_before":
                    raise TimeoutError("no answer, nothing created")
                key = kwargs["idempotency_key"]
                with outer.lock:
                    if key in outer.in_flight:
                        raise FakeIdempotencyConflict("a request with this key is in progress")
                    outer.in_flight.add(key)
                try:
                    if outer.pause is not None:
                        outer.entered.set()
                        assert outer.pause.wait(10), "test never released the paused transfer"
                    with outer.lock:
                        if key not in outer.by_key:
                            transfer = {"id": f"tr_{len(outer.transfers) + 1}", "amount": kwargs["amount"], "destination": kwargs["destination"],
                                        "transfer_group": kwargs["transfer_group"], "reversed": False}
                            outer.transfers.append(transfer)
                            outer.by_key[key] = transfer
                    if mode == "timeout":
                        raise TimeoutError("no answer, but the transfer exists")
                    return outer.by_key[key]
                finally:
                    outer.in_flight.discard(key)

            @staticmethod
            def list(**kwargs):
                outer.calls.append(("Transfer.list", kwargs))
                with outer.lock:
                    outer.list_calls += 1
                    number = outer.list_calls
                # What Stripe would answer at the moment the listing was asked for...
                answer = [] if not outer.visible else [t for t in outer.transfers if t["transfer_group"] == kwargs["transfer_group"]]
                if number == outer.list_pause_on:
                    # ...delivered late, after other requests have changed things.
                    outer.list_entered.set()
                    assert outer.list_pause.wait(10), "test never released the paused listing"
                return {"data": answer}

        self.Account, self.AccountLink, self.Transfer = Account, AccountLink, Transfer

    def finish_onboarding(self, account_id, bank=True):
        self.accounts[account_id].update(details_submitted=True, payouts_enabled=bank, capabilities={"transfers": "active"}, requirements={"currently_due": []})


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    for name in ("POWER_AFFILIATE_CONNECT_ENABLED", "POWER_AFFILIATE_PAYOUTS_ENABLED", "POWER_AFFILIATE_HOLD_DAYS", "POWER_AFFILIATE_MIN_PAYOUT_CENTS"):
        monkeypatch.delenv(name, raising=False)
    fake = FakeStripe()
    monkeypatch.setattr(app, "stripe", fake)
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    yield fake


def earn(affiliate, cents, days_ago=45, event=None):
    """One commission worth `cents`, earned `days_ago` days ago."""
    buyer = app.get_customer_user_by_email("buyer@example.com") or app.create_customer_user("buyer@example.com", "Buyer")
    event = event or f"evt_{affiliate['id']}_{cents}_{days_ago}"
    commission_id = app.record_affiliate_commission(app.get_affiliate(affiliate["id"]), event, buyer["id"], cents * 10, "usd", f"pi_{event}")
    when = (datetime.now() - timedelta(days=days_ago)).isoformat(timespec="seconds")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_commissions SET created_at = ? WHERE id = ?", (when, commission_id))
        conn.commit()
    return commission_id


def refund(commission_id):
    with app.get_db_connection() as conn:
        row = conn.execute("SELECT stripe_payment_intent_id, gross_amount FROM affiliate_commissions WHERE id = ?", (commission_id,)).fetchone()
    app.process_stripe_event({"id": f"evt_refund_{commission_id}", "type": "charge.refunded", "created": 1_900_000_000,
                              "data": {"object": {"id": f"ch_{commission_id}", "payment_intent": row["stripe_payment_intent_id"],
                                                  "amount": row["gross_amount"], "amount_refunded": row["gross_amount"]}}})


def ready_partner(fake, name="Pat Partner", email="pat@example.com", slug="pat"):
    partner = app.create_affiliate_account(name, email, slug, "10")
    with app.get_db_connection() as conn:
        conn.execute("INSERT INTO affiliate_connect_accounts (affiliate_id, livemode, stripe_account_id, details_submitted, transfers_active, payouts_enabled, created_at, updated_at) VALUES (?, 0, ?, 1, 1, 1, 'now', 'now')",
                     (partner["id"], f"acct_{slug}"))
        conn.commit()
    return partner


def statuses():
    with app.get_db_connection() as conn:
        return [row["status"] for row in conn.execute("SELECT status FROM affiliate_commissions ORDER BY id").fetchall()]


API = app


# --- balances and approval -------------------------------------------------------------------

def test_hold_period_and_minimum_decide_what_is_ready(env, monkeypatch):
    partner = ready_partner(env)
    earn(partner, 2000, days_ago=45)
    earn(partner, 700, days_ago=31)
    earn(partner, 900, days_ago=5)       # Still inside the 30-day hold.

    balance = affiliate_payouts.balance(API, partner["id"])
    assert (balance["held"], balance["ready"], balance["payable"], balance["sent"]) == (900, 2700, 2700, 0)

    monkeypatch.setenv("POWER_AFFILIATE_MIN_PAYOUT_CENTS", "5000")
    with pytest.raises(ValueError, match=r"\$27.00 is ready, which is under the \$50.00 minimum"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)
    assert statuses() == ["pending", "pending", "pending"]      # A refused approval reserves nothing.

    monkeypatch.setenv("POWER_AFFILIATE_MIN_PAYOUT_CENTS", "2500")
    monkeypatch.setenv("POWER_AFFILIATE_HOLD_DAYS", "0")
    assert affiliate_payouts.balance(API, partner["id"])["ready"] == 3600


def test_approving_reserves_once_and_sends_nothing(env):
    partner = ready_partner(env)
    earn(partner, 3000)

    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)

    assert (payout["status"], payout["amount"], payout["livemode"]) == ("approved", 3000, 0)
    assert env.transfers == [] and not any(name.startswith("Transfer") for name, _ in env.calls)
    assert statuses() == ["approved"]
    with pytest.raises(ValueError, match="already has a payout in progress"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)
    balance = affiliate_payouts.balance(API, partner["id"])
    assert (balance["ready"], balance["in_payout"]) == (0, 3000)


def test_two_approvals_at_the_same_moment_reserve_the_money_once(env, monkeypatch):
    partner = ready_partner(env)
    earn(partner, 3000)
    # Remove the friendly "already in progress" check so only the reservation itself protects us.
    real = affiliate_payouts.OPEN_STATUSES
    monkeypatch.setattr(affiliate_payouts, "OPEN_STATUSES", ("never",))
    results = []

    def attempt():
        try:
            results.append(affiliate_payouts.approve_payout(API, partner["id"], 1)["amount"])
        except ValueError as exc:
            results.append(str(exc))

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    monkeypatch.setattr(affiliate_payouts, "OPEN_STATUSES", real)

    assert results.count(3000) == 1 and len(results) == 4
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n, SUM(amount) AS total FROM affiliate_payouts").fetchone()["total"] == 3000


# --- sending ---------------------------------------------------------------------------------

def test_sending_is_off_by_default_and_needs_finished_stripe_setup(env, monkeypatch):
    partner = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat", "10")
    earn(partner, 3000)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)

    with pytest.raises(ValueError, match="switched off"):
        affiliate_payouts.send_payout(API, payout["id"], 1)
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    with pytest.raises(ValueError, match="has not finished payout setup"):
        affiliate_payouts.send_payout(API, payout["id"], 1)
    assert env.transfers == [] and affiliate_payouts.get_payout(API, payout["id"])["status"] == "approved"


def test_send_transfers_exactly_once_and_marks_commissions_paid(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 2000)
    earn(partner, 1000, days_ago=40)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)

    sent = affiliate_payouts.send_payout(API, payout["id"], 7)
    with pytest.raises(ValueError, match="already sent or canceled"):
        affiliate_payouts.send_payout(API, payout["id"], 7)

    assert (sent["status"], sent["stripe_transfer_id"], sent["sent_by"], sent["destination_account"]) == ("sent", "tr_1", 7, "acct_pat")
    assert [(t["amount"], t["destination"]) for t in env.transfers] == [(3000, "acct_pat")]
    assert statuses() == ["paid", "paid"]
    with app.get_db_connection() as conn:
        items = [row["amount"] for row in conn.execute("SELECT amount FROM affiliate_payout_items ORDER BY id").fetchall()]
    assert sorted(items) == [1000, 2000]
    balance = affiliate_payouts.balance(API, partner["id"])
    assert (balance["sent"], balance["in_payout"], balance["ready"]) == (3000, 0, 0)
    with pytest.raises(ValueError, match="has not been sent can be canceled"):
        affiliate_payouts.cancel_payout(API, payout["id"])


def test_two_sends_at_the_same_moment_transfer_once(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 3000)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)
    outcomes = []

    def attempt():
        try:
            outcomes.append(affiliate_payouts.send_payout(API, payout["id"], 1)["status"])
        except ValueError as exc:
            outcomes.append(str(exc))

    threads = [threading.Thread(target=attempt) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert len(env.transfers) == 1 and env.transfers[0]["amount"] == 3000
    assert affiliate_payouts.get_payout(API, payout["id"])["status"] == "sent" and statuses() == ["paid"]
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM affiliate_payout_items").fetchone()["n"] == 1


def test_refund_after_approval_blocks_the_send_until_reapproved(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    first = earn(partner, 2000)
    earn(partner, 2600, days_ago=40)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)
    refund(first)

    with pytest.raises(ValueError, match=r"changed from \$46.00 to \$26.00 since approval"):
        affiliate_payouts.send_payout(API, payout["id"], 1)
    assert env.transfers == []

    affiliate_payouts.cancel_payout(API, payout["id"])
    fresh = affiliate_payouts.approve_payout(API, partner["id"], 1)
    assert fresh["amount"] == 2600
    assert affiliate_payouts.send_payout(API, fresh["id"], 1)["status"] == "sent"
    assert [t["amount"] for t in env.transfers] == [2600] and statuses() == ["reversed", "paid"]


def test_refused_transfer_fails_cleanly_and_can_be_retried(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 3000)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)

    env.fail_next = "refuse"
    failed = affiliate_payouts.send_payout(API, payout["id"], 1)
    assert failed["status"] == "failed" and env.transfers == [] and statuses() == ["approved"]

    assert affiliate_payouts.send_payout(API, payout["id"], 1)["status"] == "sent"
    assert len(env.transfers) == 1


def age_payout(payout_id, **delta):
    """Pretend the payout was sent to Stripe that long ago."""
    when = (datetime.now() - timedelta(**delta)).isoformat(timespec="seconds")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_payouts SET claimed_at = ? WHERE id = ?", (when, payout_id))
        conn.execute("UPDATE affiliate_payouts SET last_request_at = ? WHERE id = ? AND last_request_at IS NOT NULL", (when, payout_id))
        conn.commit()


def create_keys(fake):
    return [kwargs["idempotency_key"] for name, kwargs in fake.calls if name == "Transfer.create"]


def stuck_payout(env, monkeypatch, mode):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 3000)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)
    env.fail_next = mode
    assert affiliate_payouts.send_payout(API, payout["id"], 1)["status"] == "processing"
    return partner, payout["id"]


def assert_still_reserved(partner, payout_id):
    """Nothing may be released or re-approved while the outcome is unknown."""
    assert affiliate_payouts.get_payout(API, payout_id)["status"] == "processing" and statuses() == ["approved"]
    with pytest.raises(ValueError, match="still sending"):
        affiliate_payouts.cancel_payout(API, payout_id)
    with pytest.raises(ValueError, match="already has a payout in progress"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)
    balance = affiliate_payouts.balance(API, partner["id"])
    assert (balance["in_payout"], balance["ready"]) == (3000, 0)


def test_in_flight_transfer_cannot_be_canceled_or_paid_again(env, monkeypatch):
    """The reported defect: a second request acted while Transfer.create was still running."""
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 3000)
    payout_id = affiliate_payouts.approve_payout(API, partner["id"], 1)["id"]
    env.pause = threading.Event()
    result = {}
    first = threading.Thread(target=lambda: result.update(sent=affiliate_payouts.send_payout(API, payout_id, 1)))
    first.start()
    assert env.entered.wait(5)                                              # The first request is now inside Stripe.

    # Meanwhile, on another request: a second Send click, a status check, a cancel, a new approval, a retry.
    assert affiliate_payouts.send_payout(API, payout_id, 1)["status"] == "processing"
    assert affiliate_payouts.check_payout(API, payout_id, 1)["status"] == "processing"   # No transfer listed yet: proves nothing.
    assert_still_reserved(partner, payout_id)
    with pytest.raises(ValueError, match="may still be running"):
        affiliate_payouts.retry_payout(API, payout_id, 1)
    age_payout(payout_id, minutes=11)                                       # Even an impatient retry cannot double up:
    assert affiliate_payouts.retry_payout(API, payout_id, 1)["status"] == "processing"   # Stripe answers "in progress".
    assert_still_reserved(partner, payout_id)
    assert env.transfers == []

    env.pause.set()                                                         # The original request now succeeds.
    first.join(5)

    assert result["sent"]["status"] == "sent" and result["sent"]["stripe_transfer_id"] == "tr_1"
    assert [(t["amount"], t["destination"]) for t in env.transfers] == [(3000, "acct_pat")]
    assert statuses() == ["paid"] and len(set(create_keys(env))) == 1
    with app.get_db_connection() as conn:
        assert [row["amount"] for row in conn.execute("SELECT amount FROM affiliate_payout_items").fetchall()] == [3000]
        assert conn.execute("SELECT COUNT(*) AS n FROM affiliate_payouts").fetchone()["n"] == 1
    balance = affiliate_payouts.balance(API, partner["id"])
    assert (balance["sent"], balance["in_payout"], balance["ready"]) == (3000, 0, 0)
    with pytest.raises(ValueError, match="Nothing is ready"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)             # The same commissions cannot be paid again.


def test_timeout_after_stripe_made_the_transfer_is_found_by_checking(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout")
    assert_still_reserved(partner, payout_id)
    assert affiliate_payouts.check_payout(API, payout_id, 1)["status"] == "sent"
    assert statuses() == ["paid"] and len(env.transfers) == 1


def test_transfer_that_is_not_listed_yet_is_never_treated_as_a_failure(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout")          # The transfer exists at Stripe...
    env.visible = False                                                     # ...but listings don't show it yet.
    for _ in range(3):
        assert affiliate_payouts.check_payout(API, payout_id, 1)["status"] == "processing"
    assert_still_reserved(partner, payout_id)

    age_payout(payout_id, minutes=11)
    retried = affiliate_payouts.retry_payout(API, payout_id, 1)             # Same key: Stripe replays the first transfer.
    assert retried["status"] == "sent" and retried["stripe_transfer_id"] == "tr_1"
    assert len(env.transfers) == 1 and len(set(create_keys(env))) == 1 and statuses() == ["paid"]


def test_request_that_never_reached_stripe_is_finished_by_a_same_key_retry(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout_before")
    assert affiliate_payouts.check_payout(API, payout_id, 1)["status"] == "processing"   # Absence is not proof.
    assert_still_reserved(partner, payout_id)
    with pytest.raises(ValueError, match="may still be running"):
        affiliate_payouts.retry_payout(API, payout_id, 1)

    age_payout(payout_id, minutes=11)
    assert affiliate_payouts.retry_payout(API, payout_id, 1)["status"] == "sent"
    assert len(env.transfers) == 1 and len(set(create_keys(env))) == 1 and statuses() == ["paid"]


def test_time_alone_never_fails_a_payout_and_only_the_owner_can_confirm_not_sent(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout_before")

    age_payout(payout_id, hours=24)                                         # Past the key's safe life.
    with pytest.raises(ValueError, match="too long after the first request"):
        affiliate_payouts.retry_payout(API, payout_id, 1)
    with pytest.raises(ValueError, match="can only be confirmed 25 hours after"):
        affiliate_payouts.confirm_not_sent(API, payout_id, 1, True)
    assert_still_reserved(partner, payout_id)

    age_payout(payout_id, days=30)                                          # However old: looking never declares failure.
    for _ in range(3):
        assert affiliate_payouts.check_payout(API, payout_id, 1)["status"] == "processing"
    assert_still_reserved(partner, payout_id)
    with pytest.raises(ValueError, match="Tick the box to confirm you checked Stripe"):
        affiliate_payouts.confirm_not_sent(API, payout_id, 1, False)
    assert len(create_keys(env)) == 1                                       # No second request was made by any of this.

    resolved = affiliate_payouts.confirm_not_sent(API, payout_id, 1, True)
    assert resolved["status"] == "failed" and "Owner confirmed" in resolved["failure_message"]
    assert affiliate_payouts.send_payout(API, payout_id, 1)["status"] == "sent"
    assert len(env.transfers) == 1 and len(set(create_keys(env))) == 2      # A fresh key, only after the Owner's decision.


def test_owner_confirmation_finds_the_transfer_if_there_is_one(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout")          # Stripe did make the transfer.
    age_payout(payout_id, hours=30)
    resolved = affiliate_payouts.confirm_not_sent(API, payout_id, 1, True)  # The Owner is mistaken; Stripe's record wins.
    assert resolved["status"] == "sent" and statuses() == ["paid"] and len(env.transfers) == 1


def test_slow_check_of_an_old_attempt_cannot_fail_a_newer_send(env, monkeypatch):
    """Reported defect: two checks read the same old attempt; one resolved it, the Owner sent again, and the
    other check's late answer then marked the NEW in-flight attempt failed, so it could be canceled."""
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout_before")
    age_payout(payout_id, hours=30)
    old_attempt = affiliate_payouts.get_payout(API, payout_id)

    env.list_pause_on = env.list_calls + 1                                  # B's listing will be answered late.
    late = {}
    check_b = threading.Thread(target=lambda: late.update(b=affiliate_payouts.confirm_not_sent(API, payout_id, 1, True)))
    check_b.start()
    assert env.list_entered.wait(5)                                         # B has read the old attempt and is waiting on Stripe.

    assert affiliate_payouts.confirm_not_sent(API, payout_id, 1, True)["status"] == "failed"   # A resolves the old attempt.
    env.pause = threading.Event()                                           # The Owner sends again; that request is in flight.
    sending = {}
    send = threading.Thread(target=lambda: sending.update(result=affiliate_payouts.send_payout(API, payout_id, 1)))
    send.start()
    assert env.entered.wait(5)
    new_attempt = affiliate_payouts.get_payout(API, payout_id)
    assert (new_attempt["status"], new_attempt["attempts"]) == ("processing", old_attempt["attempts"] + 1)

    env.list_pause.set()                                                    # B's stale "no transfer" answer arrives now.
    check_b.join(5)

    after_b = affiliate_payouts.get_payout(API, payout_id)
    assert (after_b["status"], after_b["attempts"], after_b["claimed_at"]) == ("processing", new_attempt["attempts"], new_attempt["claimed_at"])
    assert late["b"]["status"] == "processing"                              # B reports the current state, not its stale conclusion.
    assert_still_reserved(partner, payout_id)                               # No cancel, no new payout, while the new send is in flight.

    env.pause.set()
    send.join(5)
    assert sending["result"]["status"] == "sent" and [t["amount"] for t in env.transfers] == [3000]
    assert statuses() == ["paid"]
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM affiliate_payout_items").fetchone()["n"] == 1


def test_late_answers_about_an_older_attempt_change_nothing(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout_before")
    age_payout(payout_id, hours=30)
    old_attempt = affiliate_payouts.get_payout(API, payout_id)
    affiliate_payouts.confirm_not_sent(API, payout_id, 1, True)
    env.fail_next = "timeout_before"
    assert affiliate_payouts.send_payout(API, payout_id, 1)["status"] == "processing"   # The newer attempt, outcome unknown.
    current = affiliate_payouts.get_payout(API, payout_id)

    # A refusal, a "not sent" and a note that all describe the OLD attempt arrive late.
    env.fail_next = "refuse"
    calls_before = len(create_keys(env))
    for stale_result in (
        affiliate_payouts._request_transfer(API, old_attempt, 1),
        affiliate_payouts._mark_not_sent(API, old_attempt, "late refusal of the old request"),
        affiliate_payouts._note(API, old_attempt, "late note"),
    ):
        assert (stale_result["status"], stale_result["attempts"], stale_result["claimed_at"]) == ("processing", current["attempts"], current["claimed_at"])
    assert len(create_keys(env)) == calls_before                            # The stale request was not even sent.
    env.fail_next = None
    assert_still_reserved(partner, payout_id)

    age_payout(payout_id, minutes=11)
    assert affiliate_payouts.retry_payout(API, payout_id, 1)["status"] == "sent"
    assert len(env.transfers) == 1 and statuses() == ["paid"]


def test_failed_payout_is_not_released_while_another_request_for_it_is_still_running(env, monkeypatch):
    """A retry is in flight when a refusal for the same attempt lands. 'Failed' must not free the money yet."""
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout_before")
    age_payout(payout_id, minutes=11)
    env.pause = threading.Event()
    outcome = {}
    retry = threading.Thread(target=lambda: outcome.update(result=affiliate_payouts.retry_payout(API, payout_id, 1)))
    retry.start()
    assert env.entered.wait(5)                                              # The retry is now inside Stripe.

    attempt = affiliate_payouts.get_payout(API, payout_id)
    failed = affiliate_payouts._mark_not_sent(API, attempt, "Stripe refused the first request")   # The first request's late refusal.
    assert failed["status"] == "failed"
    for action in (lambda: affiliate_payouts.cancel_payout(API, payout_id), lambda: affiliate_payouts.send_payout(API, payout_id, 1)):
        with pytest.raises(ValueError, match="may still be running"):
            action()
    with pytest.raises(ValueError, match="already has a payout in progress"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)
    assert statuses() == ["approved"] and env.transfers == []

    env.pause.set()                                                         # The retry succeeds after all.
    retry.join(5)
    final = affiliate_payouts.get_payout(API, payout_id)
    assert (final["status"], final["stripe_transfer_id"]) == ("sent", "tr_1") and statuses() == ["paid"]
    assert len(env.transfers) == 1
    with pytest.raises(ValueError, match="Nothing is ready"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)


def test_request_counters_only_count_real_answers(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout_before")   # A timeout is not an answer.
    stuck = affiliate_payouts.get_payout(API, payout_id)
    assert (stuck["requests_started"], stuck["requests_answered"]) == (1, 0) and affiliate_payouts._request_may_be_running(stuck)
    age_payout(payout_id, minutes=11)
    assert not affiliate_payouts._request_may_be_running(affiliate_payouts.get_payout(API, payout_id))   # Ten minutes on, it cannot be.
    env.fail_next = "refuse"
    refused = affiliate_payouts.retry_payout(API, payout_id, 1)             # A refusal is an answer, and the old
    assert (refused["status"], refused["requests_started"], refused["requests_answered"]) == ("failed", 2, 2)   # timeout is written off.
    assert affiliate_payouts.cancel_payout(API, payout_id)["status"] == "canceled"   # Nothing running: it can be released.
    assert statuses() == ["approved"] and affiliate_payouts.balance(API, partner["id"])["ready"] == 3000


def test_sending_again_looks_for_an_existing_transfer_before_asking_for_a_new_one(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 3000)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)
    env.fail_next = "refuse"
    assert affiliate_payouts.send_payout(API, payout["id"], 1)["status"] == "failed"
    env.transfers.append({"id": "tr_already", "amount": 3000, "destination": "acct_pat", "transfer_group": payout["transfer_group"], "reversed": False})

    sent = affiliate_payouts.send_payout(API, payout["id"], 1)

    assert (sent["status"], sent["stripe_transfer_id"]) == ("sent", "tr_already")
    assert len(create_keys(env)) == 1 and len(env.transfers) == 1          # No second transfer was requested.


def test_a_second_transfer_for_one_payout_is_flagged_for_the_owner(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 3000)
    payout = affiliate_payouts.send_payout(API, affiliate_payouts.approve_payout(API, partner["id"], 1)["id"], 1)

    flagged = affiliate_payouts._mark_sent(API, payout, "tr_second", 1)

    assert flagged["status"] == "sent" and flagged["stripe_transfer_id"] == "tr_1"
    assert "second transfer (tr_second)" in flagged["failure_message"]
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM affiliate_payout_items").fetchone()["n"] == 1   # The ledger is not paid twice.


def test_checks_refuse_to_ask_a_different_stripe_account_or_mode(env, monkeypatch):
    monkeypatch.setenv("STRIPE_ACCOUNT_ID", "acct_platform_one")
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout")
    age_payout(payout_id, hours=30)

    monkeypatch.setenv("STRIPE_ACCOUNT_ID", "acct_platform_two")            # An empty listing here would prove nothing.
    for action in (affiliate_payouts.check_payout, lambda a, p, o: affiliate_payouts.confirm_not_sent(a, p, o, True)):
        with pytest.raises(ValueError, match="different Stripe account"):
            action(API, payout_id, 1)
    monkeypatch.setenv("STRIPE_ACCOUNT_ID", "acct_platform_one")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_fake")
    with pytest.raises(ValueError, match="different Stripe mode"):
        affiliate_payouts.confirm_not_sent(API, payout_id, 1, True)
    assert affiliate_payouts.get_payout(API, payout_id)["status"] == "processing"

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    assert affiliate_payouts.check_payout(API, payout_id, 1)["status"] == "sent"


def test_day_old_check_still_finds_a_transfer_that_was_made(env, monkeypatch):
    partner, payout_id = stuck_payout(env, monkeypatch, "timeout")
    age_payout(payout_id, hours=30)
    assert affiliate_payouts.check_payout(API, payout_id, 1)["status"] == "sent"
    assert len(env.transfers) == 1 and len(create_keys(env)) == 1


def test_cancel_looks_for_a_transfer_first_and_never_releases_paid_money(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    earn(partner, 3000)
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)
    env.fail_next = "refuse"
    assert affiliate_payouts.send_payout(API, payout["id"], 1)["status"] == "failed"
    # Suppose a transfer for this payout exists at Stripe after all.
    env.transfers.append({"id": "tr_surprise", "amount": 3000, "destination": "acct_pat", "transfer_group": payout["transfer_group"], "reversed": False})

    with pytest.raises(ValueError, match="Stripe shows this payout was sent"):
        affiliate_payouts.cancel_payout(API, payout["id"])

    current = affiliate_payouts.get_payout(API, payout["id"])
    assert (current["status"], current["stripe_transfer_id"]) == ("sent", "tr_surprise") and statuses() == ["paid"]
    with pytest.raises(ValueError, match="Nothing is ready"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)


def test_owner_buttons_for_a_stuck_payout(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    owner = admin_client()
    partner = ready_partner(env)
    earn(partner, 3000)
    payout_id = affiliate_payouts.approve_payout(API, partner["id"], 1)["id"]
    page = lambda: owner.get(f"/admin/affiliates/{partner['id']}", base_url=APP).get_data(as_text=True)
    post = lambda action, **data: owner.post(f"/admin/affiliates/payouts/{payout_id}/{action}", base_url=APP, data=data, follow_redirects=True)

    env.fail_next = "timeout_before"
    post("send", confirm_send="yes")
    stuck = page()
    assert "Check status with Stripe" in stuck and "Cancel payout" not in stuck
    assert "Retry with Stripe" not in stuck and "Confirm it was not sent" not in stuck   # Too early for either.

    post("send", confirm_send="yes")                                        # Second click.
    post("cancel")
    post("not-sent", confirm_not_sent="yes")
    assert affiliate_payouts.get_payout(API, payout_id)["status"] == "processing" and len(create_keys(env)) == 1

    age_payout(payout_id, hours=30)
    old = page()
    assert "Confirm it was not sent" in old and "Retry with Stripe" not in old
    assert b"Tick the box to confirm you checked Stripe" in post("not-sent").data
    assert affiliate_payouts.get_payout(API, payout_id)["status"] == "processing"

    age_payout(payout_id, minutes=11)
    assert "Retry with Stripe" in page()
    assert b"Tick the box to confirm you want to repeat the request" in post("retry").data and env.transfers == []
    post("retry", confirm_send="yes")
    assert affiliate_payouts.get_payout(API, payout_id)["status"] == "sent" and len(env.transfers) == 1


def test_refund_after_payout_is_carried_into_the_next_payout(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    paid_commission = earn(partner, 3000)
    affiliate_payouts.send_payout(API, affiliate_payouts.approve_payout(API, partner["id"], 1)["id"], 1)
    refund(paid_commission)                       # The customer is refunded after the partner was paid.

    balance = affiliate_payouts.balance(API, partner["id"])
    assert (balance["carried"], balance["payable"], balance["sent"]) == (-3000, -3000, 3000)
    with pytest.raises(ValueError, match="Nothing is ready"):
        affiliate_payouts.approve_payout(API, partner["id"], 1)

    earn(partner, 4000, event="evt_later_a")
    earn(partner, 2000, event="evt_later_b")
    payout = affiliate_payouts.approve_payout(API, partner["id"], 1)
    assert payout["amount"] == 3000               # 6000 new, less the 3000 already paid on a refunded sale.
    affiliate_payouts.send_payout(API, payout["id"], 1)
    assert [t["amount"] for t in env.transfers] == [3000, 3000]
    final = affiliate_payouts.balance(API, partner["id"])
    assert (final["carried"], final["sent"]) == (0, 6000)
    assert statuses() == ["paid", "paid", "paid"]  # Paid history is kept as it happened.


def test_payouts_never_mix_partners_or_stripe_modes(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    pat = ready_partner(env)
    sam = ready_partner(env, "Sam Sharer", "sam@example.com", "sam")
    earn(pat, 3000)
    earn(sam, 5000)
    pat_payout = affiliate_payouts.approve_payout(API, pat["id"], 1)
    assert pat_payout["amount"] == 3000 and affiliate_payouts.balance(API, sam["id"])["ready"] == 5000

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_fake")      # Approved in test mode, now the live key is configured.
    with pytest.raises(ValueError, match="different Stripe mode"):
        affiliate_payouts.send_payout(API, pat_payout["id"], 1)
    assert affiliate_payouts.connect_account(API, pat["id"]) is None   # The test-mode Stripe account is not used in live mode.
    assert env.transfers == []


# --- owner-only controls ----------------------------------------------------------------------

def test_only_the_owner_can_approve_or_send_and_sending_needs_the_tick(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    owner = admin_client()
    partner = ready_partner(env)
    earn(partner, 3000)
    staff_owner = app.get_staff_user_by_email("commission@example.gov")
    with app.get_db_connection() as conn:   # A second staff member with the Admin role.
        conn.execute("UPDATE staff_users SET role = 'Admin' WHERE id = ?", (staff_owner["id"],))
        conn.commit()

    refused = owner.post(f"/admin/affiliates/{partner['id']}/payouts/approve", base_url=APP, follow_redirects=True)
    assert b"Only the Owner can approve or send payouts." in refused.data
    page = owner.get(f"/admin/affiliates/{partner['id']}", base_url=APP).get_data(as_text=True)
    assert "Only the Owner can approve or send payouts." in page and "Approve payout of" not in page
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM affiliate_payouts").fetchone()["n"] == 0
        conn.execute("UPDATE staff_users SET role = 'Owner' WHERE id = ?", (staff_owner["id"],))
        conn.commit()

    approved = owner.post(f"/admin/affiliates/{partner['id']}/payouts/approve", base_url=APP, follow_redirects=True)
    assert b"Approved a payout of $30.00. Nothing has been sent yet." in approved.data
    payout_id = affiliate_payouts.list_payouts(API, partner["id"])[0]["id"]

    no_tick = owner.post(f"/admin/affiliates/payouts/{payout_id}/send", base_url=APP, follow_redirects=True)
    assert b"Tick the box to confirm" in no_tick.data and env.transfers == []
    sent = owner.post(f"/admin/affiliates/payouts/{payout_id}/send", base_url=APP, data={"confirm_send": "yes"}, follow_redirects=True)
    assert b"$30.00 was sent to the partner&#39;s Stripe balance." in sent.data or b"$30.00 was sent to the partner's Stripe balance." in sent.data
    assert len(env.transfers) == 1

    stranger = app.web_app.test_client()
    assert stranger.post(f"/admin/affiliates/payouts/{payout_id}/send", base_url=APP, data={"confirm_send": "yes"}).status_code == 302
    assert len(env.transfers) == 1


# --- partner setup with Stripe ----------------------------------------------------------------

def test_partner_setup_is_off_by_default_then_goes_through_stripe_hosted_pages(env, monkeypatch):
    affiliate = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin_client())
    pat = app.web_app.test_client()
    set_up_portal(pat, "pat.partner")

    page = pat.get("/affiliates/payouts", base_url=APP).get_data(as_text=True)
    assert "Bank payout setup is not available yet." in page and "Set up payouts with Stripe" not in page
    blocked = pat.post("/affiliates/payouts/setup", base_url=APP, follow_redirects=True)
    assert b"Payout setup is not available yet." in blocked.data and env.accounts == {}

    monkeypatch.setenv("POWER_AFFILIATE_CONNECT_ENABLED", "1")
    assert "Set up payouts with Stripe" in pat.get("/affiliates/payouts", base_url=APP).get_data(as_text=True)
    first = pat.post("/affiliates/payouts/setup", base_url=APP)
    second = pat.post("/affiliates/payouts/setup", base_url=APP)
    assert first.status_code == 303 and first.headers["Location"] == "https://connect.stripe.com/setup/e/acct_1"
    assert second.headers["Location"] == first.headers["Location"] and list(env.accounts) == ["acct_1"]   # One Stripe account, however often they click.
    created = next(kwargs for name, kwargs in env.calls if name == "Account.create")
    assert created["type"] == "express" and created["capabilities"] == {"transfers": {"requested": True}}
    assert not any(key in created for key in ("external_account", "individual", "company", "tax_id"))      # We pass no bank or tax details.
    link = next(kwargs for name, kwargs in env.calls if name == "AccountLink.create")
    assert link["return_url"].endswith("/affiliates/payouts/setup/return") and link["refresh_url"].endswith("/affiliates/payouts/setup/refresh")

    unfinished = pat.get("/affiliates/payouts/setup/return", base_url=APP, follow_redirects=True).get_data(as_text=True)
    assert "Stripe still needs a few details" in unfinished and "Continue setup with Stripe" in unfinished
    env.finish_onboarding("acct_1", bank=False)
    done = pat.get("/affiliates/payouts/setup/return?account=acct_someone_else", base_url=APP, follow_redirects=True).get_data(as_text=True)
    assert "Payout setup is complete." in done and "bank payouts are paused" in done
    assert ("Account.retrieve", "acct_someone_else") not in env.calls       # The id never comes from the URL.
    assert affiliate_payouts.connect_ready(affiliate_payouts.connect_account(API, affiliate["id"]))
    assert "acct_1" not in done and "sk_test" not in done


def test_account_updates_from_stripe_only_touch_accounts_we_created(env):
    partner = ready_partner(env)
    assert app.process_stripe_event({"id": "evt_acct_1", "type": "account.updated", "created": 1, "data": {"object": {
        "id": "acct_pat", "details_submitted": True, "payouts_enabled": False, "capabilities": {"transfers": "inactive"},
        "requirements": {"currently_due": ["individual.verification.document"], "disabled_reason": "requirements.past_due"}}}}) == "processed"
    account = affiliate_payouts.connect_account(API, partner["id"])
    assert (account["transfers_active"], account["requirements_due"], account["disabled_reason"]) == (0, 1, "requirements.past_due")
    assert not affiliate_payouts.connect_ready(account)

    app.process_stripe_event({"id": "evt_acct_2", "type": "account.updated", "created": 2, "data": {"object": {"id": "acct_unknown", "details_submitted": True}}})
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM affiliate_connect_accounts").fetchone()["n"] == 1


def test_partner_sees_only_their_own_payouts(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    admin = admin_client()
    pat_account = approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin)
    pat = app.web_app.test_client()
    set_up_portal(pat, "pat.partner")
    sam = ready_partner(env, "Sam Sharer", "sam@example.com", "sam")
    earn(sam, 7700)
    affiliate_payouts.send_payout(API, affiliate_payouts.approve_payout(API, sam["id"], 1)["id"], 1)
    earn(app.get_affiliate(pat_account["id"]), 1200, days_ago=3)

    page = pat.get("/affiliates/payouts", base_url=APP).get_data(as_text=True)
    assert "$77.00" not in page and "Nothing has been paid out yet." in page and "$12.00" in page


# --- statements -------------------------------------------------------------------------------

def test_statement_is_claimed_before_sending_and_released_if_the_email_fails(env, monkeypatch):
    monkeypatch.setenv("POWER_AFFILIATE_PAYOUTS_ENABLED", "1")
    partner = ready_partner(env)
    month = app.previous_month()
    commission_id = earn(partner, 3000)
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_commissions SET created_at = ? WHERE id = ?", (f"{month}-05T10:00:00", commission_id))
        conn.commit()

    seen = []
    real_send = app.send_transactional_email

    def send_and_run_again(recipient, subject, body):
        seen.append(app.get_affiliate(partner["id"])["last_statement_month"])   # Already claimed while the email is going out.
        if len(seen) == 1:
            assert app.send_affiliate_statements(month, portal_url="https://x/affiliates")["sent"] == 0   # A second run in the middle sends nothing.
        real_send(recipient, subject, body)

    monkeypatch.setattr(app, "send_transactional_email", send_and_run_again)
    assert app.send_affiliate_statements(month, portal_url="https://x/affiliates") == {"sent": 1, "skipped": 0, "failed": 0}
    assert seen == [month] and len(app.EMAIL_OUTBOX) == 1

    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_accounts SET last_statement_month = NULL")
        conn.commit()

    def broken(*args):
        raise RuntimeError("mail server down")

    monkeypatch.setattr(app, "send_transactional_email", broken)
    assert app.send_affiliate_statements(month, portal_url="https://x/affiliates")["failed"] == 1
    assert app.get_affiliate(partner["id"])["last_statement_month"] is None      # Released, so the next run retries.

    monkeypatch.setattr(app, "send_transactional_email", real_send)
    affiliate_payouts.send_payout(API, affiliate_payouts.approve_payout(API, partner["id"], 1)["id"], 1)
    app.send_affiliate_statements(month, portal_url="https://x/affiliates")
    assert "Sent to you so far: $30.00" in app.EMAIL_OUTBOX[-1]["text_body"]     # Matches the payout ledger.
