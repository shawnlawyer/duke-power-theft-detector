"""Paid sign-ups that survive a closed browser.

A new customer pays before their account exists. The form they typed used to live only in their
browser's session cookie, so a customer who paid and never came back from Stripe (closed tab, lost
session, different device) had paid for an account that was never created.

This module keeps a server-side record of each sign-up that went to Stripe:

- `remember` stores the form, encrypted, next to the checkout session id when the visitor is sent
  to Stripe.
- `finalize` creates the account once Stripe itself confirms the checkout is paid. It is called
  from the Stripe webhook, from the customer's return page, from the Admin retry button and from
  the reconcile sweep, and it does the work exactly once however many of those run.
- Finishing a sign-up never signs anyone in. The new account is reached the normal way: the
  confirmation link or sign-in link emailed to the address that was typed on the form.

Proof of payment is always Stripe's own answer to a server-side lookup of the checkout session. A
URL parameter or a webhook body is only a hint about which session to look up.

Sign-ups that were never paid are not customers: their stored form is erased once Stripe confirms
the checkout can no longer be paid.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta

CLAIM_STALE_SECONDS = 300          # A finalize that has held its claim this long has crashed.
RECONCILE_AFTER_SECONDS = 600      # Give the webhook and the return page a head start.
UNPAID_KEEP_HOURS = 48             # Stripe checkout sessions expire after 24 hours.
RECONCILE_BATCH = 50
SIGNUP_EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")


class StillFinishing(RuntimeError):
    """Raised from the webhook so Stripe redelivers an event whose sign-up another request holds."""


def ensure_tables(api, conn) -> None:
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    numeric_type = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS pending_signups (
            id {id_type}, reference TEXT NOT NULL UNIQUE, checkout_session_id TEXT NOT NULL UNIQUE,
            sealed_payload TEXT, status TEXT NOT NULL DEFAULT 'started',
            payment_status TEXT, stripe_customer_id TEXT, stripe_subscription_id TEXT,
            customer_user_id {numeric_type}, account_id {numeric_type},
            attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, claimed_at TEXT,
            paid_at TEXT, completed_at TEXT, verification_sent_at TEXT, account_key TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
    """)
    if "account_key" not in api.table_columns(conn, "pending_signups"):
        conn.execute("ALTER TABLE pending_signups ADD COLUMN account_key TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_signups_status ON pending_signups (status, created_at)")


def _g(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _ago(seconds: float) -> str:
    return (datetime.now() - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def get_by_session(api, checkout_session_id: str) -> dict | None:
    if not checkout_session_id:
        return None
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM pending_signups WHERE checkout_session_id = ?", (str(checkout_session_id),)).fetchone()
    return dict(row) if row is not None else None


def get_by_id(api, signup_id: int) -> dict | None:
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM pending_signups WHERE id = ?", (int(signup_id),)).fetchone()
    return dict(row) if row is not None else None


def account_key(api, account_number: str) -> str:
    """A keyed hash of the electric account number, so a paid sign-up can be found without storing the number in the clear."""
    normalized = (account_number or "").strip().casefold()
    return hmac.new(api.get_app_secret().encode("utf-8"), f"pending-signup-account:{normalized}".encode("utf-8"), hashlib.sha256).hexdigest()


def paid_for_account(api, account_number: str) -> bool:
    """True when someone has already paid to sign this electric account up and it is not finished yet."""
    if not (account_number or "").strip():
        return False
    with api.get_db_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM pending_signups WHERE account_key = ? AND status = 'paid' LIMIT 1", (account_key(api, account_number),),
        ).fetchone()
    return row is not None


def remember(api, pending: dict, checkout_session_id: str) -> None:
    """Store the sign-up form, encrypted, for the checkout the visitor is about to pay."""
    sealed = api.seal_secret_value(json.dumps(pending, sort_keys=True, separators=(",", ":")))
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        conn.execute(
            """INSERT INTO pending_signups (reference, checkout_session_id, sealed_payload, account_key, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'started', ?, ?)
               ON CONFLICT (checkout_session_id) DO UPDATE SET reference = excluded.reference, sealed_payload = excluded.sealed_payload,
                   account_key = excluded.account_key, updated_at = excluded.updated_at WHERE pending_signups.status = 'started'""",
            (str(pending["reference"]), str(checkout_session_id), sealed, account_key(api, str(pending["fields"].get("account_number") or "")), timestamp, timestamp),
        )
        conn.commit()


def _payload(api, row: dict) -> dict:
    sealed = row.get("sealed_payload")
    if not sealed:
        raise ValueError("The sign-up details for this payment are not stored, so the account has to be set up by hand.")
    payload = json.loads(api.unseal_secret_value(str(sealed)) or "")
    if not isinstance(payload, dict) or not isinstance(payload.get("fields"), dict):
        raise ValueError("The stored sign-up details could not be read.")
    return payload


def _load_checkout(api, row: dict):
    """Ask Stripe about this checkout. Returns (session, paid). The reference must be ours."""
    api.configure_stripe()
    session_obj = api.stripe.checkout.Session.retrieve(
        str(row["checkout_session_id"]), expand=["subscription", "payment_intent.charges", "invoice"],
    )
    owner = str(api.extract_mapping_value(session_obj, "client_reference_id") or "")
    if owner != api.SIGNUP_CHECKOUT_REFERENCE_PREFIX + str(row["reference"]):
        raise PermissionError("That payment belongs to a different sign-up.")
    paid = str(api.extract_mapping_value(session_obj, "payment_status") or "") in api.PAID_CHECKOUT_PAYMENT_STATUSES
    return session_obj, paid


def _claim(api, row: dict) -> bool:
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        claimed = conn.execute(
            """UPDATE pending_signups SET claimed_at = ?, attempts = attempts + 1, updated_at = ?
               WHERE id = ? AND status IN ('started', 'paid', 'expired') AND (claimed_at IS NULL OR claimed_at < ?)""",
            (timestamp, timestamp, int(row["id"]), _ago(CLAIM_STALE_SECONDS)),
        ).rowcount
        conn.commit()
    return bool(claimed)


def _release(api, row: dict, error: BaseException | None) -> None:
    message = None
    if error is not None:
        # A ValueError here was written for people to read. Anything else is recorded by type only.
        message = str(error)[:300] if isinstance(error, (ValueError, PermissionError)) else f"Unexpected error ({type(error).__name__})"
    with api.get_db_connection() as conn:
        # Never touches a sign-up that another attempt has finished in the meantime.
        conn.execute(
            "UPDATE pending_signups SET claimed_at = NULL, last_error = ?, updated_at = ? WHERE id = ? AND status <> 'completed'",
            (message, api.timestamp_now(), int(row["id"])),
        )
        conn.commit()


def _mark_paid(api, row: dict, session_obj) -> None:
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        conn.execute(
            """UPDATE pending_signups SET status = CASE WHEN status IN ('started', 'expired') THEN 'paid' ELSE status END,
                   payment_status = ?, stripe_customer_id = ?, stripe_subscription_id = ?, paid_at = COALESCE(paid_at, ?), updated_at = ?
               WHERE id = ?""",
            (
                str(api.extract_mapping_value(session_obj, "payment_status") or ""),
                api.normalize_stripe_id(api.extract_mapping_value(session_obj, "customer")) or None,
                api.normalize_stripe_id(api.extract_mapping_value(session_obj, "subscription")) or None,
                timestamp, timestamp, int(row["id"]),
            ),
        )
        conn.commit()


def _people(api, row: dict):
    customer_user = api.get_customer_user_by_id(int(row["customer_user_id"]))
    with api.get_db_connection() as conn:
        account_row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(row["account_id"]),)).fetchone()
    if customer_user is None or account_row is None:
        raise RuntimeError("The account created for this sign-up could not be loaded.")
    return customer_user, dict(account_row)


def result(status: str, row: dict | None = None, customer_user=None, account=None, error: BaseException | None = None) -> dict:
    return {"status": status, "row": row, "customer_user": customer_user, "account": account, "error": error}


def finalize(api, checkout_session_id: str, *, notify: bool = True, base_url: str | None = None) -> dict:
    """Create the account for a paid sign-up, once.

    Returns a result whose status is one of:
      completed  the account exists (now, or from an earlier call)
      unpaid     Stripe says this checkout is not paid; nothing was written
      busy       another request is finishing it right now
      failed     it is paid but could not be finished; the reason is on the row for the Admin list
      missing    we have no record of this checkout

    `notify` sends the new customer's confirmation email (once). The return page passes False and
    handles its own response.
    """
    row = get_by_session(api, checkout_session_id)
    if row is None:
        return result("missing")
    if row["status"] == "completed":
        try:
            customer_user, account = _people(api, row)
        except RuntimeError:
            return result("missing")   # Finished long ago and the account has since been removed.
        return result("completed", row, customer_user, account)
    if not _claim(api, row):
        return result("busy", row)
    try:
        session_obj, is_paid = _load_checkout(api, row)
        if not is_paid:
            _release(api, row, None)
            return result("unpaid", row)
        _mark_paid(api, row, session_obj)
        payload = _payload(api, row)
        fields = payload["fields"]
        plan_id = str(payload["plan_id"])
        row = get_by_id(api, int(row["id"]))
        if row.get("customer_user_id") and row.get("account_id"):
            customer_user, account = _people(api, row)   # An earlier attempt got this far.
        else:
            customer_user, account, _billing = api.create_customer_signup(
                email=str(fields.get("email") or ""),
                full_name=str(fields.get("full_name") or ""),
                account_number=str(fields.get("account_number") or ""),
                energy_company=str(payload["energy_company"]),
                meter_value=str(fields.get("meter_value") or ""),
                plan_id=plan_id,
                household_form=fields,
                accept_policies=True,
                confirm_account_authority=True,
                evidence_remote_hash=payload.get("evidence_remote_hash"),
                evidence_user_agent_hash=payload.get("evidence_user_agent_hash"),
                authenticated_customer_user_id=payload.get("authenticated_customer_user_id"),
                accepted_at=str(payload["accepted_at"]),
                pending_signup_reference=str(row["reference"]),
            )
        billing = api.apply_checkout_session_to_billing(customer_user, session_obj, int(account["id"]), plan_id)
        try:
            api.link_signup_subscription(customer_user, plan_id, int(account["id"]), session_obj)
        except Exception as exc:
            api.log_handled_exception("billing.signup_subscription_link_failed", exc)
        affiliate = api.get_affiliate_by_slug(str(payload.get("affiliate_slug") or ""))
        amount = api.extract_stripe_amount_total(session_obj)
        if affiliate is not None and amount is not None:
            api.record_affiliate_commission(
                affiliate,
                str(row["checkout_session_id"]),
                int(customer_user["id"]),
                api.affiliate_payments.session_base(api, session_obj, amount),
                api.extract_stripe_currency(session_obj) or "usd",
                api.resolve_stripe_payment_reference(session_obj),
                source_tag=str(payload.get("affiliate_tag") or ""),
                invoice_id=api.normalize_stripe_id(api.extract_mapping_value(session_obj, "invoice")),
                subscription_id=api.normalize_stripe_id(api.extract_mapping_value(session_obj, "subscription")),
                account_id=int(account["id"]),
                billing_reason="subscription_create" if api.extract_mapping_value(session_obj, "subscription") else "",
            )
        api.record_signup_events(customer_user, account, billing)
        api.record_audit_event(
            "billing.signup_paid",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=str(account["account_number"]),
            target_type="stripe_checkout_session",
            target_id=str(row["checkout_session_id"]),
            metadata={"plan_id": plan_id},
        )
        timestamp = api.timestamp_now()
        with api.get_db_connection() as conn:
            # The form is no longer needed once the account exists.
            conn.execute(
                "UPDATE pending_signups SET status = 'completed', claimed_at = NULL, last_error = NULL, sealed_payload = NULL, completed_at = ?, updated_at = ? WHERE id = ?",
                (timestamp, timestamp, int(row["id"])),
            )
            conn.commit()
    except Exception as exc:
        _release(api, row, exc)
        api.log_handled_exception("billing.signup_finalize_failed", exc)
        api.emit_application_log("billing.signup_finalize_failed", checkout_session_id=str(row["checkout_session_id"]))
        return result("failed", get_by_id(api, int(row["id"])), error=exc)
    row = get_by_id(api, int(row["id"]))
    if notify and not customer_user.get("email_verified"):
        try:
            send_verification_once(api, row, customer_user, base_url)
        except Exception as exc:
            api.log_handled_exception("billing.signup_verification_email_failed", exc)
    return result("completed", row, customer_user, account)


def send_verification_once(api, row: dict, customer_user: dict, base_url: str | None = None) -> bool:
    """Email the confirmation link for a finished sign-up, at most once across every path."""
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        claimed = conn.execute(
            "UPDATE pending_signups SET verification_sent_at = ? WHERE id = ? AND verification_sent_at IS NULL", (timestamp, int(row["id"])),
        ).rowcount
        conn.commit()
    if not claimed:
        return False
    try:
        api.send_customer_verification_email(customer_user, base_url or _base_url(api))
    except Exception:
        with api.get_db_connection() as conn:
            conn.execute("UPDATE pending_signups SET verification_sent_at = NULL WHERE id = ? AND verification_sent_at = ?", (int(row["id"]), timestamp))
            conn.commit()
        raise
    api.record_audit_event(
        "customer.email_verification_sent", actor_type="customer", actor_id=int(customer_user["id"]),
        target_type="customer_user", target_id=customer_user["id"],
    )
    return True


def _base_url(api) -> str:
    return api.build_public_base_url(api.request.url_root if api.has_request_context() else None)


def wait_for(api, checkout_session_id: str, seconds: float = 3.0) -> dict:
    """Another request is finishing this sign-up. Give it a moment, then report what it did."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        row = get_by_session(api, checkout_session_id)
        if row is not None and row["status"] == "completed":
            return finalize(api, checkout_session_id, notify=False)
        time.sleep(0.25)
    return result("busy", get_by_session(api, checkout_session_id))


def handle_event(api, event_type: str, event_object) -> bool:
    """Stripe says a sign-up checkout finished. Returns True if the event was a sign-up checkout."""
    if event_type not in SIGNUP_EVENTS:
        return False
    reference = str(api.extract_mapping_value(event_object, "client_reference_id") or "")
    if not reference.startswith(api.SIGNUP_CHECKOUT_REFERENCE_PREFIX):
        return False
    checkout_session_id = api.normalize_stripe_id(event_object)
    api.emit_application_log(
        "billing.signup_checkout_completed", checkout_session_id=checkout_session_id,
        payment_status=str(api.extract_mapping_value(event_object, "payment_status") or ""),
    )
    if not checkout_session_id:
        return True
    if get_by_session(api, checkout_session_id) is None:
        # Paid at Stripe, but we never stored the form (for example, storing it failed). Keep a
        # marker so the payment shows on the Admin list instead of vanishing.
        timestamp = api.timestamp_now()
        with api.get_db_connection() as conn:
            conn.execute(
                """INSERT INTO pending_signups (reference, checkout_session_id, status, created_at, updated_at)
                   VALUES (?, ?, 'started', ?, ?) ON CONFLICT DO NOTHING""",
                (reference[len(api.SIGNUP_CHECKOUT_REFERENCE_PREFIX):], checkout_session_id, timestamp, timestamp),
            )
            conn.commit()
    outcome = finalize(api, checkout_session_id)
    if outcome["status"] == "busy":
        outcome = wait_for(api, checkout_session_id)
    if outcome["status"] == "busy":
        # Someone else holds it and has not finished. If they crashed, nothing else would pick this
        # payment up, so ask Stripe to deliver the event again later.
        raise StillFinishing(f"Sign-up {checkout_session_id} is still being finished by another request.")
    error = outcome["error"]
    if outcome["status"] == "failed" and not isinstance(error, (ValueError, PermissionError)):
        raise error   # Unexpected: let Stripe deliver the event again. Finishing is safe to repeat.
    return True


def unfinished(api, limit: int = 100) -> list[dict]:
    """Paid sign-ups whose account has not been created, oldest first, for the Admin list."""
    with api.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM pending_signups WHERE status = 'paid' ORDER BY paid_at, id LIMIT ?", (int(limit),),
        ).fetchall()]
    for row in rows:
        row["email"] = row["plan_id"] = ""
        try:
            payload = _payload(api, row)
            row["email"] = str(payload["fields"].get("email") or "")
            row["plan_id"] = str(payload.get("plan_id") or "")
        except Exception:
            pass
        row.pop("sealed_payload", None)
        row["in_progress"] = bool(row.get("claimed_at")) and str(row["claimed_at"]) >= _ago(CLAIM_STALE_SECONDS)
    return rows


def reconcile(api, base_url: str | None = None) -> dict:
    """Catch what the webhook and the return page missed. Safe to run as often as you like.

    - Paid sign-ups that are not finished are tried again.
    - Sign-ups Stripe was never heard from about are looked up: paid ones are finished; ones that
      can no longer be paid have their stored form erased.
    - Finished sign-ups whose confirmation email never went out get it now.
    """
    counts = {"finished": 0, "failed": 0, "unpaid": 0, "erased": 0, "unreachable": 0, "emailed": 0}
    with api.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            """SELECT * FROM pending_signups WHERE (status = 'paid' OR (status = 'started' AND created_at < ?))
               AND (claimed_at IS NULL OR claimed_at < ?) ORDER BY id LIMIT ?""",
            (_ago(RECONCILE_AFTER_SECONDS), _ago(CLAIM_STALE_SECONDS), RECONCILE_BATCH),
        ).fetchall()]
    for row in rows:
        outcome = finalize(api, str(row["checkout_session_id"]), base_url=base_url)
        if outcome["status"] == "completed":
            counts["finished"] += 1
        elif outcome["status"] == "unpaid":
            counts["unpaid"] += 1
            if str(row["created_at"]) < _ago(UNPAID_KEEP_HOURS * 3600):
                with api.get_db_connection() as conn:
                    counts["erased"] += conn.execute(
                        "UPDATE pending_signups SET status = 'expired', sealed_payload = NULL, updated_at = ? WHERE id = ? AND status = 'started'",
                        (api.timestamp_now(), int(row["id"])),
                    ).rowcount
                    conn.commit()
        elif outcome["status"] == "failed":
            paid = (get_by_id(api, int(row["id"])) or {}).get("status") == "paid"
            counts["failed" if paid else "unreachable"] += 1
    # A finished sign-up whose confirmation email never went out (the request died first, or mail was down).
    with api.get_db_connection() as conn:
        unsent = [dict(row) for row in conn.execute(
            """SELECT * FROM pending_signups WHERE status = 'completed' AND verification_sent_at IS NULL
               AND completed_at < ? AND completed_at > ? ORDER BY id LIMIT ?""",
            (_ago(RECONCILE_AFTER_SECONDS), _ago(7 * 24 * 3600), RECONCILE_BATCH),
        ).fetchall()]
    for row in unsent:
        try:
            customer_user, _account = _people(api, row)
            if not customer_user.get("email_verified") and send_verification_once(api, row, customer_user, base_url):
                counts["emailed"] += 1
        except Exception as exc:
            api.log_handled_exception("billing.signup_verification_email_failed", exc)
    return counts
