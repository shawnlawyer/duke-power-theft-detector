"""Utility commission review: the account holder decides, the reviewer only reads.

Three things have to be true before a reviewer can open a home:

1. The home's service address is in the state the commission covers.
2. Someone who manages the home has turned sharing on for that commission, and has not turned it off.
3. The reviewer was approved by the site owner. An email address at the commission's domain is what
   lets a person ask; it is not the approval.

Every check is made against the database on each request, so turning sharing off or removing a
reviewer takes effect on their next click, whatever session they already hold.
"""
from __future__ import annotations

import re

# Bump when the list in VISIBLE changes, so each permission records which wording was agreed to.
CONSENT_VERSION = "2026-12-07"

# Shown to the account holder before they decide. Keep in step with what a reviewer can open.
VISIBLE = (
    "Every reading on file for this home and every report built from them: daily, weekly, monthly, "
    "yearly, hourly pattern, spike intervals and side-by-side comparisons",
    "The home's profile: service address, utility, people in the home, size, heating, cooling and water heater",
    "Everything listed in the home: appliances and other loads, and the breaker box",
    "Dated notes and day labels written for this home, and the rules used to flag days",
    "Where the home is on a map, and how it compares with other homes whose owners also allowed this commission",
)
HIDDEN = (
    "Your sign-in, password, email address and the other people you gave access to",
    "Billing, payment and subscription details",
    "Questions asked in the Household Guide and the answers given",
    "Any way to change, upload, download or delete anything",
)

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
# Longest names first, so "West Virginia" is not read as "Virginia".
_STATE_NAMES = sorted(((name.lower(), code) for code, name in STATES.items()), key=lambda item: -len(item[0]))
_STREET_WORD = r"(?:st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|ln|lane|way|ct|court|pl|place|hwy|highway|pkwy|parkway|cir|circle|ter|terrace)\b"
_TRAILING_STATE = re.compile(r"(?:,|\s)\s*([A-Za-z]{2})\.?(?:\s+\d{5}(?:-\d{4})?)?\s*$")


def state_from_address(address: str | None) -> str | None:
    """The state a service address is in, read from how the address ends.

    Only the end of the address is trusted for a two-letter code ("..., Raleigh, NC 27601"), because
    "IN", "OR", "ME" and "OK" are also ordinary words. A state written out in full counts anywhere.
    A ZIP code on its own is not used to pick a state.
    """
    text = " ".join(str(address or "").split())
    if not text:
        return None
    match = _TRAILING_STATE.search(text)
    if match and match.group(1).upper() in STATES:
        return match.group(1).upper()
    lowered = text.lower()
    if re.search(r"\bwashington,?\s+d\.?c\.?\b", lowered):
        return "DC"
    for name, code in _STATE_NAMES:
        if code == "DC":
            if "district of columbia" in lowered:
                return code
            continue
        if re.search(rf"(?:^|[\s,]){re.escape(name)}(?:$|[\s,.])", lowered):
            if re.search(rf"{re.escape(name)}\s+{_STREET_WORD}", lowered):
                continue        # "100 Indiana Ave" is a street, not the state.
            return code
    return None


def ensure_tables(api, conn) -> None:
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    number = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS commission_consents (
            id {id_type}, account_id {number} NOT NULL, commission_id {number} NOT NULL,
            consent_version TEXT NOT NULL, granted_by_kind TEXT NOT NULL, granted_by_email TEXT NOT NULL,
            granted_at TEXT NOT NULL, revoked_at TEXT, revoked_by_kind TEXT, revoked_by_email TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_commission_consents_account ON commission_consents (account_id, commission_id)"
    )
    organization_columns = api.table_columns(conn, "commission_organizations")
    for column in ("website", "source_url", "verified_on", "coverage_note"):
        if organization_columns and column not in organization_columns:
            conn.execute(f"ALTER TABLE commission_organizations ADD COLUMN {column} TEXT")
    if api.table_exists(conn, "household_profiles") and "jurisdiction_code" in api.table_columns(conn, "household_profiles"):
        # Homes saved before every state was recognised: read the state from the address already on file.
        for row in conn.execute(
            "SELECT account_id, address FROM household_profiles WHERE jurisdiction_code IS NULL AND address IS NOT NULL"
        ).fetchall():
            state = state_from_address(row["address"])
            if state:
                conn.execute("UPDATE household_profiles SET jurisdiction_code = ? WHERE account_id = ?",
                             (state, int(row["account_id"])))
    reviewer_columns = api.table_columns(conn, "staff_commission_access")
    for column in ("approved_at", "approved_by"):
        if reviewer_columns and column not in reviewer_columns:
            conn.execute(f"ALTER TABLE staff_commission_access ADD COLUMN {column} TEXT")


# --- What the account holder sees and decides ---------------------------------------------


def for_account(api, account_number: str) -> dict[str, object]:
    """The commissions that cover this home, each with whether sharing is on."""
    with api.get_db_connection() as conn:
        account = conn.execute(
            """
            SELECT accounts.id, household_profiles.address, household_profiles.jurisdiction_code
            FROM accounts LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            WHERE accounts.account_number = ?
            """,
            (str(account_number),),
        ).fetchone()
        if account is None:
            return {"state": None, "state_name": None, "has_address": False, "commissions": []}
        state = str(account["jurisdiction_code"] or "").upper() or None
        commissions = []
        if state:
            rows = conn.execute(
                """
                SELECT id, name, jurisdiction_code, website, coverage_note
                FROM commission_organizations
                WHERE is_active = 1 AND jurisdiction_code = ?
                ORDER BY name
                """,
                (state,),
            ).fetchall()
            for row in rows:
                consent = conn.execute(
                    """
                    SELECT granted_at, granted_by_email, consent_version FROM commission_consents
                    WHERE account_id = ? AND commission_id = ? AND revoked_at IS NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (int(account["id"]), int(row["id"])),
                ).fetchone()
                last_off = conn.execute(
                    """
                    SELECT revoked_at FROM commission_consents
                    WHERE account_id = ? AND commission_id = ? AND revoked_at IS NOT NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (int(account["id"]), int(row["id"])),
                ).fetchone()
                reviewers = conn.execute(
                    "SELECT COUNT(*) AS count FROM staff_commission_access WHERE commission_id = ? AND approved_at IS NOT NULL",
                    (int(row["id"]),),
                ).fetchone()
                commissions.append({
                    **dict(row),
                    "allowed": consent is not None,
                    "allowed_at": None if consent is None else consent["granted_at"],
                    "allowed_by": None if consent is None else consent["granted_by_email"],
                    "stopped_at": None if last_off is None else last_off["revoked_at"],
                    "reviewer_count": int(reviewers["count"] or 0),
                })
    return {
        "state": state,
        "state_name": STATES.get(state or ""),
        "has_address": bool(str(account["address"] or "").strip()),
        "commissions": commissions,
    }


def allow(api, account_number: str, commission_id: int, *, by_kind: str, by_email: str) -> dict[str, object]:
    """Turn sharing on for one commission. Only a commission that covers the home's state can be chosen."""
    with api.get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.id AS account_id, commission_organizations.id AS commission_id, commission_organizations.name
            FROM accounts
            JOIN household_profiles ON household_profiles.account_id = accounts.id
            JOIN commission_organizations
              ON commission_organizations.jurisdiction_code = household_profiles.jurisdiction_code
            WHERE accounts.account_number = ? AND commission_organizations.id = ? AND commission_organizations.is_active = 1
            """,
            (str(account_number), int(commission_id)),
        ).fetchone()
        if row is None:
            raise ValueError("That commission does not cover this home's state.")
        active = conn.execute(
            "SELECT id FROM commission_consents WHERE account_id = ? AND commission_id = ? AND revoked_at IS NULL",
            (int(row["account_id"]), int(row["commission_id"])),
        ).fetchone()
        if active is None:
            conn.execute(
                """
                INSERT INTO commission_consents (
                    account_id, commission_id, consent_version, granted_by_kind, granted_by_email, granted_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (int(row["account_id"]), int(row["commission_id"]), CONSENT_VERSION, str(by_kind), str(by_email),
                 api.timestamp_now()),
            )
            conn.commit()
    return {"id": int(row["commission_id"]), "name": str(row["name"]), "changed": active is None}


def stop(api, account_number: str, commission_id: int, *, by_kind: str, by_email: str) -> dict[str, object]:
    """Turn sharing off. The record of when it was on is kept; the access is gone at once."""
    with api.get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.id AS account_id, commission_organizations.name
            FROM accounts, commission_organizations
            WHERE accounts.account_number = ? AND commission_organizations.id = ?
            """,
            (str(account_number), int(commission_id)),
        ).fetchone()
        if row is None:
            raise ValueError("That commission is not on file.")
        changed = conn.execute(
            """
            UPDATE commission_consents SET revoked_at = ?, revoked_by_kind = ?, revoked_by_email = ?
            WHERE account_id = ? AND commission_id = ? AND revoked_at IS NULL
            """,
            (api.timestamp_now(), str(by_kind), str(by_email), int(row["account_id"]), int(commission_id)),
        ).rowcount
        conn.commit()
    return {"id": int(commission_id), "name": str(row["name"]), "changed": bool(changed)}


# --- What a reviewer may open --------------------------------------------------------------

_ALLOWED_ACCOUNTS = """
    FROM commission_consents
    JOIN accounts ON accounts.id = commission_consents.account_id
    JOIN commission_organizations ON commission_organizations.id = commission_consents.commission_id
    JOIN household_profiles ON household_profiles.account_id = accounts.id
    WHERE commission_consents.commission_id = ?
      AND commission_consents.revoked_at IS NULL
      AND commission_organizations.is_active = 1
      AND household_profiles.jurisdiction_code = commission_organizations.jurisdiction_code
"""


def reviewer_ready(commission: dict[str, object] | None) -> bool:
    """An owner previewing the commission view counts; a reviewer counts once approved."""
    return bool(commission) and bool(commission.get("preview") or commission.get("approved_at"))


def can_view(api, commission: dict[str, object] | None, account_number: str | None) -> bool:
    if not reviewer_ready(commission) or not account_number:
        return False
    with api.get_db_connection() as conn:
        row = conn.execute(
            f"SELECT 1 {_ALLOWED_ACCOUNTS} AND accounts.account_number = ? LIMIT 1",
            (int(commission["id"]), str(account_number)),
        ).fetchone()
    return row is not None


def allowed_accounts(api, commission: dict[str, object] | None) -> list[dict[str, object]]:
    if not reviewer_ready(commission):
        return []
    with api.get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT DISTINCT accounts.id, accounts.account_number, accounts.display_name,
                   accounts.energy_company, accounts.baseline_date, accounts.meter_value,
                   household_profiles.address
            {_ALLOWED_ACCOUNTS}
            ORDER BY accounts.display_name, accounts.account_number
            """,
            (int(commission["id"]),),
        ).fetchall()
    return [serialized for row in rows if (serialized := api.serialize_account_row(row)) is not None]


# --- Reviewers: asked, then approved by the owner -----------------------------------------


def reviewers(api) -> list[dict[str, object]]:
    with api.get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT staff_users.id, staff_users.email, staff_users.full_name, staff_users.is_active,
                   staff_users.last_login_at, staff_commission_access.created_at AS asked_at,
                   staff_commission_access.approved_at, staff_commission_access.approved_by,
                   commission_organizations.name AS commission_name
            FROM staff_commission_access
            JOIN staff_users ON staff_users.id = staff_commission_access.staff_user_id
            JOIN commission_organizations ON commission_organizations.id = staff_commission_access.commission_id
            ORDER BY staff_commission_access.approved_at IS NOT NULL, staff_commission_access.created_at DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def approve(api, reviewer_id: int, *, by_email: str) -> dict[str, object]:
    with api.get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT staff_users.email, staff_commission_access.approved_at
            FROM staff_commission_access JOIN staff_users ON staff_users.id = staff_commission_access.staff_user_id
            WHERE staff_commission_access.staff_user_id = ?
            """,
            (int(reviewer_id),),
        ).fetchone()
        if row is None:
            raise ValueError("That reviewer is not on file.")
        if not row["approved_at"]:
            conn.execute(
                "UPDATE staff_commission_access SET approved_at = ?, approved_by = ?, updated_at = ? WHERE staff_user_id = ?",
                (api.timestamp_now(), str(by_email), api.timestamp_now(), int(reviewer_id)),
            )
            conn.commit()
    return {"email": str(row["email"]), "changed": not row["approved_at"]}


def withdraw(api, reviewer_id: int) -> dict[str, object]:
    """Take a reviewer's approval back. They keep a sign-in and see nothing."""
    with api.get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT staff_users.email FROM staff_commission_access
            JOIN staff_users ON staff_users.id = staff_commission_access.staff_user_id
            WHERE staff_commission_access.staff_user_id = ?
            """,
            (int(reviewer_id),),
        ).fetchone()
        if row is None:
            raise ValueError("That reviewer is not on file.")
        conn.execute(
            "UPDATE staff_commission_access SET approved_at = NULL, approved_by = NULL, updated_at = ? WHERE staff_user_id = ?",
            (api.timestamp_now(), int(reviewer_id)),
        )
        conn.commit()
    return {"email": str(row["email"])}
