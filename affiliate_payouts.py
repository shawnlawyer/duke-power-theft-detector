"""Affiliate payouts: Stripe Connect setup for partners and an owner-approved payout ledger.

Safety rules this module enforces
- Nothing is ever sent automatically. The Owner approves a payout, then sends it, one at a time.
- Sending is off unless POWER_AFFILIATE_PAYOUTS_ENABLED=1; partner bank setup is off unless
  POWER_AFFILIATE_CONNECT_ENABLED=1. Both default to off.
- A commission can belong to at most one payout (affiliate_commissions.payout_id), reserved in the
  same transaction that creates the payout, so double clicks or two browsers cannot pay twice.
- The amount is recomputed from the ledger right before sending. If a refund or dispute changed it
  since approval, the payout is refused and must be approved again.
- A payout leaves "processing" only when Stripe says so: it returned the transfer (sent), it
  refused the request (failed), or a transfer for the payout's transfer group was found (sent).
  Not finding a transfer never proves a failure, however much time has passed. Until then the
  money stays reserved: no cancel, no new payout for that partner.
- The one exception is a decision by the Owner, never by the system: more than a day after the
  request, with no transfer listed at Stripe, the Owner may confirm it was not sent.
- Outcomes are recorded against the exact attempt they describe (payout id + attempt number +
  claim time), so a slow check or a late answer about an old attempt cannot change a newer one.
- Each request to Stripe is counted when it goes out and when it is answered. While one may still
  be running, the payout cannot be canceled or sent again with a new key, even if it is "failed".
- A stuck payout is retried only with its original idempotency key, and only while Stripe still
  remembers that key, so a retry replays the first answer instead of paying again.
- A transfer puts money in the partner's Stripe balance. Stripe then pays their bank on its own
  schedule. The two are described separately everywhere.
- Bank details and tax IDs are collected only on Stripe's hosted pages. We store Stripe's account
  id and readiness flags, per mode (test or live), and nothing else.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import affiliate_payments

OPEN_STATUSES = ("approved", "processing", "failed")
RETRY_AFTER_SECONDS = 600     # Longer than a request to Stripe can run, including the SDK's own retries (3 x 80s).
RETRY_UNTIL_HOURS = 23        # Stripe remembers idempotency keys for at least 24 hours; stay inside that.
RESOLVE_AFTER_HOURS = 25      # Past this no request can be outstanding and the key is dead; the Owner may then confirm "not sent".
STATUS_LABELS = {
    "approved": "Approved, not sent yet",
    "processing": "Sending: not confirmed by Stripe yet, money stays reserved",
    "sent": "Sent to the partner's Stripe balance",
    "failed": "Not sent",
    "canceled": "Canceled",
}


def ensure_tables(api, conn) -> None:
    numeric_type = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_connect_accounts (
            affiliate_id {numeric_type} NOT NULL, livemode INTEGER NOT NULL, stripe_account_id TEXT NOT NULL UNIQUE,
            details_submitted INTEGER NOT NULL DEFAULT 0, transfers_active INTEGER NOT NULL DEFAULT 0,
            payouts_enabled INTEGER NOT NULL DEFAULT 0, requirements_due INTEGER NOT NULL DEFAULT 0,
            disabled_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (affiliate_id, livemode),
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_payouts (
            id {id_type}, affiliate_id {numeric_type} NOT NULL, livemode INTEGER NOT NULL, currency TEXT NOT NULL,
            amount {numeric_type} NOT NULL, status TEXT NOT NULL, transfer_group TEXT NOT NULL UNIQUE,
            destination_account TEXT, stripe_transfer_id TEXT, attempts INTEGER NOT NULL DEFAULT 0, failure_message TEXT,
            claimed_at TEXT, platform_account TEXT,
            requests_started INTEGER NOT NULL DEFAULT 0, requests_answered INTEGER NOT NULL DEFAULT 0, last_request_at TEXT,
            approved_by {numeric_type} NOT NULL, approved_at TEXT NOT NULL, sent_by {numeric_type}, sent_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_affiliate_payouts_affiliate ON affiliate_payouts (affiliate_id, created_at)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_affiliate_payouts_transfer ON affiliate_payouts (stripe_transfer_id) WHERE stripe_transfer_id IS NOT NULL")
    # What each payout paid for, with the amount at the moment it was sent. Never edited afterwards.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_payout_items (
            id {id_type}, payout_id {numeric_type} NOT NULL, commission_id {numeric_type}, adjustment_id {numeric_type},
            amount {numeric_type} NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(payout_id) REFERENCES affiliate_payouts(id)
        )
    """)
    for name, definition in (("claimed_at", "TEXT"), ("platform_account", "TEXT"), ("last_request_at", "TEXT"),
                             ("requests_started", "INTEGER NOT NULL DEFAULT 0"), ("requests_answered", "INTEGER NOT NULL DEFAULT 0")):
        if name not in api.table_columns(conn, "affiliate_payouts"):
            conn.execute(f"ALTER TABLE affiliate_payouts ADD COLUMN {name} {definition}")
    if "reversed_amount" not in api.table_columns(conn, "affiliate_payouts"):
        conn.execute(f"ALTER TABLE affiliate_payouts ADD COLUMN reversed_amount {numeric_type} NOT NULL DEFAULT 0")
    # Money Stripe took back out of a partner's Stripe balance after a transfer. The Owner decides what each one means.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_transfer_reversals (
            stripe_reversal_id TEXT PRIMARY KEY, payout_id {numeric_type} NOT NULL, amount {numeric_type} NOT NULL,
            stripe_amount {numeric_type}, currency TEXT NOT NULL, decision TEXT, adjustment_id {numeric_type}, decided_by {numeric_type}, decided_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(payout_id) REFERENCES affiliate_payouts(id)
        )
    """)
    # Stripe paying a partner's bank from their Stripe balance. Stripe does this on its own schedule; we only record it.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_bank_payouts (
            stripe_payout_id TEXT PRIMARY KEY, stripe_account_id TEXT NOT NULL, affiliate_id {numeric_type} NOT NULL,
            livemode INTEGER NOT NULL, amount {numeric_type} NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL,
            arrival_date TEXT, failure_code TEXT, failure_message TEXT, event_created {numeric_type},
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_affiliate_bank_payouts_affiliate ON affiliate_bank_payouts (affiliate_id, created_at)")
    for table in ("affiliate_commissions", "affiliate_adjustments"):
        if "payout_id" not in api.table_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN payout_id {numeric_type}")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_payout ON {table} (payout_id)")


# --- settings -------------------------------------------------------------------------------

def _env_int(api, name: str, default: int) -> int:
    try:
        return max(0, int(api.os.getenv(name, str(default))))
    except ValueError:
        return default


def hold_days(api) -> int:
    return _env_int(api, "POWER_AFFILIATE_HOLD_DAYS", 30)


def minimum_payout(api) -> int:
    return _env_int(api, "POWER_AFFILIATE_MIN_PAYOUT_CENTS", 2500)


def connect_enabled(api) -> bool:
    return (api.os.getenv("POWER_AFFILIATE_CONNECT_ENABLED") or "").strip() == "1"


def sending_enabled(api) -> bool:
    return (api.os.getenv("POWER_AFFILIATE_PAYOUTS_ENABLED") or "").strip() == "1"


def livemode(api) -> int:
    return 1 if api.get_stripe_secret_key().startswith(("sk_live_", "rk_live_")) else 0


# --- Stripe Connect -------------------------------------------------------------------------

def connect_account(api, affiliate_id: int) -> dict | None:
    with api.get_db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM affiliate_connect_accounts WHERE affiliate_id = ? AND livemode = ?", (int(affiliate_id), livemode(api))
        ).fetchone()
    return dict(row) if row else None


def connect_ready(account: dict | None) -> bool:
    return bool(account and account["details_submitted"] and account["transfers_active"])


def _g(obj: object, *path: str) -> object:
    return affiliate_payments._get(obj, *path)


def store_account_state(api, account: object) -> bool:
    """Save what Stripe says about a connected account we created. Unknown accounts are ignored."""
    account_id = str(_g(account, "id") or "")
    if not account_id:
        return False
    due = _g(account, "requirements", "currently_due") or []
    with api.get_db_connection() as conn:
        updated = conn.execute(
            """UPDATE affiliate_connect_accounts SET details_submitted = ?, transfers_active = ?, payouts_enabled = ?,
                   requirements_due = ?, disabled_reason = ?, updated_at = ? WHERE stripe_account_id = ?""",
            (
                1 if _g(account, "details_submitted") else 0,
                1 if str(_g(account, "capabilities", "transfers") or "") == "active" else 0,
                1 if _g(account, "payouts_enabled") else 0,
                len(due) if isinstance(due, (list, tuple)) else 0,
                str(_g(account, "requirements", "disabled_reason") or "") or None,
                api.timestamp_now(), account_id,
            ),
        ).rowcount
        conn.commit()
    return bool(updated)


def start_onboarding(api, affiliate: dict, return_url: str, refresh_url: str) -> str:
    """Create (once) the partner's Stripe account and return a Stripe-hosted setup link."""
    if not connect_enabled(api):
        raise ValueError("Payout setup is not available yet.")
    api.configure_stripe()
    account = connect_account(api, int(affiliate["id"]))
    if account is None:
        created = api.stripe.Account.create(
            type="express", country="US", email=str(affiliate["email"]),
            capabilities={"transfers": {"requested": True}},
            metadata={"project": "home-energy-watch", "affiliate_id": str(affiliate["id"])},
            # A partner clicking twice must not get two Stripe accounts.
            idempotency_key=f"hew-affiliate-account-{livemode(api)}-{affiliate['id']}",
        )
        timestamp = api.timestamp_now()
        with api.get_db_connection() as conn:
            conn.execute(
                """INSERT INTO affiliate_connect_accounts (affiliate_id, livemode, stripe_account_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT (affiliate_id, livemode) DO NOTHING""",
                (int(affiliate["id"]), livemode(api), str(_g(created, "id")), timestamp, timestamp),
            )
            conn.commit()
        account = connect_account(api, int(affiliate["id"]))
    link = api.stripe.AccountLink.create(
        account=account["stripe_account_id"], refresh_url=refresh_url, return_url=return_url, type="account_onboarding"
    )
    url = str(_g(link, "url") or "")
    if not url.startswith("https://connect.stripe.com/"):
        raise ValueError("Stripe did not return a setup link. Please try again.")
    return url


def refresh_account(api, affiliate_id: int) -> dict | None:
    """Ask Stripe for the partner's own account state (the id always comes from our records)."""
    account = connect_account(api, int(affiliate_id))
    if account is None:
        return None
    api.configure_stripe()
    store_account_state(api, api.stripe.Account.retrieve(account["stripe_account_id"]))
    return connect_account(api, int(affiliate_id))


# --- balances -------------------------------------------------------------------------------

def _cutoff(api) -> str:
    return (datetime.now() - timedelta(days=hold_days(api))).isoformat(timespec="seconds")


def balance(api, affiliate_id: int, currency: str = "USD") -> dict[str, int]:
    """Where a partner's money stands, in minor units. Every figure comes from the ledger rows."""
    cutoff = _cutoff(api)
    with api.get_db_connection() as conn:
        commissions = [dict(row) for row in conn.execute(
            "SELECT * FROM affiliate_commissions WHERE affiliate_id = ? AND UPPER(currency) = ?", (int(affiliate_id), currency.upper())
        ).fetchall()]
        adjustments = [dict(row) for row in conn.execute(
            "SELECT * FROM affiliate_adjustments WHERE affiliate_id = ? AND UPPER(currency) = ? AND after_payout = 1", (int(affiliate_id), currency.upper())
        ).fetchall()]
        sent = conn.execute(
            "SELECT COALESCE(SUM(amount - reversed_amount), 0) AS total FROM affiliate_payouts WHERE affiliate_id = ? AND UPPER(currency) = ? AND status = 'sent'",
            (int(affiliate_id), currency.upper()),
        ).fetchone()
    held = ready = in_payout = 0
    for row in commissions:
        net = affiliate_payments.net_amount(row)
        if row["status"] not in ("pending", "approved"):
            continue
        if row["payout_id"] is not None:
            in_payout += net
        elif str(row["created_at"] or "") <= cutoff:
            ready += net
        else:
            held += net
    carried = sum(int(row["amount"]) for row in adjustments if row["payout_id"] is None)
    in_payout += sum(int(row["amount"]) for row in adjustments if row["payout_id"] is not None and _payout_open(api, row["payout_id"]))
    return {
        "held": held, "ready": ready, "carried": carried, "payable": ready + carried,
        "in_payout": in_payout, "sent": int(sent["total"] or 0), "minimum": minimum_payout(api), "hold_days": hold_days(api),
    }


def _payout_open(api, payout_id: int) -> bool:
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT status FROM affiliate_payouts WHERE id = ?", (int(payout_id),)).fetchone()
    return row is not None and row["status"] in OPEN_STATUSES


def list_payouts(api, affiliate_id: int | None = None) -> list[dict]:
    with api.get_db_connection() as conn:
        if affiliate_id is None:
            rows = conn.execute("SELECT * FROM affiliate_payouts ORDER BY id DESC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM affiliate_payouts WHERE affiliate_id = ? ORDER BY id DESC", (int(affiliate_id),)).fetchall()
    payouts = []
    for row in rows:
        item = dict(row)
        item["status_label"] = STATUS_LABELS.get(str(item["status"]), str(item["status"]))
        item["date"] = str(item["sent_at"] or item["approved_at"] or "")[:10]
        age = _age_seconds(item) if item["status"] == "processing" else 0
        item["can_retry"] = item["status"] == "processing" and RETRY_AFTER_SECONDS <= age < RETRY_UNTIL_HOURS * 3600
        item["can_confirm_not_sent"] = item["status"] == "processing" and age >= RESOLVE_AFTER_HOURS * 3600
        item["reversals"] = []
        payouts.append(item)
    if payouts:
        by_id = {int(item["id"]): item for item in payouts}
        with api.get_db_connection() as conn:
            for row in conn.execute("SELECT * FROM affiliate_transfer_reversals ORDER BY created_at, stripe_reversal_id").fetchall():
                # A row whose share is zero has been taken over by itemised rows or an earlier decision.
                if int(row["payout_id"]) in by_id and (int(row["amount"]) > 0 or row["decision"] is not None):
                    by_id[int(row["payout_id"])]["reversals"].append(dict(row))
    return payouts


def get_payout(api, payout_id: int) -> dict | None:
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM affiliate_payouts WHERE id = ?", (int(payout_id),)).fetchone()
    return dict(row) if row else None


def _reserved_amount(conn, payout_id: int) -> int:
    commissions = conn.execute("SELECT * FROM affiliate_commissions WHERE payout_id = ?", (int(payout_id),)).fetchall()
    adjustments = conn.execute("SELECT amount FROM affiliate_adjustments WHERE payout_id = ?", (int(payout_id),)).fetchall()
    total = sum(affiliate_payments.net_amount(dict(row)) for row in commissions if row["status"] in ("pending", "approved"))
    return total + sum(int(row["amount"]) for row in adjustments)


# --- owner actions --------------------------------------------------------------------------

def approve_payout(api, affiliate_id: int, owner_id: int, currency: str = "USD") -> dict:
    """Reserve everything payable to a partner into one payout. Sends nothing."""
    currency = currency.upper()
    timestamp = api.timestamp_now()
    cutoff = _cutoff(api)
    group = f"hew-affiliate-payout-{api.secrets.token_hex(12)}"
    with api.get_db_connection() as conn:
        open_payout = conn.execute(
            f"SELECT id FROM affiliate_payouts WHERE affiliate_id = ? AND status IN ({', '.join('?' for _ in OPEN_STATUSES)})",
            (int(affiliate_id), *OPEN_STATUSES),
        ).fetchone()
        if open_payout is not None:
            raise ValueError("This partner already has a payout in progress. Send or cancel it first.")
        conn.execute(
            """INSERT INTO affiliate_payouts (affiliate_id, livemode, currency, amount, status, transfer_group, approved_by, approved_at, created_at, updated_at)
               VALUES (?, ?, ?, 0, 'approved', ?, ?, ?, ?, ?)""",
            (int(affiliate_id), livemode(api), currency, group, int(owner_id), timestamp, timestamp, timestamp),
        )
        payout_id = int(conn.execute("SELECT id FROM affiliate_payouts WHERE transfer_group = ?", (group,)).fetchone()["id"])
        # Reserving is the lock: a row can only be claimed while its payout_id is still empty.
        conn.execute(
            """UPDATE affiliate_commissions SET payout_id = ?, status = 'approved', updated_at = ?
               WHERE affiliate_id = ? AND UPPER(currency) = ? AND payout_id IS NULL AND status IN ('pending', 'approved')
                 AND created_at <= ? AND commission_amount - refund_reversed - dispute_reversed > 0""",
            (payout_id, timestamp, int(affiliate_id), currency, cutoff),
        )
        conn.execute(
            "UPDATE affiliate_adjustments SET payout_id = ? WHERE affiliate_id = ? AND UPPER(currency) = ? AND after_payout = 1 AND payout_id IS NULL",
            (payout_id, int(affiliate_id), currency),
        )
        amount = _reserved_amount(conn, payout_id)
        if amount <= 0 or amount < minimum_payout(api):
            conn.rollback()
            if amount <= 0:
                raise ValueError("Nothing is ready to pay this partner yet.")
            raise ValueError(f"{api.format_cents(amount, currency)} is ready, which is under the {api.format_cents(minimum_payout(api), currency)} minimum payout.")
        conn.execute("UPDATE affiliate_payouts SET amount = ? WHERE id = ?", (amount, payout_id))
        conn.commit()
    return get_payout(api, payout_id)


# Every payout attempt is identified by (id, attempts): each time a payout enters "processing" it has
# an attempts value no earlier processing period had, because the only way out other than "sent" is
# "failed", which increments it. Every update that records an attempt's outcome names the attempt it
# describes, so a slow check or a late answer about an old attempt can never change a newer one.

def _transfers_for(api, payout: dict) -> list[str]:
    """Ids of Stripe transfers made for this payout. Finding one is proof; finding none is not."""
    listing = api.stripe.Transfer.list(transfer_group=str(payout["transfer_group"]), limit=10)
    return [str(_g(transfer, "id") or "") for transfer in _g(listing, "data") or [] if not _g(transfer, "reversed")]


def _transfer_exists(api, payout: dict) -> str:
    found = _transfers_for(api, payout)
    if len(found) > 1:
        _flag(api, payout, f"Stripe shows {len(found)} transfers for this payout ({', '.join(found)}). Review them in Stripe.")
    return found[0] if found else ""


def _flag(api, payout: dict, message: str) -> None:
    """Put a problem that needs the Owner's eyes on the payout itself, and in the log."""
    with api.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_payouts SET failure_message = ?, updated_at = ? WHERE id = ?", (message[:300], api.timestamp_now(), int(payout["id"])))
        conn.commit()
    api.emit_application_log("affiliate.payout_needs_review", payout_id=int(payout["id"]), note=message[:200])


def _require_same_stripe(api, payout: dict, doing: str) -> None:
    """An empty answer from the wrong Stripe mode or account would look like 'no transfer'. Refuse to ask."""
    if int(payout["livemode"]) != livemode(api):
        raise ValueError(f"This payout was requested in a different Stripe mode (test or live). Switch back to that mode to {doing} it.")
    recorded = str(payout.get("platform_account") or "")
    if recorded and recorded != api.get_stripe_account_id():
        raise ValueError(f"This payout was requested from a different Stripe account. Switch back to that account to {doing} it.")


def _age_seconds(payout: dict) -> float:
    claimed = str(payout.get("claimed_at") or "")
    if not claimed:
        return 0.0
    return (datetime.now() - datetime.fromisoformat(claimed)).total_seconds()


def _request_may_be_running(payout: dict) -> bool:
    """True while a request we sent to Stripe for this payout has not been answered and could still be running.

    Only a real answer (the transfer, or a refusal) counts as answered. After a timeout the request may
    still be executing at Stripe, so it stays open until RETRY_AFTER_SECONDS have passed.
    """
    if int(payout.get("requests_started") or 0) <= int(payout.get("requests_answered") or 0):
        return False
    last = str(payout.get("last_request_at") or "")
    return bool(last) and (datetime.now() - datetime.fromisoformat(last)).total_seconds() < RETRY_AFTER_SECONDS


def _require_no_request_running(payout: dict, doing: str) -> None:
    if _request_may_be_running(payout):
        raise ValueError(f"A request to Stripe for this payout may still be running, so it can't be {doing} yet. Try again in ten minutes.")


def _is_current_attempt(api, payout: dict) -> bool:
    current = get_payout(api, int(payout["id"]))
    return bool(current and current["status"] == "processing" and int(current["attempts"]) == int(payout["attempts"])
                and current["claimed_at"] == payout["claimed_at"])


def cancel_payout(api, payout_id: int) -> dict:
    """Release an unsent payout's commissions back to the partner's ready balance.

    Only a payout Stripe has conclusively not paid can be canceled: one that was never sent to
    Stripe, or one whose request was refused. A payout whose outcome is unknown stays reserved.
    """
    payout = get_payout(api, payout_id)
    if payout is None:
        raise ValueError("That payout no longer exists.")
    if payout["status"] == "processing":
        raise ValueError("This payout is still sending, so its money stays reserved. Check its status with Stripe first.")
    if payout["status"] not in ("approved", "failed"):
        raise ValueError("Only a payout that has not been sent can be canceled.")
    if payout.get("claimed_at"):
        # It was sent to Stripe at least once. Look for a transfer one more time before letting the money go.
        _require_no_request_running(payout, "canceled")
        _require_same_stripe(api, payout, "cancel")
        api.configure_stripe()
        found = _transfer_exists(api, payout)
        if found:
            _mark_sent(api, payout, found, None)
            raise ValueError("Stripe shows this payout was sent, so it can't be canceled. It is now marked as sent.")
    with api.get_db_connection() as conn:
        # Only the exact state we examined may be canceled: a Send that started meanwhile wins.
        updated = conn.execute(
            "UPDATE affiliate_payouts SET status = 'canceled', updated_at = ? WHERE id = ? AND status = ? AND attempts = ?",
            (api.timestamp_now(), int(payout_id), payout["status"], int(payout["attempts"])),
        ).rowcount
        if not updated:
            conn.rollback()
            raise ValueError("This payout changed while you were canceling it. Nothing was released. Reload the page and check its status.")
        conn.execute("UPDATE affiliate_commissions SET payout_id = NULL WHERE payout_id = ?", (int(payout_id),))
        conn.execute("UPDATE affiliate_adjustments SET payout_id = NULL WHERE payout_id = ?", (int(payout_id),))
        conn.commit()
    return get_payout(api, payout_id)


def _mark_sent(api, payout: dict, transfer_id: str, owner_id: int | None) -> dict:
    """Record that Stripe made a transfer for this payout.

    Unlike a refusal, this is about the payout, not one attempt: a transfer that exists was paid,
    whichever attempt made it, so it is recorded from "processing" or "failed".
    """
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        updated = conn.execute(
            """UPDATE affiliate_payouts SET status = 'sent', stripe_transfer_id = ?, sent_by = COALESCE(sent_by, ?), sent_at = ?,
                   failure_message = NULL, updated_at = ? WHERE id = ? AND status IN ('processing', 'failed')""",
            (transfer_id, owner_id, timestamp, timestamp, int(payout["id"])),
        ).rowcount
        if not updated:
            conn.rollback()
            current = get_payout(api, int(payout["id"]))
            if current and current["status"] == "sent" and current["stripe_transfer_id"] != transfer_id:
                _flag(api, current, f"Stripe made a second transfer ({transfer_id}) for this payout, besides {current['stripe_transfer_id']}. Reverse one in Stripe.")
            elif current and current["status"] == "canceled":
                _flag(api, current, f"Stripe made transfer {transfer_id} for this payout after it was canceled. Review before paying this partner again.")
            return get_payout(api, int(payout["id"]))
        paid_for = 0
        for row in conn.execute("SELECT * FROM affiliate_commissions WHERE payout_id = ?", (int(payout["id"]),)).fetchall():
            commission = dict(row)
            net = affiliate_payments.net_amount(commission) if commission["status"] in ("pending", "approved") else 0
            conn.execute("INSERT INTO affiliate_payout_items (payout_id, commission_id, amount, created_at) VALUES (?, ?, ?, ?)", (int(payout["id"]), commission["id"], net, timestamp))
            if commission["status"] in ("pending", "approved"):
                conn.execute("UPDATE affiliate_commissions SET status = 'paid', updated_at = ? WHERE id = ?", (timestamp, commission["id"]))
            paid_for += net
        for row in conn.execute("SELECT id, amount FROM affiliate_adjustments WHERE payout_id = ?", (int(payout["id"]),)).fetchall():
            conn.execute("INSERT INTO affiliate_payout_items (payout_id, adjustment_id, amount, created_at) VALUES (?, ?, ?, ?)", (int(payout["id"]), row["id"], int(row["amount"]), timestamp))
            paid_for += int(row["amount"])
        if paid_for != int(payout["amount"]):
            # A refund landed while Stripe was answering: carry the difference into the next payout.
            first = conn.execute("SELECT id FROM affiliate_commissions WHERE payout_id = ? ORDER BY id LIMIT 1", (int(payout["id"]),)).fetchone()
            if first is not None:
                conn.execute(
                    """INSERT INTO affiliate_adjustments (commission_id, affiliate_id, kind, amount, currency, stripe_object_id, after_payout, created_at)
                       VALUES (?, ?, 'payout_difference', ?, ?, ?, 1, ?)""",
                    (first["id"], int(payout["affiliate_id"]), paid_for - int(payout["amount"]), str(payout["currency"]), transfer_id, timestamp),
                )
        conn.commit()
    return get_payout(api, int(payout["id"]))


def _mark_not_sent(api, payout: dict, message: str) -> dict:
    """Record that the attempt described by `payout` made no transfer. The next try gets a new key.

    Applies only if that exact attempt is still the current one. If the payout has moved on (a newer
    send is running, or it was sent), nothing changes and the current state is returned.
    """
    with api.get_db_connection() as conn:
        conn.execute(
            """UPDATE affiliate_payouts SET status = 'failed', attempts = attempts + 1, failure_message = ?, updated_at = ?
               WHERE id = ? AND status = 'processing' AND attempts = ? AND claimed_at = ?""",
            (message[:300], api.timestamp_now(), int(payout["id"]), int(payout["attempts"]), payout["claimed_at"]),
        )
        conn.commit()
    return get_payout(api, int(payout["id"]))


def _note(api, payout: dict, message: str) -> dict:
    with api.get_db_connection() as conn:
        conn.execute(
            "UPDATE affiliate_payouts SET failure_message = ?, updated_at = ? WHERE id = ? AND status = 'processing' AND attempts = ? AND claimed_at = ?",
            (message[:300], api.timestamp_now(), int(payout["id"]), int(payout["attempts"]), payout["claimed_at"]),
        )
        conn.commit()
    return get_payout(api, int(payout["id"]))


def _is_refusal(api, exc: Exception) -> bool:
    """True only for Stripe's own 'this request is invalid' answer (HTTP 400/404). That answer means the
    request made no transfer. Timeouts, 5xx, 409 'still in progress', rate limits, bad credentials and
    idempotency errors are not refusals: after any of those we do not know."""
    errors = getattr(api.stripe, "error", api.stripe)
    invalid = getattr(errors, "InvalidRequestError", None)
    if invalid is None or not isinstance(exc, invalid):
        return False
    status = getattr(exc, "http_status", None)
    return status is None or status in (400, 404)


def _request_transfer(api, payout: dict, owner_id: int | None) -> dict:
    """Ask Stripe to make the transfer for the attempt described by `payout`, with that attempt's key.

    Outcomes, each recorded against that attempt only:
    - a transfer for this payout already exists -> sent (no new request is made).
    - Stripe returns the transfer               -> sent.
    - Stripe refuses the request                -> failed. Conclusive: this key made no transfer.
    - anything else                             -> stays processing. We do not know, so nothing is released.
    """
    if not _is_current_attempt(api, payout):
        return get_payout(api, int(payout["id"]))
    try:
        existing = _transfer_exists(api, payout)
        if existing:
            return _mark_sent(api, payout, existing, owner_id)
        # Earlier requests that got no answer and are older than RETRY_AFTER_SECONDS can no longer be running,
        # so they are written off here. That keeps the count below about requests that still could be.
        stale_before = (datetime.now() - timedelta(seconds=RETRY_AFTER_SECONDS)).isoformat(timespec="seconds")
        with api.get_db_connection() as conn:
            # Record that a request is going out, and confirm in the same statement that this is still the
            # current attempt. If it is not, no request is made.
            started = conn.execute(
                """UPDATE affiliate_payouts SET
                       requests_answered = CASE WHEN last_request_at IS NOT NULL AND last_request_at < ? THEN requests_started ELSE requests_answered END,
                       requests_started = requests_started + 1, last_request_at = ?
                   WHERE id = ? AND status = 'processing' AND attempts = ? AND claimed_at = ?""",
                (stale_before, api.timestamp_now(), int(payout["id"]), int(payout["attempts"]), payout["claimed_at"]),
            ).rowcount
            conn.commit()
        if not started:
            return get_payout(api, int(payout["id"]))
        transfer = api.stripe.Transfer.create(
            amount=int(payout["amount"]), currency=str(payout["currency"]).lower(), destination=str(payout["destination_account"]),
            transfer_group=str(payout["transfer_group"]),
            description="Home Energy Watch affiliate commissions",
            metadata={"project": "home-energy-watch", "affiliate_payout_id": str(payout["id"]), "affiliate_id": str(payout["affiliate_id"])},
            idempotency_key=f"{payout['transfer_group']}-{payout['attempts']}",
        )
    except Exception as exc:
        if _is_refusal(api, exc):
            _request_answered(api, payout)
            return _mark_not_sent(api, payout, f"Stripe refused the request: {getattr(exc, 'user_message', None) or exc}")
        api.log_handled_exception("affiliate.payout_unknown_outcome", exc)
        return _note(api, payout, "Stripe has not confirmed this payout. The money stays reserved until it does.")
    _request_answered(api, payout)
    return _mark_sent(api, payout, str(_g(transfer, "id") or ""), owner_id)


def _request_answered(api, payout: dict) -> None:
    """Count a real answer, for the attempt it belongs to only. An answer that arrives after the payout
    has moved on is not counted, which leaves the guard closed for the full waiting time."""
    with api.get_db_connection() as conn:
        conn.execute(
            "UPDATE affiliate_payouts SET requests_answered = requests_answered + 1 WHERE id = ? AND attempts = ? AND claimed_at = ? AND requests_answered < requests_started",
            (int(payout["id"]), int(payout["attempts"]), payout["claimed_at"]),
        )
        conn.commit()


def send_payout(api, payout_id: int, owner_id: int) -> dict:
    """Transfer one approved payout to the partner's Stripe balance. Owner only; the caller checks that."""
    if not sending_enabled(api):
        raise ValueError("Sending payouts is switched off. Nothing was sent.")
    payout = get_payout(api, payout_id)
    if payout is None:
        raise ValueError("That payout no longer exists.")
    if payout["status"] == "processing":
        return payout  # Already with Stripe. A second click changes nothing; the Owner uses Check or Retry.
    if payout["status"] not in ("approved", "failed"):
        raise ValueError("This payout was already sent or canceled.")
    _require_no_request_running(payout, "sent again")   # A new key must never overlap an old request.
    if int(payout["livemode"]) != livemode(api):
        raise ValueError("This payout was approved in a different Stripe mode (test or live). Cancel it and approve again.")
    # Paused or ended partners are still owed what they already earned, so status is not checked here.
    account = connect_account(api, int(payout["affiliate_id"]))
    if not connect_ready(account):
        raise ValueError("This partner has not finished payout setup with Stripe yet.")
    api.configure_stripe()
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        current = _reserved_amount(conn, int(payout_id))
        if current != int(payout["amount"]):
            raise ValueError(
                f"The amount owed changed from {api.format_cents(payout['amount'], payout['currency'])} to "
                f"{api.format_cents(current, payout['currency'])} since approval (a refund or dispute). Cancel this payout and approve a new one."
            )
        # Claim exactly the state we examined, so two clicks cannot both send it.
        claimed = conn.execute(
            """UPDATE affiliate_payouts SET status = 'processing', destination_account = ?, platform_account = ?, sent_by = ?, claimed_at = ?,
                   failure_message = NULL, updated_at = ? WHERE id = ? AND status = ? AND attempts = ?""",
            (account["stripe_account_id"], api.get_stripe_account_id() or None, int(owner_id), timestamp, timestamp,
             int(payout_id), payout["status"], int(payout["attempts"])),
        ).rowcount
        conn.commit()
    if not claimed:
        return get_payout(api, payout_id)  # Another request claimed or changed it a moment ago.
    attempt = {**payout, "status": "processing", "destination_account": account["stripe_account_id"], "claimed_at": timestamp}
    return _request_transfer(api, attempt, owner_id)


def check_payout(api, payout_id: int, owner_id: int | None = None) -> dict:
    """Look for this payout's transfer at Stripe. It only looks: it never creates a transfer and never
    declares a payout unsent. A transfer that exists settles it (sent). Not finding one proves nothing,
    however long ago the request was made, so the payout stays as it is and its money stays reserved."""
    payout = get_payout(api, payout_id)
    if payout is None or payout["status"] not in ("processing", "failed"):
        return payout
    _require_same_stripe(api, payout, "check")
    api.configure_stripe()
    found = _transfer_exists(api, payout)
    if found:
        return _mark_sent(api, payout, found, owner_id)
    if payout["status"] == "processing":
        return _note(api, payout, "Stripe has not confirmed this payout yet. The money stays reserved.")
    return get_payout(api, payout_id)


def retry_payout(api, payout_id: int, owner_id: int) -> dict:
    """For a payout stuck in processing: repeat the same request to Stripe with the same idempotency key.

    Stripe replays its first answer for a key it has seen, so this cannot pay twice. It is refused
    while the first request could still be running, and once Stripe may have forgotten the key.
    """
    if not sending_enabled(api):
        raise ValueError("Sending payouts is switched off. Nothing was sent.")
    payout = get_payout(api, payout_id)
    if payout is None or payout["status"] != "processing":
        raise ValueError("Only a payout that is still sending can be retried.")
    _require_same_stripe(api, payout, "retry")
    age = _age_seconds(payout)
    if age < RETRY_AFTER_SECONDS:
        raise ValueError("The first request may still be running. Wait ten minutes from the send, then check again.")
    if age >= RETRY_UNTIL_HOURS * 3600:
        # Stripe keeps idempotency keys for about a day. Past that, repeating the request could pay twice.
        raise ValueError(
            "It is too long after the first request to repeat it safely. Check its status with Stripe; if Stripe has no "
            f"transfer {RESOLVE_AFTER_HOURS} hours after the request, the Owner can confirm it was not sent."
        )
    api.configure_stripe()
    return _request_transfer(api, payout, owner_id)


def confirm_not_sent(api, payout_id: int, owner_id: int, owner_confirmed: bool) -> dict:
    """The Owner's decision that an unresolved payout made no transfer, so it can be sent again or canceled.

    The system never reaches this conclusion by itself. It is only offered once the request is more
    than RESOLVE_AFTER_HOURS old (no request can still be outstanding and the old idempotency key is
    dead), Stripe lists no transfer for the payout, and the Owner states they have checked Stripe.
    It applies only to the attempt the Owner was looking at.
    """
    payout = get_payout(api, payout_id)
    if payout is None or payout["status"] != "processing":
        raise ValueError("Only a payout that is still sending can be confirmed as not sent.")
    if not owner_confirmed:
        raise ValueError("Tick the box to confirm you checked Stripe and found no transfer for this payout. Nothing was changed.")
    _require_same_stripe(api, payout, "resolve")
    _require_no_request_running(payout, "confirmed as not sent")
    if _age_seconds(payout) < RESOLVE_AFTER_HOURS * 3600:
        raise ValueError(f"This can only be confirmed {RESOLVE_AFTER_HOURS} hours after the request. Until then, use Check status or Retry.")
    api.configure_stripe()
    found = _transfer_exists(api, payout)
    if found:
        return _mark_sent(api, payout, found, owner_id)
    return _mark_not_sent(api, payout, "The Owner confirmed in Stripe that no transfer was made for this request.")


def handle_event(api, event_type: str, event_object: object) -> None:
    if event_type == "account.updated":
        store_account_state(api, event_object)
    elif event_type == "transfer.reversed":
        note_transfer_reversed(api, event_object)


# --- transfers Stripe reversed --------------------------------------------------------------

def _lock_payout(conn, payout_id: int) -> None:
    """Serialise everything that changes one payout's reversal ledger."""
    if conn.kind == "postgres":
        conn.execute("SELECT id FROM affiliate_payouts WHERE id = ? FOR UPDATE", (int(payout_id),))
    else:
        conn.execute("BEGIN IMMEDIATE")


def note_transfer_reversed(api, transfer: object) -> int:
    """Record that some or all of a payout's transfer was taken back at Stripe. Returns how many reversals were new.

    A reversal is done by hand in Stripe, and what it means is not something this code can know: it
    may be undoing a mistake (the partner is still owed the money) or a deliberate take-back (they
    are not). So nothing about what the partner is owed changes here. The reversal is recorded, the
    "sent" totals stop counting it, and the Owner decides (decide_reversal).

    The ledger is bounded by one number: the most Stripe has ever told us was reversed for this
    transfer (never more than the transfer itself). Every row carries the part of that number it
    stands for, and the rows always add up to exactly that number:

    - Amounts the Owner has already decided are never changed.
    - What is left is given to Stripe's own reversals that we know by id, up to each one's amount.
    - Anything Stripe has reported only as a total sits on one "not itemised yet" row.

    So when the itemised list arrives after a total-only event, the itemised rows take over that
    amount instead of adding to it, and an amount decided before the details arrived cannot be
    decided a second time. Events can arrive in any order, repeated, or at once.
    """
    transfer_id = str(_g(transfer, "id") or "")
    if not transfer_id:
        return 0
    with api.get_db_connection() as conn:
        found = conn.execute("SELECT id FROM affiliate_payouts WHERE stripe_transfer_id = ?", (transfer_id,)).fetchone()
    if found is None:
        return 0   # Not a transfer this app made.
    payout_id = int(found["id"])
    listed = [(str(_g(item, "id")), max(0, int(_g(item, "amount") or 0))) for item in (_g(transfer, "reversals", "data") or []) if str(_g(item, "id") or "")]
    timestamp = api.timestamp_now()
    inserted = 0
    with api.get_db_connection() as conn:
        _lock_payout(conn, payout_id)
        payout = dict(conn.execute("SELECT * FROM affiliate_payouts WHERE id = ?", (payout_id,)).fetchone())
        for reversal_id, amount in listed:
            inserted += conn.execute(
                """INSERT INTO affiliate_transfer_reversals (stripe_reversal_id, payout_id, amount, stripe_amount, currency, created_at)
                   VALUES (?, ?, 0, ?, ?, ?) ON CONFLICT (stripe_reversal_id) DO NOTHING""",
                (reversal_id, payout_id, amount, str(payout["currency"]), timestamp),
            ).rowcount
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM affiliate_transfer_reversals WHERE payout_id = ? ORDER BY created_at, stripe_reversal_id", (payout_id,),
        ).fetchall()]
        itemised = sum(int(row["stripe_amount"]) for row in rows if row["stripe_amount"] is not None)
        # The most Stripe has ever reported, by total or by itemised reversals, capped at the transfer.
        total = min(int(payout["amount"]), max(int(payout["reversed_amount"] or 0), int(_g(transfer, "amount_reversed") or 0), itemised))
        remaining = max(0, total - sum(int(row["amount"]) for row in rows if row["decision"] is not None))
        for row in rows:
            if row["decision"] is None and row["stripe_amount"] is not None:
                share = min(int(row["stripe_amount"]), remaining)
                remaining -= share
                if share != int(row["amount"]):
                    conn.execute("UPDATE affiliate_transfer_reversals SET amount = ? WHERE stripe_reversal_id = ? AND decision IS NULL", (share, row["stripe_reversal_id"]))
        open_total = next((row for row in rows if row["decision"] is None and row["stripe_amount"] is None), None)
        if open_total is not None:
            if remaining != int(open_total["amount"]):
                conn.execute("UPDATE affiliate_transfer_reversals SET amount = ? WHERE stripe_reversal_id = ? AND decision IS NULL", (remaining, open_total["stripe_reversal_id"]))
        elif remaining > 0:
            number = 1 + sum(1 for row in rows if row["stripe_amount"] is None)
            inserted += conn.execute(
                """INSERT INTO affiliate_transfer_reversals (stripe_reversal_id, payout_id, amount, stripe_amount, currency, created_at)
                   VALUES (?, ?, ?, NULL, ?, ?) ON CONFLICT (stripe_reversal_id) DO NOTHING""",
                (f"{transfer_id}:not-itemised:{number}", payout_id, remaining, str(payout["currency"]), timestamp),
            ).rowcount
        changed = total != int(payout["reversed_amount"] or 0)
        if changed:
            conn.execute("UPDATE affiliate_payouts SET reversed_amount = ?, updated_at = ? WHERE id = ?", (total, timestamp, payout_id))
        conn.commit()
    if changed:
        api.emit_application_log("affiliate.payout_needs_review", payout_id=payout_id, note="Stripe reversed part or all of this transfer.")
    return inserted


def decide_reversal(api, reversal_id: str, owner_id: int, decision: str) -> dict:
    """The Owner's decision about one reversal, made once.

    payable_again: the money is owed to the partner again and joins their next payout.
    kept:          the take-back was intended; nothing more is owed.

    The amount decided is the row's share of the reversed total at this moment, read under the same
    lock that note_transfer_reversed takes, and fixed from then on.
    """
    if decision not in ("payable_again", "kept"):
        raise ValueError("Choose whether this money is owed again or was taken back on purpose.")
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        located = conn.execute("SELECT payout_id FROM affiliate_transfer_reversals WHERE stripe_reversal_id = ?", (str(reversal_id),)).fetchone()
    if located is None:
        raise ValueError("That reversal was already decided, or no longer exists. Nothing was changed.")
    with api.get_db_connection() as conn:
        _lock_payout(conn, int(located["payout_id"]))
        claimed = conn.execute(
            "UPDATE affiliate_transfer_reversals SET decision = ?, decided_by = ?, decided_at = ? WHERE stripe_reversal_id = ? AND decision IS NULL AND amount > 0",
            (decision, int(owner_id), timestamp, str(reversal_id)),
        ).rowcount
        if not claimed:
            conn.rollback()
            raise ValueError("That reversal was already decided, or no longer exists. Nothing was changed.")
        reversal = dict(conn.execute("SELECT * FROM affiliate_transfer_reversals WHERE stripe_reversal_id = ?", (str(reversal_id),)).fetchone())
        if decision == "payable_again":
            payout = conn.execute("SELECT affiliate_id FROM affiliate_payouts WHERE id = ?", (int(reversal["payout_id"]),)).fetchone()
            first = conn.execute(
                "SELECT commission_id FROM affiliate_payout_items WHERE payout_id = ? AND commission_id IS NOT NULL ORDER BY id LIMIT 1", (int(reversal["payout_id"]),),
            ).fetchone()
            if payout is None or first is None:
                conn.rollback()
                raise ValueError("This payout has no commissions on record to attach the money to. Nothing was changed.")
            conn.execute(
                """INSERT INTO affiliate_adjustments (commission_id, affiliate_id, kind, amount, currency, stripe_object_id, after_payout, created_at)
                   VALUES (?, ?, 'transfer_reversed', ?, ?, ?, 1, ?)""",
                (int(first["commission_id"]), int(payout["affiliate_id"]), int(reversal["amount"]), str(reversal["currency"]), str(reversal_id), timestamp),
            )
            adjustment = conn.execute(
                "SELECT id FROM affiliate_adjustments WHERE kind = 'transfer_reversed' AND stripe_object_id = ? ORDER BY id DESC LIMIT 1", (str(reversal_id),),
            ).fetchone()
            conn.execute("UPDATE affiliate_transfer_reversals SET adjustment_id = ? WHERE stripe_reversal_id = ?", (int(adjustment["id"]), str(reversal_id)))
        conn.commit()
    with api.get_db_connection() as conn:
        return dict(conn.execute("SELECT * FROM affiliate_transfer_reversals WHERE stripe_reversal_id = ?", (str(reversal_id),)).fetchone())


# --- events about partners' own Stripe accounts (the Connect webhook) -----------------------

BANK_PAYOUT_EVENTS = ("payout.created", "payout.updated", "payout.paid", "payout.failed", "payout.canceled")
BANK_PAYOUT_LABELS = {
    "pending": "On its way to the bank",
    "in_transit": "On its way to the bank",
    "paid": "Paid to the bank",
    "failed": "The bank did not accept it",
    "canceled": "Canceled by Stripe",
}


def handle_connect_event(api, event: object) -> str:
    """An event about one partner's Stripe account. Returns handled, ignored or stale.

    Only accounts this app created are touched, and the account an event is about is taken from the
    event itself, which Stripe signed. Nothing here moves money or changes what a partner is owed.
    """
    account_id = str(_g(event, "account") or "")
    event_type = str(_g(event, "type") or "")
    event_object = _g(event, "data", "object")
    if not account_id or event_object is None:
        return "ignored"
    with api.get_db_connection() as conn:
        ours = conn.execute("SELECT * FROM affiliate_connect_accounts WHERE stripe_account_id = ?", (account_id,)).fetchone()
    if ours is None:
        return "ignored"
    ours = dict(ours)
    if event_type == "account.updated":
        if str(_g(event_object, "id") or "") != account_id:
            return "ignored"
        return "handled" if store_account_state(api, event_object) else "ignored"
    if event_type == "account.application.deauthorized":
        with api.get_db_connection() as conn:
            conn.execute(
                "UPDATE affiliate_connect_accounts SET transfers_active = 0, payouts_enabled = 0, disabled_reason = 'disconnected', updated_at = ? WHERE stripe_account_id = ?",
                (api.timestamp_now(), account_id),
            )
            conn.commit()
        return "handled"
    if event_type in BANK_PAYOUT_EVENTS:
        payout_id = str(_g(event_object, "id") or "")
        if not payout_id:
            return "ignored"
        created = int(_g(event, "created") or 0)
        arrival = _g(event_object, "arrival_date")
        timestamp = api.timestamp_now()
        values = (
            payout_id, account_id, int(ours["affiliate_id"]), int(ours["livemode"]), int(_g(event_object, "amount") or 0),
            str(_g(event_object, "currency") or "usd").upper(), str(_g(event_object, "status") or "pending"),
            datetime.fromtimestamp(int(arrival)).date().isoformat() if arrival else None,
            str(_g(event_object, "failure_code") or "") or None, str(_g(event_object, "failure_message") or "")[:300] or None,
            created, timestamp, timestamp,
        )
        with api.get_db_connection() as conn:
            # Events can arrive out of order. An older one never overwrites a newer one.
            changed = conn.execute(
                """INSERT INTO affiliate_bank_payouts (stripe_payout_id, stripe_account_id, affiliate_id, livemode, amount, currency, status,
                       arrival_date, failure_code, failure_message, event_created, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (stripe_payout_id) DO UPDATE SET amount = excluded.amount, status = excluded.status,
                       arrival_date = excluded.arrival_date, failure_code = excluded.failure_code, failure_message = excluded.failure_message,
                       event_created = excluded.event_created, updated_at = excluded.updated_at
                   WHERE affiliate_bank_payouts.stripe_account_id = excluded.stripe_account_id
                     AND COALESCE(affiliate_bank_payouts.event_created, 0) <= excluded.event_created""",
                values,
            ).rowcount
            conn.commit()
        return "handled" if changed else "stale"
    return "ignored"


def bank_payouts(api, affiliate_id: int, limit: int = 10) -> list[dict]:
    """Stripe's payments from this partner's Stripe balance to their bank, newest first."""
    with api.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM affiliate_bank_payouts WHERE affiliate_id = ? AND livemode = ? ORDER BY created_at DESC, stripe_payout_id DESC LIMIT ?",
            (int(affiliate_id), livemode(api), int(limit)),
        ).fetchall()]
    for row in rows:
        row["status_label"] = BANK_PAYOUT_LABELS.get(str(row["status"]), str(row["status"]).replace("_", " ").capitalize())
    return rows
