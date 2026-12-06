"""One Admin list of things that failed and what can safely be done about each.

Three kinds of failure are gathered here:

- utility imports  read live from utility_connections (the sync already records its last result)
- payments         paid sign-ups that did not finish (read live from pending_signups) and Stripe
                   webhook events that could not be processed (recorded here when they fail)
- email            messages the mail service refused (recorded here when sending fails)

Recorded failures live in operational_failures, one row per distinct problem, counting how many
times it has happened. A row closes by itself when the same thing later succeeds.

What is stored is deliberately small: a category, a short description, an error type and a masked
recipient. Never message bodies, links, tokens or raw error text from another system.

Every retry re-runs an existing, idempotent operation for one named item (sync this connection,
re-read this Stripe event). Nothing here runs text from a log, and nothing here moves money.
"""
from __future__ import annotations

import hashlib

MAX_RETRIES = 10          # After this many tries from this page, the button is replaced by advice.
RETRYABLE_SOURCES = ("stripe_event",)
SOURCE_LABELS = {"stripe_event": "Stripe event", "email": "Email"}


def ensure_tables(api, conn) -> None:
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    numeric_type = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS operational_failures (
            id {id_type}, source TEXT NOT NULL, failure_key TEXT NOT NULL, summary TEXT NOT NULL, detail TEXT,
            error_type TEXT, attempts INTEGER NOT NULL DEFAULT 1, retries INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'open', first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
            closed_at TEXT, closed_by {numeric_type}
        )
    """)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_operational_failures_key ON operational_failures (source, failure_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_operational_failures_status ON operational_failures (status, last_seen_at)")


def record(api, source: str, key: str, summary: str, detail: str = "", error: BaseException | None = None) -> None:
    """Note that something failed. The same problem again raises its count instead of adding a row."""
    timestamp = api.timestamp_now()
    try:
        with api.get_db_connection() as conn:
            conn.execute(
                """INSERT INTO operational_failures (source, failure_key, summary, detail, error_type, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (source, failure_key) DO UPDATE SET attempts = operational_failures.attempts + 1, status = 'open',
                       summary = excluded.summary, detail = excluded.detail, error_type = excluded.error_type,
                       last_seen_at = excluded.last_seen_at, closed_at = NULL, closed_by = NULL""",
                (source, key[:200], summary[:200], detail[:300], type(error).__name__ if error is not None else None, timestamp, timestamp),
            )
            conn.commit()
    except Exception as exc:   # Recording a failure must never become a second failure.
        api.log_handled_exception("operations.failure_record_failed", exc)


def resolve(api, source: str, key: str) -> None:
    """The same thing has now succeeded: close it."""
    try:
        with api.get_db_connection() as conn:
            # Almost always there is nothing to close, so look before writing.
            if conn.execute(
                "SELECT 1 FROM operational_failures WHERE source = ? AND failure_key = ? AND status = 'open'", (source, key[:200]),
            ).fetchone() is None:
                return
            conn.execute(
                "UPDATE operational_failures SET status = 'resolved', closed_at = ? WHERE source = ? AND failure_key = ? AND status = 'open'",
                (api.timestamp_now(), source, key[:200]),
            )
            conn.commit()
    except Exception as exc:
        api.log_handled_exception("operations.failure_record_failed", exc)


def email_key(recipient: str, subject: str) -> str:
    return hashlib.sha256(f"{(recipient or '').strip().lower()}\x1f{subject}".encode("utf-8")).hexdigest()[:40]


def note_email_failure(api, recipient: str, subject: str, error: BaseException) -> None:
    record(api, "email", email_key(recipient, subject), subject, f"To {api.mask_email_address(recipient)}", error)


def note_email_sent(api, recipient: str, subject: str) -> None:
    resolve(api, "email", email_key(recipient, subject))


def note_stripe_event_failure(api, event_id: str, event_type: str, error: BaseException) -> None:
    if event_id:
        record(api, "stripe_event", event_id, event_type or "Stripe event", "Stripe will also deliver it again by itself for up to three days.", error)


def get(api, failure_id: int) -> dict | None:
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM operational_failures WHERE id = ?", (int(failure_id),)).fetchone()
    return dict(row) if row is not None else None


def recorded(api, limit: int = 200) -> list[dict]:
    with api.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM operational_failures WHERE status = 'open' ORDER BY last_seen_at DESC, id DESC LIMIT ?", (int(limit),),
        ).fetchall()]
    for row in rows:
        row["source_label"] = SOURCE_LABELS.get(str(row["source"]), str(row["source"]))
        row["can_retry"] = row["source"] in RETRYABLE_SOURCES and int(row["retries"]) < MAX_RETRIES
        if row["source"] == "email":
            row["advice"] = "The person can ask for a new message from the page they were on (sign-in, confirmation or invite). Mark this handled once they have it."
        elif not row["can_retry"]:
            row["advice"] = "Tried many times from here. Look at the event in Stripe before trying again."
        else:
            row["advice"] = ""
    return rows


def utility_failures(api, limit: int = 200) -> list[dict]:
    """Utility connections whose last sync failed, with what can be done about each."""
    with api.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            """SELECT c.id, c.provider_name, c.connection_label, c.status, c.last_sync_status, c.last_sync_error,
                      c.last_sync_at, c.last_sync_attempt_at, a.account_number, a.display_name
               FROM utility_connections c JOIN accounts a ON a.id = c.account_id
               WHERE c.last_sync_status IN ('failed', 'authorization_revoked') AND a.disabled_at IS NULL
               ORDER BY c.last_sync_attempt_at DESC, c.id DESC LIMIT ?""",
            (int(limit),),
        ).fetchall()]
    for row in rows:
        revoked = row["last_sync_status"] == "authorization_revoked"
        authorized = api.account_has_active_data_authorization(str(row["account_number"]))
        row["can_retry"] = not revoked and authorized
        if revoked:
            row["advice"] = "The customer withdrew permission. Only they can reconnect, from their Utility page."
        elif not authorized:
            row["advice"] = "The customer's data permission is not active, so this cannot be retried."
        else:
            row["advice"] = ""
    return rows


def retry_utility(api, connection_id: int) -> dict:
    """Run the ordinary sync for one connection. The sync itself checks permission and prevents overlap."""
    with api.get_db_connection() as conn:
        row = conn.execute(
            "SELECT a.account_number, c.last_sync_status FROM utility_connections c JOIN accounts a ON a.id = c.account_id WHERE c.id = ?", (int(connection_id),),
        ).fetchone()
    if row is None:
        raise ValueError("That utility connection no longer exists.")
    if row["last_sync_status"] != "failed":
        raise ValueError("That connection is not failing any more, so nothing was done.")
    return api.sync_utility_connection(str(row["account_number"]), int(connection_id))


def retry_stripe_event(api, failure_id: int) -> str:
    """Fetch one failed event from Stripe by its id and process it. Processing an event is idempotent."""
    failure = get(api, failure_id)
    if failure is None or failure["source"] != "stripe_event" or failure["status"] != "open":
        raise ValueError("That item is already handled or no longer on this list.")
    if int(failure["retries"]) >= MAX_RETRIES:
        raise ValueError("This has been tried many times from here. Look at the event in Stripe before trying again.")
    with api.get_db_connection() as conn:
        conn.execute("UPDATE operational_failures SET retries = retries + 1 WHERE id = ?", (int(failure_id),))
        conn.commit()
    api.configure_stripe()
    event = api.stripe.Event.retrieve(str(failure["failure_key"]))
    if str(api.extract_mapping_value(event, "id") or "") != str(failure["failure_key"]):
        raise ValueError("Stripe returned a different event. Nothing was changed.")
    outcome = api.process_stripe_event(event)
    resolve(api, "stripe_event", str(failure["failure_key"]))
    return outcome


def dismiss(api, failure_id: int, staff_id: int) -> bool:
    with api.get_db_connection() as conn:
        changed = conn.execute(
            "UPDATE operational_failures SET status = 'dismissed', closed_at = ?, closed_by = ? WHERE id = ? AND status = 'open'",
            (api.timestamp_now(), int(staff_id), int(failure_id)),
        ).rowcount
        conn.commit()
    return bool(changed)


def overview(api) -> dict:
    signups = api.signup_recovery.unfinished(api)
    utilities = utility_failures(api)
    items = recorded(api)
    return {
        "signups": signups, "utilities": utilities,
        "events": [item for item in items if item["source"] == "stripe_event"],
        "emails": [item for item in items if item["source"] == "email"],
        "total": len(signups) + len(utilities) + len(items),
    }
