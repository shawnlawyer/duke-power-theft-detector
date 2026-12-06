"""Affiliate payouts: Stripe Connect setup for partners and an owner-approved payout ledger.

Safety rules this module enforces
- Nothing is ever sent automatically. The Owner approves a payout, then sends it, one at a time.
- Sending is off unless POWER_AFFILIATE_PAYOUTS_ENABLED=1; partner bank setup is off unless
  POWER_AFFILIATE_CONNECT_ENABLED=1. Both default to off.
- A commission can belong to at most one payout (affiliate_commissions.payout_id), reserved in the
  same transaction that creates the payout, so double clicks or two browsers cannot pay twice.
- The amount is recomputed from the ledger right before sending. If a refund or dispute changed it
  since approval, the payout is refused and must be approved again.
- A payout leaves "processing" only on proof: Stripe returned the transfer (sent), Stripe refused
  the request (failed), a transfer for the payout's transfer group was found (sent), or more than a
  day has passed with no transfer at Stripe (failed). Not finding a transfer while a request could
  still be outstanding proves nothing, so the money stays reserved: no cancel, no new payout.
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
RESOLVE_AFTER_HOURS = 25      # Past this, no request can be outstanding and a missing transfer means none was made.
STATUS_LABELS = {
    "approved": "Approved, not sent yet",
    "processing": "Sending: not confirmed by Stripe yet, money stays reserved",
    "sent": "Sent to the partner's Stripe balance",
    "failed": "Not sent: Stripe refused it or has no transfer",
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
            claimed_at TEXT,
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
            "SELECT COALESCE(SUM(amount), 0) AS total FROM affiliate_payouts WHERE affiliate_id = ? AND UPPER(currency) = ? AND status = 'sent'",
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
        payouts.append(item)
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


def _transfer_exists(api, payout: dict) -> str:
    """The id of a Stripe transfer made for this payout, or ''. Finding one is proof; finding none is not."""
    listing = api.stripe.Transfer.list(transfer_group=str(payout["transfer_group"]), limit=5)
    for transfer in _g(listing, "data") or []:
        if not _g(transfer, "reversed"):
            return str(_g(transfer, "id") or "")
    return ""


def _age_seconds(payout: dict) -> float:
    claimed = str(payout.get("claimed_at") or "")
    if not claimed:
        return 0.0
    return (datetime.now() - datetime.fromisoformat(claimed)).total_seconds()


def cancel_payout(api, payout_id: int) -> dict:
    """Release an unsent payout's commissions back to the partner's ready balance.

    Only a payout Stripe has conclusively not paid can be canceled: one that was never sent to
    Stripe, or one Stripe refused. A payout whose outcome is unknown stays reserved.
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
        if int(payout["livemode"]) != livemode(api):
            raise ValueError("This payout was requested in a different Stripe mode (test or live). Switch back to that mode to cancel it.")
        api.configure_stripe()
        found = _transfer_exists(api, payout)
        if found:
            _mark_sent(api, payout, found, None)
            raise ValueError("Stripe shows this payout was sent, so it can't be canceled. It is now marked as sent.")
    with api.get_db_connection() as conn:
        updated = conn.execute(
            "UPDATE affiliate_payouts SET status = 'canceled', updated_at = ? WHERE id = ? AND status IN ('approved', 'failed')",
            (api.timestamp_now(), int(payout_id)),
        ).rowcount
        if not updated:
            conn.rollback()
            raise ValueError("This payout changed while you were canceling it. Reload the page and check its status.")
        conn.execute("UPDATE affiliate_commissions SET payout_id = NULL WHERE payout_id = ?", (int(payout_id),))
        conn.execute("UPDATE affiliate_adjustments SET payout_id = NULL WHERE payout_id = ?", (int(payout_id),))
        conn.commit()
    return get_payout(api, payout_id)


def _mark_sent(api, payout: dict, transfer_id: str, owner_id: int | None) -> dict:
    """Record that Stripe made the transfer. A transfer that exists is the truth, whatever we believed before."""
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        updated = conn.execute(
            """UPDATE affiliate_payouts SET status = 'sent', stripe_transfer_id = ?, sent_by = COALESCE(sent_by, ?), sent_at = ?,
                   failure_message = NULL, updated_at = ? WHERE id = ? AND status IN ('processing', 'failed')""",
            (transfer_id, owner_id, timestamp, timestamp, int(payout["id"])),
        ).rowcount
        if not updated:
            current = conn.execute("SELECT status, stripe_transfer_id FROM affiliate_payouts WHERE id = ?", (int(payout["id"]),)).fetchone()
            if current is not None and current["status"] == "canceled" and not current["stripe_transfer_id"]:
                # Should be impossible; if it ever happens, keep the evidence where the Owner will see it.
                conn.execute(
                    "UPDATE affiliate_payouts SET stripe_transfer_id = ?, failure_message = ?, updated_at = ? WHERE id = ?",
                    (transfer_id, "Stripe made this transfer after the payout was canceled. Review before paying this partner again.", timestamp, int(payout["id"])),
                )
                conn.commit()
                api.emit_application_log("affiliate.payout_transfer_after_cancel", payout_id=int(payout["id"]), transfer_id=transfer_id)
            else:
                conn.rollback()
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


def _mark_refused(api, payout: dict, message: str) -> dict:
    """Stripe answered this payout's request with a refusal, so no money moved. The next try gets a new key."""
    with api.get_db_connection() as conn:
        conn.execute(
            "UPDATE affiliate_payouts SET status = 'failed', attempts = attempts + 1, failure_message = ?, updated_at = ? WHERE id = ? AND status = 'processing'",
            (message[:300], api.timestamp_now(), int(payout["id"])),
        )
        conn.commit()
    return get_payout(api, int(payout["id"]))


def _note(api, payout: dict, message: str) -> dict:
    with api.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_payouts SET failure_message = ?, updated_at = ? WHERE id = ? AND status = 'processing'", (message[:300], api.timestamp_now(), int(payout["id"])))
        conn.commit()
    return get_payout(api, int(payout["id"]))


def _request_transfer(api, payout: dict, owner_id: int | None) -> dict:
    """Ask Stripe to make this payout's transfer, with the payout's own idempotency key.

    Outcomes:
    - Stripe returns the transfer            -> sent.
    - Stripe refuses the request (4xx body)  -> failed. Conclusive: this key made no transfer.
    - anything else (timeout, 5xx, "a request with this key is still in progress", bad credentials)
                                             -> stays processing. We do not know, so nothing is released.
    Repeating the request with the same key is safe while Stripe remembers the key: it replays the
    first answer instead of paying again.
    """
    stripe = api.stripe
    refusal = getattr(getattr(stripe, "error", stripe), "InvalidRequestError", None)
    try:
        transfer = stripe.Transfer.create(
            amount=int(payout["amount"]), currency=str(payout["currency"]).lower(), destination=str(payout["destination_account"]),
            transfer_group=str(payout["transfer_group"]),
            description="Home Energy Watch affiliate commissions",
            metadata={"project": "home-energy-watch", "affiliate_payout_id": str(payout["id"]), "affiliate_id": str(payout["affiliate_id"])},
            idempotency_key=f"{payout['transfer_group']}-{payout['attempts']}",
        )
    except Exception as exc:
        if refusal is not None and isinstance(exc, refusal):
            return _mark_refused(api, payout, str(getattr(exc, "user_message", None) or exc))
        api.log_handled_exception("affiliate.payout_unknown_outcome", exc)
        return _note(api, payout, "Stripe has not confirmed this payout. The money stays reserved until it does.")
    return _mark_sent(api, payout, str(_g(transfer, "id") or ""), owner_id)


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
    if int(payout["livemode"]) != livemode(api):
        raise ValueError("This payout was approved in a different Stripe mode (test or live). Cancel it and approve again.")
    # Paused or ended partners are still owed what they already earned, so status is not checked here.
    account = connect_account(api, int(payout["affiliate_id"]))
    if not connect_ready(account):
        raise ValueError("This partner has not finished payout setup with Stripe yet.")
    api.configure_stripe()
    with api.get_db_connection() as conn:
        current = _reserved_amount(conn, int(payout_id))
        if current != int(payout["amount"]):
            raise ValueError(
                f"The amount owed changed from {api.format_cents(payout['amount'], payout['currency'])} to "
                f"{api.format_cents(current, payout['currency'])} since approval (a refund or dispute). Cancel this payout and approve a new one."
            )
        # Claim the payout so two clicks cannot both send it.
        timestamp = api.timestamp_now()
        claimed = conn.execute(
            """UPDATE affiliate_payouts SET status = 'processing', destination_account = ?, sent_by = ?, claimed_at = ?, failure_message = NULL, updated_at = ?
               WHERE id = ? AND status IN ('approved', 'failed')""",
            (account["stripe_account_id"], int(owner_id), timestamp, timestamp, int(payout_id)),
        ).rowcount
        conn.commit()
    if not claimed:
        return get_payout(api, payout_id)  # Another request claimed it a moment ago.
    return _request_transfer(api, get_payout(api, payout_id), owner_id)


def check_payout(api, payout_id: int, owner_id: int | None = None) -> dict:
    """Look for this payout's transfer at Stripe. Read-only at Stripe: it never creates a transfer.

    A transfer that exists settles it: sent. Not finding one proves nothing while a request could
    still be on its way or the transfer not yet listed, so the payout stays processing and reserved.
    Only once the last request is older than RESOLVE_AFTER_HOURS, when no request can still be
    outstanding, does "Stripe has no transfer" mean nothing was sent.
    """
    payout = get_payout(api, payout_id)
    if payout is None or payout["status"] not in ("processing", "failed"):
        return payout
    if int(payout["livemode"]) != livemode(api):
        raise ValueError("This payout was requested in a different Stripe mode (test or live). Switch back to that mode to check it.")
    api.configure_stripe()
    found = _transfer_exists(api, payout)
    if found:
        return _mark_sent(api, payout, found, owner_id)
    if payout["status"] == "failed":
        return payout
    if _age_seconds(payout) >= RESOLVE_AFTER_HOURS * 3600:
        return _mark_refused(api, payout, f"Stripe has no transfer for this payout {RESOLVE_AFTER_HOURS} hours after it was requested. Nothing was sent.")
    return _note(api, payout, "Stripe has not confirmed this payout yet. The money stays reserved.")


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
    if int(payout["livemode"]) != livemode(api):
        raise ValueError("This payout was requested in a different Stripe mode (test or live). Switch back to that mode to resolve it.")
    age = _age_seconds(payout)
    if age < RETRY_AFTER_SECONDS:
        raise ValueError("The first request may still be running. Wait ten minutes from the send, then check again.")
    api.configure_stripe()
    found = _transfer_exists(api, payout)
    if found:
        return _mark_sent(api, payout, found, owner_id)
    if age >= RETRY_UNTIL_HOURS * 3600:
        # Stripe keeps idempotency keys for about a day. Past that, repeating the request could pay twice.
        raise ValueError(
            f"It is too long after the first request to repeat it safely. Use Check status: after {RESOLVE_AFTER_HOURS} hours "
            "with no transfer at Stripe, the payout is confirmed as not sent and can be sent again."
        )
    return _request_transfer(api, payout, owner_id)


def handle_event(api, event_type: str, event_object: object) -> None:
    if event_type == "account.updated":
        store_account_state(api, event_object)
