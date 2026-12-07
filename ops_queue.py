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


# Why a utility import failed decides what can be done about it, and that is the same question for
# every provider. Each connector reports failures in fixed sentences of our own; these phrases sort
# them. tests/test_ops_queue.py reads every such sentence out of the connectors and fails if one
# falls through, so a new message cannot quietly become "try again".
SYNC_FAILURE_KINDS = {
    "not_switched_on": {
        "label": "Not switched on",
        "retry": False,
        "advice": "Automatic updates for this utility are not switched on, or not fully set up on our side or the utility's. Trying again will not help until they are. The customer can still upload their history.",
        "phrases": ("not available yet", "waiting for utility approval", "settings need attention", "return address needs attention"),
    },
    "customer_reconnect": {
        "label": "Needs the customer",
        "retry": False,
        "advice": "The customer has to connect again or correct their account details, from their Utility page. Nobody else can do that for them.",
        "phrases": ("connect again", "connect duke again", "connecting again", "again before syncing", "check the number on your account page",
                    "check the account number", "do not match", "sign-in", "authorization is required", "one-time code", "select a duke", "belongs to a different account", "no longer available", "must start with https", "permission was withdrawn", "authorization was withdrawn",
                    "must be verified again", "does not match the verified account", "add the utility export url", "sign in as an account manager",
                    "manager access is required", "choose ", "give permission", "return link", "same sign-in", "sharing was not approved",
                    "selection has already been used"),
    },
    "try_later": {
        "label": "Utility unavailable",
        "retry": True,
        "advice": "The utility did not answer or is still preparing the data. Trying again later is safe.",
        "phrases": ("try again later", "is unavailable", "preparing your data", "did not return a completed response", "timed out",
                    "already syncing", "changed during", "readings available yet", "http error 5", "urlopen error", "connection reset", "temporarily"),
    },
    "unusable_data": {
        "label": "Data not usable",
        "retry": True,
        "advice": "The utility answered with data we will not import, because importing it could put wrong readings in the customer's history. Trying again is safe but unlikely to help. This needs a developer to look at what the utility sent.",
        "phrases": ("unexpected", "ambiguous", "paginated", "unreadable", "incomplete data", "more data than", "too much data", "exceeded the supported size",
                    "larger than this connection allows", "could not be verified", "could not be matched", "did not return", "did not identify", "did not provide",
                    "mixed", "duplicate", "cumulative", "without their", "invalid token expiry", "invalid or conflicting", "overlapping", "http error 4"),
    },
    "needs_us": {
        "label": "Needs a person here",
        "retry": False,
        "advice": "Someone here has to look at this account before it can work (for example a meter already linked to another account). Trying again will not help.",
        "phrases": ("contact support",),
    },
}
# Checked in this order, because some sentences contain more than one phrase.
SYNC_FAILURE_ORDER = ("needs_us", "customer_reconnect", "try_later", "not_switched_on", "unusable_data")


def classify_sync_error(message: str) -> str:
    """Which kind of failure a recorded sync error is. Unknown wording is "other", which allows a retry."""
    text = (message or "").lower()
    for kind in SYNC_FAILURE_ORDER:
        if any(phrase in text for phrase in SYNC_FAILURE_KINDS[kind]["phrases"]):
            return kind
    return "other"


def utility_failures(api, limit: int = 200) -> list[dict]:
    """Utility connections whose last sync failed, with what can be done about each."""
    with api.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            """SELECT c.id, c.provider_name, c.connection_label, c.access_method, c.status, c.last_sync_status, c.last_sync_error,
                      c.last_sync_at, c.last_sync_attempt_at, a.account_number, a.display_name
               FROM utility_connections c JOIN accounts a ON a.id = c.account_id
               WHERE c.last_sync_status IN ('failed', 'authorization_revoked') AND a.disabled_at IS NULL
               ORDER BY c.last_sync_attempt_at DESC, c.id DESC LIMIT ?""",
            (int(limit),),
        ).fetchall()]
    for row in rows:
        revoked = row["last_sync_status"] == "authorization_revoked"
        authorized = api.account_has_active_data_authorization(str(row["account_number"]))
        kind = classify_sync_error(str(row["last_sync_error"] or ""))
        details = SYNC_FAILURE_KINDS.get(kind, {"label": "Failed", "retry": True, "advice": ""})
        row["kind"], row["kind_label"] = kind, details["label"]
        row["can_retry"] = not revoked and authorized and details["retry"]
        if revoked:
            row["kind"], row["kind_label"] = "customer_reconnect", "Needs the customer"
            row["advice"] = "The customer withdrew permission. Only they can reconnect, from their Utility page."
        elif not authorized:
            row["kind"], row["kind_label"] = "customer_reconnect", "Needs the customer"
            row["advice"] = "The customer's data permission is not active, so this cannot be retried."
        else:
            row["advice"] = details["advice"]
    return rows


def retry_utility(api, connection_id: int) -> dict:
    """Run the ordinary sync for one connection. The sync itself checks permission and prevents overlap."""
    with api.get_db_connection() as conn:
        row = conn.execute(
            "SELECT a.account_number, c.last_sync_status, c.last_sync_error FROM utility_connections c JOIN accounts a ON a.id = c.account_id WHERE c.id = ?", (int(connection_id),),
        ).fetchone()
    if row is None:
        raise ValueError("That utility connection no longer exists.")
    if row["last_sync_status"] != "failed":
        raise ValueError("That connection is not failing any more, so nothing was done.")
    if not SYNC_FAILURE_KINDS.get(classify_sync_error(str(row["last_sync_error"] or "")), {"retry": True})["retry"]:
        raise ValueError("Trying again cannot fix this one. See the note beside it for who has to act.")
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
