"""The rules that decide what gets flagged, saved for each home.

Time zone, the night window and the two thresholds used to be typed into the upload form and applied
only to the page that followed. They are now kept per account and used by every page of that home.
A value given with a request still wins for that request; without one the saved value is used, and
without a saved value the standard one.
"""
from __future__ import annotations

FIELDS = ("tz", "night_start", "night_end", "min_night_kw", "night_multiplier")


def ensure_tables(api, conn) -> None:
    number = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    real = "DOUBLE PRECISION" if conn.kind == "postgres" else "REAL"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS account_alert_rules (
            account_id {number} PRIMARY KEY, tz TEXT NOT NULL, night_start TEXT NOT NULL, night_end TEXT NOT NULL,
            min_night_kw {real} NOT NULL, night_multiplier {real} NOT NULL, updated_at TEXT NOT NULL
        )
    """)


def saved(api, account_number: str | None) -> dict:
    """The rules saved for this home, or {} when it uses the standard ones."""
    number = api.normalize_account_number(account_number)
    if not number:
        return {}
    with api.get_db_connection() as conn:
        row = conn.execute(
            "SELECT r.tz, r.night_start, r.night_end, r.min_night_kw, r.night_multiplier FROM account_alert_rules r"
            " JOIN accounts a ON a.id = r.account_id WHERE a.account_number = ?", (number,),
        ).fetchone()
    return {} if row is None else {name: row[name] for name in FIELDS}


def for_account(api, account_number: str | None, form_like=None) -> dict:
    """The rules to use now: what the request gave, else what is saved for the home, else the standard ones."""
    values = dict(saved(api, account_number))
    if form_like is not None:
        for name in FIELDS:
            given = form_like.get(name)
            if given is not None and str(given).strip() != "":
                values[name] = given
    return api.parse_settings(values)


def save(api, account: dict, form_like) -> dict:
    settings = api.parse_settings(form_like)          # The same checks as everywhere else the rules are read.
    if settings["night_start"] == settings["night_end"]:
        raise ValueError("The night window needs a start and an end that differ.")
    with api.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO account_alert_rules (account_id, tz, night_start, night_end, min_night_kw, night_multiplier, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (account_id) DO UPDATE SET tz = excluded.tz, night_start = excluded.night_start,"
            " night_end = excluded.night_end, min_night_kw = excluded.min_night_kw, night_multiplier = excluded.night_multiplier,"
            " updated_at = excluded.updated_at",
            (int(account["id"]), settings["tz"], settings["night_start"], settings["night_end"],
             float(settings["min_night_kw"]), float(settings["night_multiplier"]), api.timestamp_now()),
        )
        conn.commit()
    return settings


def reset(api, account: dict) -> None:
    with api.get_db_connection() as conn:
        conn.execute("DELETE FROM account_alert_rules WHERE account_id = ?", (int(account["id"]),))
        conn.commit()
