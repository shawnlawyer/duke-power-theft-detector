"""Operator tools to review and permanently remove test or fake accounts.

    python app.py --list-accounts
    python app.py --purge-accounts NUMBER [NUMBER ...]            # dry run
    python app.py --purge-accounts NUMBER [NUMBER ...] --confirm-purge

A purge deletes the account and everything tied to it, including uploaded files
and its audit events. Each gap this leaves in the audit chain gets a signed
removal marker in the same transaction, so the rest of the record still verifies.
It also deletes any customer sign-in left with no account afterwards. Accounts
with a paid subscription or a legal hold are refused.

The app once made a blank account numbered "primary" in every database and remade it
whenever it was missing. It no longer does. remove_empty_placeholder deletes that old
row when nothing at all is filed under it, and leaves it alone otherwise:

    python app.py --placeholder-account-report                     # what, if anything, is filed under it
"""
from __future__ import annotations

import json

ACCOUNT_TABLES = (
    # Children before parents, so foreign keys hold on Postgres too.
    "import_jobs",
    "xcel_meter_bindings",
    "interval_reading_sources",
    "interval_readings",
    "imported_files",
    "account_load_items",
    "household_profiles",
    "weather_daily_cache",
    "account_access_emails",
    "account_commission_access",
    "account_notes",
    "report_artifacts",
    "account_data_authorizations",
    "account_data_requests",
    "customer_billing",
    "affiliate_commissions",
    "account_equipment_history",
    "household_assistant_interactions",
    "day_labels",
    "account_alert_rules",
    "panel_breaker_loads",
    "panel_breakers",
    "electrical_panels",
    "usage_alert_deliveries",
    "usage_alert_preferences",
    "audit_events",
)
CUSTOMER_TABLES = (
    "customer_policy_acceptances",
    "customer_auth_tokens",
    "account_data_authorizations",
    "account_data_requests",
    "customer_billing",
    "affiliate_commissions",
    "account_notes",
    "household_assistant_interactions",
    "usage_alert_deliveries",
    "usage_alert_preferences",
)
OAUTH_STATE_TABLES = ("national_grid_oauth_states", "xcel_oauth_states", "coned_oru_oauth_states")
SYNC_LOCK_TABLES = ("national_grid_sync_locks", "xcel_sync_locks", "coned_oru_sync_locks")
PAID_STATUSES = {"active", "trialing", "past_due"}


def _placeholders(values):
    return ", ".join("?" for _ in values)


def list_accounts_for_review(api):
    """Every account with what is needed to tell real from fake."""
    with api.get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT accounts.id, accounts.account_number, accounts.display_name, accounts.energy_company,
                   accounts.created_at, household_profiles.address
            FROM accounts
            LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            ORDER BY accounts.id
            """
        ).fetchall()
        result = []
        for row in rows:
            account_id = int(row["id"])
            emails = [r["email"] for r in conn.execute(
                "SELECT email FROM account_access_emails WHERE account_id = ? ORDER BY email", (account_id,))]
            billing = [str(r["subscription_status"] or "") for r in conn.execute(
                "SELECT subscription_status FROM customer_billing WHERE account_id = ?", (account_id,))]
            readings = conn.execute(
                "SELECT COUNT(*) AS n FROM interval_readings WHERE account_id = ?", (account_id,)).fetchone()["n"]
            result.append({
                "account_number": row["account_number"],
                "display_name": row["display_name"] or "",
                "energy_company": row["energy_company"] or "",
                "address": row["address"] or "",
                "created_at": row["created_at"] or "",
                "emails": emails,
                "billing": billing,
                "readings": int(readings),
            })
    return result


def purge_accounts(api, account_numbers, *, confirm=False):
    numbers = [api.normalize_account_number(n) for n in account_numbers if str(n or "").strip()]
    if not numbers:
        raise ValueError("Name at least one account number to purge.")
    with api.get_db_connection() as conn:
        api.lock_audit_chain(conn)
        audit_before = api.load_audit_chain_rows(conn)
        if not api.audit_chain_status_for_rows(audit_before, api.load_audit_removals(conn))["valid"]:
            raise ValueError("Audit integrity check failed before account removal; nothing was removed.")
        removed_audit_ids = set()
        accounts = conn.execute(
            f"SELECT id, account_number FROM accounts WHERE account_number IN ({_placeholders(numbers)})",
            tuple(numbers),
        ).fetchall()
        found = {row["account_number"]: int(row["id"]) for row in accounts}
        missing = [n for n in numbers if n not in found]
        if missing:
            raise ValueError("No such account: " + ", ".join(missing))
        ids = list(found.values())
        marks = _placeholders(ids)
        held = conn.execute(
            f"SELECT DISTINCT accounts.account_number FROM account_legal_holds JOIN accounts ON accounts.id = account_legal_holds.account_id "
            f"WHERE account_legal_holds.account_id IN ({marks}) AND account_legal_holds.status = 'active'",
            tuple(ids),
        ).fetchall()
        if held:
            raise ValueError("Legal hold, not purged: " + ", ".join(r["account_number"] for r in held))
        paid = conn.execute(
            f"SELECT DISTINCT accounts.account_number FROM customer_billing JOIN accounts ON accounts.id = customer_billing.account_id "
            f"WHERE customer_billing.account_id IN ({marks}) AND customer_billing.subscription_status IN ({_placeholders(PAID_STATUSES)})",
            (*ids, *sorted(PAID_STATUSES)),
        ).fetchall()
        if paid:
            raise ValueError("Paid subscription, cancel it in Stripe first: " + ", ".join(r["account_number"] for r in paid))

        emails = [r["email"] for r in conn.execute(
            f"SELECT DISTINCT email FROM account_access_emails WHERE account_id IN ({marks})", tuple(ids))]
        customer_ids = set()
        if emails:
            customer_ids |= {int(r["id"]) for r in conn.execute(
                f"SELECT id FROM customer_users WHERE email IN ({_placeholders(emails)})", tuple(emails))}
        for table in ("customer_billing", "account_data_authorizations"):
            customer_ids |= {int(r["customer_user_id"]) for r in conn.execute(
                f"SELECT DISTINCT customer_user_id FROM {table} WHERE account_id IN ({marks}) AND customer_user_id IS NOT NULL",
                tuple(ids))}
        files = [path for account_id in ids for path in api.account_managed_files(conn, account_id)]

        summary = {"accounts": sorted(found), "customers_removed": [], "files": len(files), "rows": 0, "confirmed": confirm}
        connection_ids = [int(r["id"]) for r in conn.execute(
            f"SELECT id FROM utility_connections WHERE account_id IN ({marks})", tuple(ids))]
        for table in ("xcel_subscriptions", "xcel_fetch_queue") if connection_ids else ():
            summary["rows"] += conn.execute(
                f"DELETE FROM {table} WHERE connection_id IN ({_placeholders(connection_ids)})",
                tuple(connection_ids)).rowcount or 0
        for table in SYNC_LOCK_TABLES:
            if connection_ids:
                summary["rows"] += conn.execute(
                    f"DELETE FROM {table} WHERE connection_id IN ({_placeholders(connection_ids)})",
                    tuple(connection_ids)).rowcount or 0
        for table in OAUTH_STATE_TABLES:
            summary["rows"] += conn.execute(
                f"DELETE FROM {table} WHERE account_number IN ({_placeholders(numbers)})", tuple(numbers)).rowcount or 0
        removed_audit_ids.update(int(row["id"]) for row in conn.execute(
            f"SELECT id FROM audit_events WHERE account_id IN ({marks})", tuple(ids)))
        # An upload's staged readings are filed under its job, so they go before the jobs do.
        summary["rows"] += conn.execute(
            f"DELETE FROM import_staged_readings WHERE batch_key IN (SELECT batch_key FROM import_jobs WHERE account_id IN ({marks}))",
            tuple(ids)).rowcount or 0
        for table in ACCOUNT_TABLES + ("utility_connections",):
            summary["rows"] += conn.execute(f"DELETE FROM {table} WHERE account_id IN ({marks})", tuple(ids)).rowcount or 0
        conn.execute(f"UPDATE customer_users SET last_account_id = NULL WHERE last_account_id IN ({marks})", tuple(ids))
        for account_id in ids:
            summary["rows"] += conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,)).rowcount or 0

        # Remove sign-ins that no longer reach any account.
        for customer_id in sorted(customer_ids):
            customer = conn.execute("SELECT email FROM customer_users WHERE id = ?", (customer_id,)).fetchone()
            if customer is None:
                continue
            still_linked = conn.execute(
                "SELECT 1 FROM account_access_emails WHERE email = ? "
                "UNION SELECT 1 FROM customer_billing WHERE customer_user_id = ? "
                "UNION SELECT 1 FROM account_data_authorizations WHERE customer_user_id = ?",
                (customer["email"], customer_id, customer_id),
            ).fetchone()
            if still_linked:
                continue
            for table in CUSTOMER_TABLES:
                summary["rows"] += conn.execute(
                    f"DELETE FROM {table} WHERE customer_user_id = ?", (customer_id,)).rowcount or 0
            removed_audit_ids.update(int(row["id"]) for row in conn.execute(
                "SELECT id FROM audit_events WHERE actor_type = 'customer' AND actor_id = ?", (customer_id,)))
            summary["rows"] += conn.execute(
                "DELETE FROM audit_events WHERE actor_type = 'customer' AND actor_id = ?", (customer_id,)).rowcount or 0
            summary["rows"] += conn.execute(
                "DELETE FROM passkey_credentials WHERE actor_kind = 'customer' AND actor_id = ?", (customer_id,)).rowcount or 0
            summary["rows"] += conn.execute("DELETE FROM customer_users WHERE id = ?", (customer_id,)).rowcount or 0
            summary["customers_removed"].append(customer["email"])

        # Removed audit events leave gaps; mark each one so the chain still verifies.
        summary["audit_gaps_marked"] = len(api.record_audit_removals(conn, "account removed",
            authorized_before=audit_before, removed_event_ids=removed_audit_ids))
        if not confirm:
            conn.rollback()
            return summary
        conn.commit()

    for path in files:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    api.record_audit_event(
        "maintenance.accounts_purged",
        actor_type="system",
        metadata={"accounts": len(found), "customers": len(summary["customers_removed"]), "files": len(files)},
    )
    return summary


def purge_all_except(api, keep_numbers=(), *, keep_emails=(), confirm=False):
    """Purge every account except those named, skipping anything that looks real.

    keep_emails keeps every account those sign-ins can reach. Accounts with a
    paid subscription, a legal hold or uploaded meter readings are never swept
    up in bulk; they are reported so a person can decide.
    """
    keep = {api.normalize_account_number(n) for n in keep_numbers if str(n or "").strip()}
    emails = [api.clean_email(e) for e in keep_emails if str(e or "").strip()]
    if emails:
        with api.get_db_connection() as conn:
            reachable = conn.execute(
                f"""SELECT DISTINCT accounts.account_number FROM account_access_emails
                    JOIN accounts ON accounts.id = account_access_emails.account_id
                    WHERE account_access_emails.email IN ({_placeholders(emails)})""",
                tuple(emails),
            ).fetchall()
        if not reachable:
            raise ValueError("No account is reachable by " + ", ".join(emails) + ". Nothing was purged.")
        keep |= {row["account_number"] for row in reachable}
    if not keep:
        raise ValueError("Name at least one account or email to keep.")
    with api.get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT accounts.account_number,
                   EXISTS (SELECT 1 FROM customer_billing b WHERE b.account_id = accounts.id
                           AND b.subscription_status IN ('active', 'trialing', 'past_due')) AS paid,
                   EXISTS (SELECT 1 FROM account_legal_holds h WHERE h.account_id = accounts.id
                           AND h.status = 'active') AS held,
                   EXISTS (SELECT 1 FROM interval_readings r WHERE r.account_id = accounts.id) AS has_readings
            FROM accounts
            ORDER BY accounts.id
            """
        ).fetchall()
    missing = sorted(keep - {row["account_number"] for row in rows})
    if missing:
        raise ValueError("Account to keep was not found: " + ", ".join(missing))
    targets, skipped = [], []
    for row in rows:
        number = row["account_number"]
        if number in keep:
            continue
        reasons = [label for label, flag in (("paid", row["paid"]), ("legal hold", row["held"]),
                                             ("has meter readings", row["has_readings"])) if flag]
        if reasons:
            skipped.append({"account_number": number, "reasons": reasons})
        else:
            targets.append(number)
    summary = purge_accounts(api, targets, confirm=confirm) if targets else {
        "accounts": [], "customers_removed": [], "files": 0, "rows": 0, "confirmed": confirm}
    summary["kept"] = sorted(keep)
    summary["kept_for_emails"] = emails
    summary["accounts_count"] = len(summary["accounts"])
    summary["customers_removed_count"] = len(summary["customers_removed"])
    summary["skipped_for_review"] = skipped
    return summary


# --- The old built-in placeholder ---------------------------------------------------------------

PLACEHOLDER_NAME = "Primary account"
# Filed automatically and worth nothing without the account: safe to drop with an empty placeholder.
PLACEHOLDER_DISPOSABLE_TABLES = ("weather_daily_cache",)
PROFILE_FIELDS = (
    "address", "zip_code", "occupant_count", "year_built", "square_footage", "heating_system",
    "cooling_system", "water_heater", "notes", "latitude", "longitude", "weather_location",
)
ACCOUNT_FIELDS = ("energy_company", "baseline_date", "meter_value", "disabled_at")


def _tables_with_account_id(api, conn):
    """Every table that files rows under an account, found by looking rather than from a list."""
    if conn.kind == "postgres":
        rows = conn.execute(
            """SELECT c.table_name AS name FROM information_schema.columns c
               JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
               WHERE c.table_schema = current_schema() AND c.column_name = 'account_id' AND t.table_type = 'BASE TABLE'"""
        ).fetchall()
        return sorted(str(row["name"]) for row in rows)
    names = [str(row["name"]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
    return sorted(name for name in names if "account_id" in api.table_columns(conn, name))


def placeholder_report(api, conn):
    """What is filed under the old placeholder account. None when there is no such account.

    Counts only: which tables hold rows and how many. "empty" is true only when the account
    was never filled in and nothing that matters points at it.
    """
    row = conn.execute("SELECT * FROM accounts WHERE account_number = ?", (api.LEGACY_ACCOUNT_NUMBER,)).fetchone()
    if row is None:
        return None
    account = dict(row)
    account_id = int(account["id"])
    filled_in = [name for name in ACCOUNT_FIELDS if str(account.get(name) or "").strip()]
    if str(account.get("display_name") or "") != PLACEHOLDER_NAME:
        filled_in.insert(0, "display_name")
    holds, disposable = {}, {}
    for table in _tables_with_account_id(api, conn):
        count = int(conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE account_id = ?", (account_id,)).fetchone()["n"])
        if not count:
            continue
        if table in PLACEHOLDER_DISPOSABLE_TABLES:
            disposable[table] = count
        elif table == "household_profiles" and _profile_is_blank(api, conn, account_id):
            disposable[table] = count
        else:
            holds[table] = count
    for table in OAUTH_STATE_TABLES:
        if api.table_columns(conn, table):
            count = int(conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE account_number = ?", (api.LEGACY_ACCOUNT_NUMBER,)).fetchone()["n"])
            if count:
                holds[table] = count
    return {
        "account_number": api.LEGACY_ACCOUNT_NUMBER, "account_id": account_id, "created_at": str(account.get("created_at") or ""),
        "filled_in": filled_in, "holds": holds, "disposable": disposable, "empty": not filled_in and not holds,
    }


def _profile_is_blank(api, conn, account_id):
    columns = api.table_columns(conn, "household_profiles")
    row = conn.execute("SELECT * FROM household_profiles WHERE account_id = ?", (account_id,)).fetchone()
    return row is None or not any(str(row[name] if row[name] is not None else "").strip() for name in PROFILE_FIELDS if name in columns)


def remove_empty_placeholder(api, conn):
    """Delete the old placeholder account if, and only if, nothing is filed under it.

    Runs inside the schema transaction at start-up. Returns "absent", "removed" or "kept".
    A placeholder that holds anything is never touched here; a person decides, using the report.
    """
    report = placeholder_report(api, conn)
    if report is None:
        return "absent"
    if not report["empty"]:
        api.get_application_logger().warning(json.dumps(
            {"event": "account.placeholder_kept", "filled_in": report["filled_in"], "holds": report["holds"]},
            sort_keys=True, separators=(",", ":")))
        return "kept"
    account_id = report["account_id"]
    # A savepoint, so that if the delete is refused for any reason the app still starts with the row in place.
    conn.execute("SAVEPOINT remove_placeholder")
    try:
        for table in report["disposable"]:
            conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
        if "last_account_id" in api.table_columns(conn, "customer_users"):
            conn.execute("UPDATE customer_users SET last_account_id = NULL WHERE last_account_id = ?", (account_id,))
        conn.execute("DELETE FROM accounts WHERE id = ? AND account_number = ?", (account_id, api.LEGACY_ACCOUNT_NUMBER))
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT remove_placeholder")
        conn.execute("RELEASE SAVEPOINT remove_placeholder")
        api.log_handled_exception("account.placeholder_removal_failed", exc)
        return "kept"
    conn.execute("RELEASE SAVEPOINT remove_placeholder")
    api.get_application_logger().info(json.dumps({"event": "account.placeholder_removed"}))
    return "removed"
