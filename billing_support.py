"""The Admin billing view: who is paying for which electric account, and what needs attention.

One row per electric account, because that is what a subscription pays for. A login with several
electric accounts has several rows. Everything here is read from our own records; the only thing
that talks to Stripe is `refresh`, which reads one subscription and updates our copy of its status.

Nothing in this module charges, refunds, credits or cancels. Those are done in Stripe, and each row
links there.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

STATUS_LABELS = {
    "not_started": "No payment yet",
    "checkout_started": "Went to pay, did not finish",
    "active": "Active",
    "trialing": "Trial",
    "past_due": "Payment failed",
    "incomplete": "First payment not completed",
    "canceled": "Canceled",
}
UNFINISHED_CHECKOUT_AFTER_HOURS = 1
PERIOD_GRACE_DAYS = 2
PAGE_SIZE = 25


def ensure_tables(api, conn) -> None:
    if "stripe_checked_at" not in api.table_columns(conn, "customer_billing"):
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_checked_at TEXT")


def _parse(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _attention(row: dict, now: datetime) -> str:
    status = str(row["subscription_status"] or "")
    if status == "past_due":
        return "Stripe could not collect the last payment."
    if status == "incomplete":
        return "The first payment was never completed."
    if status == "checkout_started":
        updated = _parse(row["updated_at"])
        if updated and now - updated > timedelta(hours=UNFINISHED_CHECKOUT_AFTER_HOURS):
            return "Went to the payment page and did not finish."
        return ""
    if status in ("active", "trialing"):
        if not row["stripe_subscription_id"]:
            return "Marked active here, but there is no Stripe subscription on record."
        period_end = _parse(row["current_period_end"])
        if period_end and now - period_end > timedelta(days=PERIOD_GRACE_DAYS):
            return "The paid-through date has passed, so this status may be out of date. Check with Stripe."
    return ""


def stripe_dashboard_url(api, kind: str, stripe_id: str) -> str:
    if not stripe_id:
        return ""
    live = api.get_stripe_secret_key().startswith("sk_live_")
    return f"https://dashboard.stripe.com/{'' if live else 'test/'}{kind}/{stripe_id}"


def rows(api) -> list[dict]:
    with api.get_db_connection() as conn:
        records = [dict(row) for row in conn.execute(
            """SELECT b.account_id, b.customer_user_id, b.plan_id, b.subscription_status, b.checkout_session_id,
                      b.stripe_customer_id, b.stripe_subscription_id, b.stripe_amount_total, b.stripe_currency,
                      b.current_period_end, b.created_at, b.updated_at, b.stripe_checked_at,
                      u.email, u.full_name, a.account_number, a.display_name
               FROM customer_billing b
               JOIN customer_users u ON u.id = b.customer_user_id
               JOIN accounts a ON a.id = b.account_id
               ORDER BY b.updated_at DESC, b.account_id DESC"""
        ).fetchall()]
    now = datetime.now(timezone.utc)
    plans = {str(plan["id"]): plan for plan in api.list_billing_plans()}
    for row in records:
        status = str(row["subscription_status"] or "")
        row["status_label"] = STATUS_LABELS.get(status, status.replace("_", " ").capitalize() or "Unknown")
        row["attention"] = _attention(row, now)
        plan = plans.get(str(row["plan_id"]))
        row["plan_name"] = str(plan["name"]) if plan else str(row["plan_id"])
        row["plan_price"] = str(plan["price_label"]) if plan else ""
        row["customer_url"] = stripe_dashboard_url(api, "customers", str(row["stripe_customer_id"] or ""))
        row["subscription_url"] = stripe_dashboard_url(api, "subscriptions", str(row["stripe_subscription_id"] or ""))
        row["can_refresh"] = bool(row["stripe_subscription_id"] or row["checkout_session_id"])
    return records


def overview(api, search: str = "", show: str = "", page: int = 1) -> dict:
    everything = rows(api)
    counts: dict[str, int] = {}
    for row in everything:
        counts[row["status_label"]] = counts.get(row["status_label"], 0) + 1
    needle = (search or "").strip().casefold()
    listed = everything
    if needle:
        listed = [row for row in listed if needle in " ".join(
            str(row[name] or "") for name in ("email", "full_name", "account_number", "display_name", "stripe_customer_id", "stripe_subscription_id")
        ).casefold()]
    if show == "attention":
        listed = [row for row in listed if row["attention"]]
    elif show in STATUS_LABELS:
        listed = [row for row in listed if row["subscription_status"] == show]
    return {
        "page": api.paginate_list(listed, page, PAGE_SIZE),
        "counts": sorted(counts.items(), key=lambda item: -item[1]),
        "attention_total": sum(1 for row in everything if row["attention"]),
        "total": len(everything),
    }


def _period_end(api, subscription) -> str | None:
    value = api.extract_mapping_value(subscription, "current_period_end")
    if value in (None, ""):
        # Newer Stripe API versions report the period on the subscription's items.
        items = api.extract_mapping_value(api.extract_mapping_value(subscription, "items") or {}, "data") or []
        value = api.extract_mapping_value(items[0], "current_period_end") if items else None
    return api.normalize_stripe_timestamp(value) or None


def refresh(api, account_id: int) -> dict:
    """Read this account's subscription from Stripe and update our copy of its status.

    Reads only. Refuses to apply anything Stripe says belongs to a different login or account.
    Returns {"before": status, "after": status}.
    """
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM customer_billing WHERE account_id = ?", (int(account_id),)).fetchone()
    if row is None:
        raise ValueError("That electric account has no billing record.")
    billing = dict(row)
    before = str(billing["subscription_status"] or "")
    customer_user_id = int(billing["customer_user_id"])
    api.configure_stripe()
    subscription_id = str(billing.get("stripe_subscription_id") or "")
    checkout_session_id = str(billing.get("checkout_session_id") or "")
    if subscription_id:
        subscription = api.stripe.Subscription.retrieve(subscription_id)
        metadata = api.extract_mapping_value(subscription, "metadata") or {}
        _require_same_owner(metadata if isinstance(metadata, dict) else {}, customer_user_id, int(account_id), "", "subscription")
        api.upsert_customer_billing(
            customer_user_id,
            str(billing["plan_id"]),
            api.stripe_subscription_status_to_billing_status(str(api.extract_mapping_value(subscription, "status") or "")),
            account_id=int(account_id),
            stripe_customer_id=api.normalize_stripe_id(api.extract_mapping_value(subscription, "customer")) or None,
            stripe_subscription_id=subscription_id,
            current_period_end=_period_end(api, subscription),
        )
    elif checkout_session_id:
        session_obj = api.stripe.checkout.Session.retrieve(checkout_session_id, expand=["subscription", "payment_intent.charges", "invoice"])
        metadata = api.read_checkout_metadata(session_obj)
        _require_same_owner(metadata, customer_user_id, int(account_id), str(api.extract_mapping_value(session_obj, "client_reference_id") or ""), "checkout")
        if str(api.extract_mapping_value(session_obj, "payment_status") or "") in api.PAID_CHECKOUT_PAYMENT_STATUSES:
            customer_user = api.get_customer_user_by_id(customer_user_id)
            if customer_user is None:
                raise ValueError("The login for this billing record no longer exists.")
            api.apply_checkout_session_to_billing(customer_user, session_obj, int(account_id), str(billing["plan_id"]))
    else:
        raise ValueError("There is nothing at Stripe to check for this account yet.")
    with api.get_db_connection() as conn:
        conn.execute("UPDATE customer_billing SET stripe_checked_at = ? WHERE account_id = ?", (api.timestamp_now(), int(account_id)))
        conn.commit()
        after = conn.execute("SELECT subscription_status FROM customer_billing WHERE account_id = ?", (int(account_id),)).fetchone()
    return {"before": before, "after": str(after["subscription_status"] or "")}


def _require_same_owner(metadata: dict, customer_user_id: int, account_id: int, client_reference: str, what: str) -> None:
    owner = str(metadata.get("customer_user_id") or "")
    if client_reference and not client_reference.startswith("signup:") and not owner:
        owner = client_reference
    stated_account = str(metadata.get("account_id") or "")
    if (owner and owner != str(customer_user_id)) or (stated_account and stated_account != str(account_id)):
        raise ValueError(f"Stripe says that {what} belongs to a different login or electric account. Nothing was changed.")
