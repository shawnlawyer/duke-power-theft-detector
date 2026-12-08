"""Email alerts a customer has asked for: unusual overnight use, and data that has stopped arriving.

Nobody gets these unless they turn them on, per electric account, on their Account page. The two
kinds are separate switches and separate emails, because they mean different things:

- unusual_usage  the same detector that drives the in-app alerts found readings well above this
                 home's usual overnight pattern on a recent night.
- stale_data     no new readings have arrived for several days. That is about missing data, not
                 about how much electricity was used.

What an email says is deliberately modest. It names the home by the customer's own label, says
what kind of thing was noticed and when, and links to the report, which needs a sign-in. It
carries no readings table and no account number, and it never says why something happened: unusual
use is not proof of theft, a meter fault or a billing error.

Sending is done by `run`, from the command line on a schedule, never by a web request. Each email
is claimed in usage_alert_deliveries before it is sent, so two runs at once, or a run repeated,
cannot send the same alert twice. Nights with unusual use are grouped into one email, and there is
at most one email of each kind per home per day.
"""
from __future__ import annotations

from datetime import datetime, timedelta

KINDS = ("unusual_usage", "stale_data")
LOOKBACK_DAYS = 7              # Utility data can arrive days late; older nights are not emailed about.
MIN_HOURS_BETWEEN = 20         # At most one email of a kind per home per login in this time.
MAX_EMAILS_PER_RUN = 500
UNSUBSCRIBE_SALT = "hew-usage-alert-unsubscribe-v1"
UNSUBSCRIBE_MAX_AGE = 400 * 24 * 3600


def enabled(api) -> bool:
    """Off until the scheduled job that sends these is installed, so the page never promises emails that cannot come."""
    return (api.os.getenv("POWER_USAGE_ALERT_EMAILS_ENABLED") or "").strip() == "1"


def stale_days(api) -> int:
    try:
        return max(2, int(api.os.getenv("POWER_ALERT_STALE_DAYS") or 4))
    except ValueError:
        return 4


def ensure_tables(api, conn) -> None:
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    numeric_type = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS usage_alert_preferences (
            customer_user_id {numeric_type} NOT NULL, account_id {numeric_type} NOT NULL,
            unusual_usage INTEGER NOT NULL DEFAULT 0, unusual_usage_since TEXT,
            stale_data INTEGER NOT NULL DEFAULT 0, stale_data_since TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (customer_user_id, account_id)
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS usage_alert_deliveries (
            id {id_type}, customer_user_id {numeric_type} NOT NULL, account_id {numeric_type} NOT NULL,
            kind TEXT NOT NULL, alert_key TEXT NOT NULL, sent_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_alert_deliveries_once ON usage_alert_deliveries (customer_user_id, account_id, kind, alert_key)")


# --- preferences --------------------------------------------------------------------------------

def preferences(api, customer_user_id: int, account_id: int) -> dict:
    with api.get_db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM usage_alert_preferences WHERE customer_user_id = ? AND account_id = ?", (int(customer_user_id), int(account_id)),
        ).fetchone()
    return {kind: bool(row[kind]) if row is not None else False for kind in KINDS}


def save_preferences(api, customer_user_id: int, account_id: int, wanted: dict) -> dict:
    """Turn each kind on or off. Turning one on starts the clock: nothing from before that moment is emailed."""
    current = preferences(api, customer_user_id, account_id)
    timestamp = api.timestamp_now()
    values = {kind: bool(wanted.get(kind)) for kind in KINDS}
    with api.get_db_connection() as conn:
        conn.execute(
            """INSERT INTO usage_alert_preferences (customer_user_id, account_id, unusual_usage, unusual_usage_since, stale_data, stale_data_since, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (customer_user_id, account_id) DO UPDATE SET
                   unusual_usage = excluded.unusual_usage,
                   unusual_usage_since = CASE WHEN excluded.unusual_usage = 1 AND usage_alert_preferences.unusual_usage = 0 THEN excluded.unusual_usage_since ELSE usage_alert_preferences.unusual_usage_since END,
                   stale_data = excluded.stale_data,
                   stale_data_since = CASE WHEN excluded.stale_data = 1 AND usage_alert_preferences.stale_data = 0 THEN excluded.stale_data_since ELSE usage_alert_preferences.stale_data_since END,
                   updated_at = excluded.updated_at""",
            (int(customer_user_id), int(account_id), int(values["unusual_usage"]), timestamp, int(values["stale_data"]), timestamp, timestamp),
        )
        conn.commit()
    return {"before": current, "after": values}


def unsubscribe_token(api, customer_user_id: int, account_id: int, kind: str) -> str:
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(api.get_app_secret(), salt=UNSUBSCRIBE_SALT).dumps({"u": int(customer_user_id), "a": int(account_id), "k": kind})


def read_unsubscribe_token(api, token: str) -> dict | None:
    from itsdangerous import BadData, URLSafeTimedSerializer
    try:
        data = URLSafeTimedSerializer(api.get_app_secret(), salt=UNSUBSCRIBE_SALT).loads(token or "", max_age=UNSUBSCRIBE_MAX_AGE)
    except BadData:
        return None
    if not isinstance(data, dict) or data.get("k") not in KINDS:
        return None
    try:
        return {"customer_user_id": int(data["u"]), "account_id": int(data["a"]), "kind": str(data["k"])}
    except (KeyError, TypeError, ValueError):
        return None


def unsubscribe(api, token: str) -> str | None:
    """Turn off the one kind of email the link came from. Returns that kind, or None for a bad link."""
    target = read_unsubscribe_token(api, token)
    if target is None:
        return None
    with api.get_db_connection() as conn:
        conn.execute(
            f"UPDATE usage_alert_preferences SET {target['kind']} = 0, updated_at = ? WHERE customer_user_id = ? AND account_id = ?",
            (api.timestamp_now(), target["customer_user_id"], target["account_id"]),
        )
        conn.commit()
    return target["kind"]


# --- finding what to send -----------------------------------------------------------------------

def _subscriptions(api) -> list[dict]:
    """Opted-in login/home pairs that may still be emailed: active, confirmed, and still allowed to see that home."""
    with api.get_db_connection() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT p.*, u.email, u.full_name, a.account_number, a.display_name
               FROM usage_alert_preferences p
               JOIN customer_users u ON u.id = p.customer_user_id
               JOIN accounts a ON a.id = p.account_id
               JOIN account_access_emails e ON e.account_id = p.account_id AND e.email = u.email
               WHERE (p.unusual_usage = 1 OR p.stale_data = 1)
                 AND u.is_active = 1 AND u.email_verified_at IS NOT NULL AND a.disabled_at IS NULL
               ORDER BY p.account_id, p.customer_user_id"""
        ).fetchall()]


def home_label(subscription: dict) -> str:
    """The customer's own name for the home. Never the account number."""
    name = str(subscription.get("display_name") or "").strip()
    number = str(subscription.get("account_number") or "").strip()
    if name and name != number and number not in name:
        return name
    return "your home"


def _day(value) -> str:
    return f"{value.strftime('%B')} {value.day}"


def unusual_nights(api, frame, since: str, today) -> list[dict]:
    """Recent nights with unusual overnight use, oldest first: [{"date": date, "readings": n}]."""
    if frame.empty:
        return []
    earliest = max(today - timedelta(days=LOOKBACK_DAYS), datetime.fromisoformat(since).date())
    counts: dict = {}
    for event in api.compute_alert_events(df=frame):
        night = datetime.fromisoformat(str(event["date"])).date()
        if earliest <= night <= today:
            counts[night] = counts.get(night, 0) + 1
    return [{"date": night, "readings": counts[night]} for night in sorted(counts)]


def _claim(api, subscription: dict, kind: str, keys: list[str]) -> list[str]:
    """Reserve these alerts for sending. Returns the keys that were not already sent or being sent."""
    timestamp = api.timestamp_now()
    claimed = []
    with api.get_db_connection() as conn:
        recent = conn.execute(
            "SELECT MAX(sent_at) AS latest FROM usage_alert_deliveries WHERE customer_user_id = ? AND account_id = ? AND kind = ?",
            (int(subscription["customer_user_id"]), int(subscription["account_id"]), kind),
        ).fetchone()
        latest = str(recent["latest"] or "") if recent is not None else ""
        if latest and datetime.now() - datetime.fromisoformat(latest) < timedelta(hours=MIN_HOURS_BETWEEN):
            return []
        for key in keys:
            if conn.execute(
                """INSERT INTO usage_alert_deliveries (customer_user_id, account_id, kind, alert_key, sent_at) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (customer_user_id, account_id, kind, alert_key) DO NOTHING""",
                (int(subscription["customer_user_id"]), int(subscription["account_id"]), kind, key, timestamp),
            ).rowcount:
                claimed.append(key)
        conn.commit()
    return claimed


def _unclaim(api, subscription: dict, kind: str, keys: list[str]) -> None:
    with api.get_db_connection() as conn:
        for key in keys:
            conn.execute(
                "DELETE FROM usage_alert_deliveries WHERE customer_user_id = ? AND account_id = ? AND kind = ? AND alert_key = ?",
                (int(subscription["customer_user_id"]), int(subscription["account_id"]), kind, key),
            )
        conn.commit()


def _footer(api, subscription: dict, kind: str, base_url: str) -> str:
    token = unsubscribe_token(api, int(subscription["customer_user_id"]), int(subscription["account_id"]), kind)
    return (
        "\n\nYou asked for these emails on your Account page.\n"
        f"Stop this kind of email: {base_url}/alerts/unsubscribe?token={token}\n"
        "Home Energy Watch"
    )


def unusual_email(api, subscription: dict, nights: list[dict], base_url: str) -> tuple[str, str]:
    home = home_label(subscription)
    lines = "\n".join(
        f"- Night of {_day(night['date'])}: {night['readings']} reading{'s' if night['readings'] != 1 else ''} well above the usual level"
        for night in nights
    )
    subject = f"Unusual overnight electricity use at {home}"
    body = (
        f"Hello {str(subscription['full_name']).split(' ')[0] or 'there'},\n\n"
        f"Home Energy Watch saw electricity use at {home} that was higher than its usual overnight pattern:\n\n{lines}\n\n"
        "This is a prompt to take a look. It does not say why it happened, and it is not proof of theft, a meter fault or a billing error.\n\n"
        f"See the details (you will be asked to sign in):\n{base_url}/customer"
    )
    return subject, body + _footer(api, subscription, "unusual_usage", base_url)


STALE_REASONS = {
    "upload": "This account gets its data from files you upload, and no newer file has been uploaded.",
    "customer_reconnect": "Your utility connection needs to be connected again before new data can arrive. Open Utility in your account to reconnect.",
    "not_switched_on": "Automatic updates from your utility are not available yet, so new data arrives only when you upload a file.",
    "failing": "The automatic connection to your utility has not been able to bring in new data. That part is on our side or the utility's, not something you did. You can upload a newer file in the meantime.",
    "quiet": "Your utility connection reports no problem, so the utility may simply be late publishing new data.",
}


def stale_reason(api, account_id: int) -> str:
    """Why data probably stopped, from this account's own connection records. The same rules for every provider."""
    with api.get_db_connection() as conn:
        connections = [dict(row) for row in conn.execute(
            "SELECT last_sync_status, last_sync_error FROM utility_connections WHERE account_id = ?", (int(account_id),),
        ).fetchall()]
    if not connections:
        return "upload"
    kinds = {api.ops_queue.classify_sync_error(str(row["last_sync_error"] or "")) for row in connections if row["last_sync_status"] == "failed"}
    if any(row["last_sync_status"] == "authorization_revoked" for row in connections) or "customer_reconnect" in kinds:
        return "customer_reconnect"
    if kinds == {"not_switched_on"}:
        return "not_switched_on"
    return "failing" if kinds else "quiet"


def stale_email(api, subscription: dict, last_reading, base_url: str) -> tuple[str, str]:
    home = home_label(subscription)
    subject = f"No new electricity data for {home} since {_day(last_reading)}"
    body = (
        f"Hello {str(subscription['full_name']).split(' ')[0] or 'there'},\n\n"
        f"The last reading we have for {home} is from {_day(last_reading)}. Nothing newer has arrived.\n\n"
        "This is about missing data, not about how much electricity you used. Until new readings arrive, "
        "your report and any unusual-use alerts cannot cover the days since then.\n\n"
        f"{STALE_REASONS[stale_reason(api, int(subscription['account_id']))]}\n\n"
        f"Check the connection or upload a newer file (you will be asked to sign in):\n{base_url}/customer"
    )
    return subject, body + _footer(api, subscription, "stale_data", base_url)


def run(api, base_url: str | None = None, now: datetime | None = None) -> dict:
    """Send the alerts that are due. Safe to run as often as you like. Returns counts."""
    counts = {"enabled": enabled(api), "checked": 0, "unusual_usage": 0, "stale_data": 0, "failed": 0, "skipped_no_permission": 0}
    if not counts["enabled"]:
        return counts
    base = (base_url or api.build_public_base_url(None)).rstrip("/")
    moment = now or datetime.now()
    frames: dict = {}
    sent = 0
    for subscription in _subscriptions(api):
        if sent >= MAX_EMAILS_PER_RUN:
            break
        counts["checked"] += 1
        account_number = str(subscription["account_number"])
        if not api.account_has_active_data_authorization(account_number):
            counts["skipped_no_permission"] += 1   # The household's data permission is off, so its data is not read.
            continue
        if account_number not in frames:
            frames[account_number] = api.load_intervals_from_db(account_number)
        frame = frames[account_number]
        plans = []
        if subscription["unusual_usage"]:
            nights = unusual_nights(api, frame, str(subscription["unusual_usage_since"] or api.timestamp_now()), moment.date())
            if nights:
                plans.append(("unusual_usage", [night["date"].isoformat() for night in nights], nights))
        if subscription["stale_data"] and not frame.empty:
            last_reading = frame["start"].max().date()
            if (moment.date() - last_reading).days >= stale_days(api):
                plans.append(("stale_data", [f"since-{last_reading.isoformat()}"], last_reading))
        for kind, keys, detail in plans:
            claimed = _claim(api, subscription, kind, keys)
            if not claimed:
                continue
            try:
                if kind == "unusual_usage":
                    subject, body = unusual_email(api, subscription, [night for night in detail if night["date"].isoformat() in claimed], base)
                else:
                    subject, body = stale_email(api, subscription, detail, base)
                api.send_transactional_email(str(subscription["email"]), subject, body)
            except Exception as exc:
                _unclaim(api, subscription, kind, claimed)   # Not sent, so it is tried again next run.
                counts["failed"] += 1
                api.log_handled_exception("alerts.usage_alert_email_failed", exc)
                continue
            counts[kind] += 1
            sent += 1
            api.record_audit_event(
                "customer.usage_alert_emailed", actor_type="system", account_number=account_number,
                target_type="customer_user", target_id=int(subscription["customer_user_id"]),
                metadata={"kind": kind, "alerts": len(claimed)},
            )
    return counts
