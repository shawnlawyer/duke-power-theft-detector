"""Affiliate commissions from Stripe payments: first payments, renewals, refunds and disputes.

Nothing here moves money. It keeps a ledger of what each partner has earned and what was
taken back, so a later payout step can pay exactly what is owed.

Design
- One commission per paid invoice (or per checkout for the first payment). A subscription's
  partner is remembered in affiliate_subscriptions, so renewals follow the subscription, not
  the customer: one customer can hold several subscriptions referred by different partners.
- Stripe can deliver events late, twice, or out of order. What Stripe says about a payment
  (refunded amount, dispute state, which invoice it paid) is stored in affiliate_payment_facts
  whenever it arrives; reconcile() then recomputes the commission from the facts. Because the
  facts are cumulative, replaying or reordering events gives the same result.
- A commission is never deleted. Take-backs are recorded as signed rows in
  affiliate_adjustments. Refund plus dispute can never take back more than was credited.
- A dispute the business wins reinstates the commission taken back for that dispute.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

# Dispute states where the customer's money is not (or is no longer) at risk.
DISPUTE_CLEARED_STATUSES = {"won", "warning_closed", "prevented"}
INVOICE_EVENTS = {"invoice.paid", "invoice.payment_succeeded"}
HANDLED_EVENT_PREFIXES = ("charge.dispute.",)
HANDLED_EVENTS = INVOICE_EVENTS | {"invoice_payment.paid", "charge.refunded", "charge.refund.updated"}


def ensure_tables(api, conn) -> None:
    numeric_type = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    columns = api.table_columns(conn, "affiliate_commissions")
    for name, definition in (
        ("stripe_invoice_id", "TEXT"),
        ("stripe_subscription_id", "TEXT"),
        ("stripe_payment_intent_id", "TEXT"),
        ("stripe_charge_id", "TEXT"),
        ("billing_reason", "TEXT"),
        ("refund_reversed", f"{numeric_type} NOT NULL DEFAULT 0"),
        ("dispute_reversed", f"{numeric_type} NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE affiliate_commissions ADD COLUMN {name} {definition}")
    # One commission per invoice, and one first-payment commission per subscription, even if
    # checkout completion and the invoice event race each other.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_affiliate_commissions_invoice ON affiliate_commissions (stripe_invoice_id) WHERE stripe_invoice_id IS NOT NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_affiliate_commissions_first_payment ON affiliate_commissions (stripe_subscription_id) WHERE billing_reason = 'subscription_create'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_affiliate_commissions_payment_intent ON affiliate_commissions (stripe_payment_intent_id)")
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_subscriptions (
            stripe_subscription_id TEXT PRIMARY KEY, affiliate_id {numeric_type} NOT NULL,
            customer_user_id {numeric_type}, account_id {numeric_type}, source_tag TEXT, created_at TEXT NOT NULL,
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_payment_facts (
            payment_intent_id TEXT PRIMARY KEY, invoice_id TEXT, charge_id TEXT,
            charge_amount {numeric_type}, amount_refunded {numeric_type} NOT NULL DEFAULT 0, refund_event_created {numeric_type},
            dispute_id TEXT, dispute_amount {numeric_type} NOT NULL DEFAULT 0, dispute_status TEXT, dispute_event_created {numeric_type},
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_affiliate_payment_facts_invoice ON affiliate_payment_facts (invoice_id)")
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_adjustments (
            id {id_type}, commission_id {numeric_type} NOT NULL, affiliate_id {numeric_type} NOT NULL,
            kind TEXT NOT NULL, amount {numeric_type} NOT NULL, currency TEXT NOT NULL,
            stripe_object_id TEXT, after_payout INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            FOREIGN KEY(commission_id) REFERENCES affiliate_commissions(id),
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_affiliate_adjustments_commission ON affiliate_adjustments (commission_id)")


def commission_for(base_amount: int, percent: object) -> int:
    """Commission in minor units (cents), rounded half up."""
    exact = Decimal(int(base_amount)) * Decimal(str(percent)) / Decimal(100)
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def proportional(amount: int, part: int, whole: int) -> int:
    """amount * part / whole in minor units, rounded half up and never more than amount."""
    if whole <= 0 or part <= 0:
        return 0
    exact = Decimal(int(amount)) * Decimal(min(int(part), int(whole))) / Decimal(int(whole))
    return min(int(amount), int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP)))


def _get(obj: object, *path: str) -> object:
    for key in path:
        obj = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
        if obj is None:
            return None
    return obj


def _int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def remember_subscription(api, subscription_id: str, affiliate_id: int, customer_user_id: int | None, account_id: int | None, source_tag: str = "") -> None:
    """Record which partner referred a subscription. The first record stands."""
    if not subscription_id:
        return
    with api.get_db_connection() as conn:
        conn.execute(
            """INSERT INTO affiliate_subscriptions (stripe_subscription_id, affiliate_id, customer_user_id, account_id, source_tag, created_at)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (stripe_subscription_id) DO NOTHING""",
            (subscription_id, int(affiliate_id), customer_user_id, account_id, api.clean_referral_tag(source_tag) or None, api.timestamp_now()),
        )
        conn.commit()


def record_commission(
    api, affiliate: dict[str, object], event_id: str, customer_user_id: int | None, gross_amount: int, currency: str,
    reference: str | None = None, source_tag: str = "", *, invoice_id: str = "", subscription_id: str = "",
    payment_intent_id: str = "", account_id: int | None = None, billing_reason: str = "",
) -> int | None:
    """Credit one payment to a partner. Returns the commission id, or None when nothing is due.

    Safe to call again for the same payment from another event: the invoice, the first payment
    of a subscription and the event id are each credited at most once.
    """
    if int(gross_amount or 0) <= 0:
        return None  # No commission on $0 payments.
    if str(affiliate.get("status") or "active") != "active":
        return None  # Paused or ended partners earn nothing new.
    percent = float(affiliate.get("commission_percent") or 0)
    amount = commission_for(int(gross_amount), percent)
    timestamp = api.timestamp_now()
    invoice_id = invoice_id or None
    subscription_id = subscription_id or None
    payment_intent_id = payment_intent_id or (reference if str(reference or "").startswith("pi_") else None)
    billing_reason = billing_reason or None
    with api.get_db_connection() as conn:
        if customer_user_id is not None:
            customer = conn.execute("SELECT email FROM customer_users WHERE id = ?", (customer_user_id,)).fetchone()
            if customer is not None and api.normalize_email_identity(customer["email"]) == api.normalize_email_identity(affiliate.get("email")):
                return None  # No self-referrals, including the same mailbox written another way.
        existing = None
        if invoice_id:
            existing = conn.execute("SELECT id FROM affiliate_commissions WHERE stripe_invoice_id = ?", (invoice_id,)).fetchone()
        if existing is None and subscription_id and billing_reason == "subscription_create":
            # The first payment may already be credited from checkout (or from the invoice): fill in what this event knows.
            existing = conn.execute(
                "SELECT id FROM affiliate_commissions WHERE stripe_subscription_id = ? AND billing_reason = 'subscription_create'",
                (subscription_id,),
            ).fetchone()
        if existing is None:
            existing = conn.execute("SELECT id FROM affiliate_commissions WHERE stripe_event_id = ?", (event_id,)).fetchone()
        if existing is not None:
            conn.execute(
                """UPDATE affiliate_commissions SET stripe_invoice_id = COALESCE(stripe_invoice_id, ?),
                       stripe_subscription_id = COALESCE(stripe_subscription_id, ?),
                       stripe_payment_intent_id = COALESCE(stripe_payment_intent_id, ?), updated_at = ? WHERE id = ?""",
                (invoice_id, subscription_id, payment_intent_id, timestamp, existing["id"]),
            )
            conn.commit()
            commission_id = int(existing["id"])
        else:
            conn.execute(
                """INSERT INTO affiliate_commissions (affiliate_id, customer_user_id, account_id, stripe_event_id, stripe_reference,
                       gross_amount, commission_percent, commission_amount, currency, status, source_tag,
                       stripe_invoice_id, stripe_subscription_id, stripe_payment_intent_id, billing_reason, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                (affiliate["id"], customer_user_id, account_id, event_id, reference, int(gross_amount), percent, amount, currency.upper(),
                 api.clean_referral_tag(source_tag) or None, invoice_id, subscription_id, payment_intent_id, billing_reason, timestamp, timestamp),
            )
            conn.commit()
            row = conn.execute("SELECT id FROM affiliate_commissions WHERE stripe_event_id = ?", (event_id,)).fetchone()
            if row is None and invoice_id:
                row = conn.execute("SELECT id FROM affiliate_commissions WHERE stripe_invoice_id = ?", (invoice_id,)).fetchone()
            if row is None and subscription_id:
                row = conn.execute("SELECT id FROM affiliate_commissions WHERE stripe_subscription_id = ? AND billing_reason = 'subscription_create'", (subscription_id,)).fetchone()
            if row is None:
                return None
            commission_id = int(row["id"])
    if subscription_id:
        remember_subscription(api, subscription_id, int(affiliate["id"]), customer_user_id, account_id, source_tag)
    reconcile(api, commission_id)
    return commission_id


def _invoice_subscription(invoice: object) -> tuple[str, dict]:
    """(subscription id, subscription metadata snapshot) for both current and older invoice shapes."""
    subscription = _get(invoice, "parent", "subscription_details", "subscription") or _get(invoice, "subscription")
    metadata = _get(invoice, "parent", "subscription_details", "metadata") or _get(invoice, "subscription_details", "metadata") or {}
    subscription_id = subscription if isinstance(subscription, str) else str(_get(subscription, "id") or "")
    return subscription_id, dict(metadata) if isinstance(metadata, dict) else {}


def _invoice_payment_intent(invoice: object) -> str:
    direct = _get(invoice, "payment_intent")
    if direct:
        return direct if isinstance(direct, str) else str(_get(direct, "id") or "")
    for payment in _get(invoice, "payments", "data") or []:
        intent = _get(payment, "payment", "payment_intent")
        if intent:
            return intent if isinstance(intent, str) else str(_get(intent, "id") or "")
    return ""


def _commission_base(api, invoice: object) -> int:
    """What the commission percentage applies to. Default: what the customer paid, less any sales tax
    (tax is passed on to the state, so it is not revenue). POWER_AFFILIATE_COMMISSION_BASE=paid includes tax."""
    paid = _int(_get(invoice, "amount_paid"))
    if (api.os.getenv("POWER_AFFILIATE_COMMISSION_BASE") or "paid_less_tax").strip().lower() != "paid":
        taxes = _get(invoice, "total_taxes")
        tax = sum(_int(_get(item, "amount")) for item in taxes) if isinstance(taxes, list) else _int(_get(invoice, "tax"))
        return max(0, paid - tax)
    return paid


def session_base(api, session: object, amount_total: int) -> int:
    """The same base for a first payment recorded from its checkout session."""
    if (api.os.getenv("POWER_AFFILIATE_COMMISSION_BASE") or "paid_less_tax").strip().lower() == "paid":
        return int(amount_total)
    return max(0, int(amount_total) - _int(_get(session, "total_details", "amount_tax")))


def handle_invoice_paid(api, invoice: object) -> int | None:
    invoice_id = str(_get(invoice, "id") or "")
    if not invoice_id or str(_get(invoice, "status") or "paid") != "paid":
        return None
    subscription_id, metadata = _invoice_subscription(invoice)
    if not subscription_id:
        return None  # Only subscription payments earn commission.
    payment_intent_id = _invoice_payment_intent(invoice)
    if payment_intent_id:
        note_invoice_payment(api, invoice_id, payment_intent_id, reconcile_now=False)
    with api.get_db_connection() as conn:
        link = conn.execute("SELECT * FROM affiliate_subscriptions WHERE stripe_subscription_id = ?", (subscription_id,)).fetchone()
    customer_user_id = int(metadata["customer_user_id"]) if str(metadata.get("customer_user_id") or "").isdigit() else None
    account_id = int(metadata["account_id"]) if str(metadata.get("account_id") or "").isdigit() else None
    source_tag = str(metadata.get("affiliate_tag") or "")
    if link is not None:
        affiliate = api.get_affiliate(int(link["affiliate_id"]))
        customer_user_id = link["customer_user_id"] if link["customer_user_id"] is not None else customer_user_id
        account_id = link["account_id"] if link["account_id"] is not None else account_id
        source_tag = str(link["source_tag"] or "")
    else:
        # First sight of this subscription: the referral recorded on it at checkout decides.
        affiliate = api.get_affiliate_by_slug(str(metadata.get("affiliate_slug") or ""))
    if affiliate is None:
        return None
    return record_commission(
        api, affiliate, f"invoice:{invoice_id}", customer_user_id, _commission_base(api, invoice),
        str(_get(invoice, "currency") or "usd"), payment_intent_id or invoice_id, source_tag,
        invoice_id=invoice_id, subscription_id=subscription_id, payment_intent_id=payment_intent_id,
        account_id=account_id, billing_reason=str(_get(invoice, "billing_reason") or ""),
    )


def _upsert_fact(api, payment_intent_id: str, **fields) -> None:
    if not payment_intent_id:
        return
    with api.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO affiliate_payment_facts (payment_intent_id, updated_at) VALUES (?, ?) ON CONFLICT (payment_intent_id) DO NOTHING",
            (payment_intent_id, api.timestamp_now()),
        )
        if fields:
            assignments = ", ".join(f"{name} = ?" for name in fields)
            conn.execute(
                f"UPDATE affiliate_payment_facts SET {assignments}, updated_at = ? WHERE payment_intent_id = ?",
                (*fields.values(), api.timestamp_now(), payment_intent_id),
            )
        conn.commit()


def _fact(api, payment_intent_id: str):
    with api.get_db_connection() as conn:
        return conn.execute("SELECT * FROM affiliate_payment_facts WHERE payment_intent_id = ?", (payment_intent_id,)).fetchone()


def note_invoice_payment(api, invoice_id: str, payment_intent_id: str, charge_id: str = "", reconcile_now: bool = True) -> None:
    """Remember which payment paid which invoice, so refunds on the payment find the commission."""
    if not invoice_id or not payment_intent_id:
        return
    fields = {"invoice_id": invoice_id}
    if charge_id:
        fields["charge_id"] = charge_id
    _upsert_fact(api, payment_intent_id, **fields)
    if reconcile_now:
        reconcile_payment(api, payment_intent_id)


def note_refund(api, charge: object, event_created: int) -> None:
    payment_intent = _get(charge, "payment_intent")
    payment_intent_id = payment_intent if isinstance(payment_intent, str) else str(_get(payment_intent, "id") or "")
    if not payment_intent_id:
        return
    existing = _fact(api, payment_intent_id)
    if existing is not None and existing["refund_event_created"] is not None and int(existing["refund_event_created"]) > int(event_created):
        return  # An older delivery arriving late must not undo newer information.
    _upsert_fact(
        api, payment_intent_id, charge_id=str(_get(charge, "id") or "") or None, charge_amount=_int(_get(charge, "amount")),
        amount_refunded=_int(_get(charge, "amount_refunded")), refund_event_created=int(event_created),
    )
    reconcile_payment(api, payment_intent_id)


def note_dispute(api, dispute: object, event_created: int) -> None:
    payment_intent = _get(dispute, "payment_intent")
    payment_intent_id = payment_intent if isinstance(payment_intent, str) else str(_get(payment_intent, "id") or "")
    if not payment_intent_id:
        return
    existing = _fact(api, payment_intent_id)
    if existing is not None and existing["dispute_event_created"] is not None and int(existing["dispute_event_created"]) > int(event_created):
        return
    charge = _get(dispute, "charge")
    fields = {
        "dispute_id": str(_get(dispute, "id") or "") or None, "dispute_amount": _int(_get(dispute, "amount")),
        "dispute_status": str(_get(dispute, "status") or ""), "dispute_event_created": int(event_created),
    }
    charge_id = charge if isinstance(charge, str) else str(_get(charge, "id") or "")
    if charge_id:
        fields["charge_id"] = charge_id
    _upsert_fact(api, payment_intent_id, **fields)
    reconcile_payment(api, payment_intent_id)


def reconcile_payment(api, payment_intent_id: str) -> None:
    fact = _fact(api, payment_intent_id)
    if fact is None:
        return
    with api.get_db_connection() as conn:
        rows = conn.execute("SELECT id FROM affiliate_commissions WHERE stripe_payment_intent_id = ?", (payment_intent_id,)).fetchall()
        if not rows and fact["invoice_id"]:
            rows = conn.execute("SELECT id FROM affiliate_commissions WHERE stripe_invoice_id = ?", (fact["invoice_id"],)).fetchall()
    for row in rows:
        reconcile(api, int(row["id"]))


def reconcile(api, commission_id: int) -> None:
    """Bring one commission in line with everything Stripe has said about its payment."""
    for _ in range(3):  # Retry if another delivery changed the row meanwhile.
        with api.get_db_connection() as conn:
            commission = conn.execute("SELECT * FROM affiliate_commissions WHERE id = ?", (int(commission_id),)).fetchone()
            if commission is None:
                return
            fact = None
            if commission["stripe_payment_intent_id"]:
                fact = conn.execute("SELECT * FROM affiliate_payment_facts WHERE payment_intent_id = ?", (commission["stripe_payment_intent_id"],)).fetchone()
            if fact is None and commission["stripe_invoice_id"]:
                fact = conn.execute("SELECT * FROM affiliate_payment_facts WHERE invoice_id = ?", (commission["stripe_invoice_id"],)).fetchone()
            if fact is None:
                return
            credited = int(commission["commission_amount"] or 0)
            charge_amount = _int(fact["charge_amount"]) or int(commission["gross_amount"] or 0)
            refund_target = proportional(credited, _int(fact["amount_refunded"]), charge_amount)
            dispute_open = bool(fact["dispute_id"]) and str(fact["dispute_status"] or "") not in DISPUTE_CLEARED_STATUSES
            dispute_target = proportional(credited, _int(fact["dispute_amount"]), charge_amount) if dispute_open else 0
            dispute_target = min(dispute_target, credited - refund_target)  # Refund plus dispute never exceeds the credit.
            old_refund, old_dispute = int(commission["refund_reversed"] or 0), int(commission["dispute_reversed"] or 0)
            status = str(commission["status"] or "pending")
            new_status = status
            if status in ("pending", "approved") and refund_target + dispute_target >= credited and credited > 0:
                new_status = "reversed"
            elif status == "reversed" and refund_target + dispute_target < credited:
                new_status = "pending"  # A won dispute gives the commission back; it is held again like a new one.
            needs_link = not commission["stripe_payment_intent_id"] or (fact["charge_id"] and not commission["stripe_charge_id"])
            if (refund_target, dispute_target, new_status) == (old_refund, old_dispute, status) and not needs_link:
                return
            timestamp = api.timestamp_now()
            updated = conn.execute(
                """UPDATE affiliate_commissions SET refund_reversed = ?, dispute_reversed = ?, status = ?,
                       stripe_payment_intent_id = COALESCE(stripe_payment_intent_id, ?), stripe_charge_id = COALESCE(stripe_charge_id, ?), updated_at = ?
                   WHERE id = ? AND refund_reversed = ? AND dispute_reversed = ? AND status = ?""",
                (refund_target, dispute_target, new_status, fact["payment_intent_id"], fact["charge_id"], timestamp,
                 int(commission_id), old_refund, old_dispute, status),
            ).rowcount
            if not updated:
                conn.rollback()
                continue
            after_payout = 1 if status == "paid" else 0
            for kind, delta, reference in (
                ("refund", old_refund - refund_target, fact["charge_id"]),
                ("dispute" if dispute_target >= old_dispute else "dispute_won", old_dispute - dispute_target, fact["dispute_id"]),
            ):
                if delta:
                    conn.execute(
                        """INSERT INTO affiliate_adjustments (commission_id, affiliate_id, kind, amount, currency, stripe_object_id, after_payout, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (int(commission_id), int(commission["affiliate_id"]), kind, int(delta), str(commission["currency"]), reference, after_payout, timestamp),
                    )
            conn.commit()
            return


def handle_event(api, event_type: str, event_object: object, event: object) -> None:
    """Apply one verified Stripe event to the commission ledger. Unknown events are ignored."""
    created = _int(_get(event, "created"))
    if event_type in INVOICE_EVENTS:
        handle_invoice_paid(api, event_object)
    elif event_type == "invoice_payment.paid":
        invoice = _get(event_object, "invoice")
        intent = _get(event_object, "payment", "payment_intent")
        charge = _get(event_object, "payment", "charge")
        note_invoice_payment(
            api,
            invoice if isinstance(invoice, str) else str(_get(invoice, "id") or ""),
            intent if isinstance(intent, str) else str(_get(intent, "id") or ""),
            charge if isinstance(charge, str) else str(_get(charge, "id") or ""),
        )
    elif event_type == "charge.refunded":
        note_refund(api, event_object, created)
    elif event_type.startswith("charge.dispute."):
        note_dispute(api, event_object, created)


def net_amount(commission: dict) -> int:
    """What a commission is worth after refunds and disputes."""
    return max(0, int(commission.get("commission_amount") or 0) - int(commission.get("refund_reversed") or 0) - int(commission.get("dispute_reversed") or 0))
