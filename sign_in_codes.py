"""A short code sent by email as the second step of a sign-in.

Used where a sign-in starts with a password: knowing the password is the first step, and
reading a code from the account's own inbox is the second. (Customer and staff sign-in already
goes through the inbox or a passkey, so a second emailed code there would be the same step twice.)

A code is six digits, lasts ten minutes and can be tried five times. Only one is emailed to a
person every ten minutes: signing in again inside that time carries on with the code already
sent, and nothing new goes out. Only a keyed hash of a code is stored. The browser holds a signed
reference to the pending sign-in, never the code and never a session: nothing is signed in until
the code is right.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from uuid import uuid4

CODE_SECONDS = 10 * 60
SEND_EVERY_SECONDS = 10 * 60
MAX_TRIES = 5


def ensure_tables(conn) -> None:
    identity = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    big = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS sign_in_codes (
            id {identity},
            public_id TEXT NOT NULL UNIQUE,
            scope TEXT NOT NULL,
            subject_id {big} NOT NULL,
            code_hash TEXT NOT NULL,
            expires_epoch {big} NOT NULL,
            sent_epoch {big} NOT NULL,
            tries INTEGER NOT NULL DEFAULT 0,
            used INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sign_in_codes_subject ON sign_in_codes (scope, subject_id)")


def _hash(api, public_id: str, code: str) -> str:
    return hmac.new(str(api.get_app_secret()).encode(), f"{public_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def tidy(code: object) -> str:
    """What was typed, as digits only: spaces and dashes are how people copy a code."""
    return "".join(char for char in str(code or "") if char.isdigit())


def _one_at_a_time(conn, scope: str, subject_id: int) -> None:
    """Hold this person's sign-in until the transaction ends, so two requests at once send one code."""
    if conn.kind == "postgres":
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (f"sign_in_code:{scope}:{int(subject_id)}",))
    else:
        # SQLite has one writer at a time; a write that changes nothing takes that place now.
        conn.execute("UPDATE sign_in_codes SET used = used WHERE scope = ? AND subject_id = ?", (scope, int(subject_id)))


def _usable(row, now: int) -> bool:
    return not int(row["used"]) and int(row["expires_epoch"]) >= now and int(row["tries"]) < MAX_TRIES


def start(api, scope: str, subject_id: int) -> tuple[str | None, str | None, int]:
    """Begin the second step for someone whose password was right. Returns (reference, code, wait).

    A code to send:                        (reference, code, 0).
    One was sent in the last ten minutes:  (its reference, None, seconds until another may be sent)
                                           when it can still be entered, else (None, None, seconds).
    """
    public_id, code, now = uuid4().hex, _new_code(), int(time.time())
    with api.get_db_connection() as conn:
        _one_at_a_time(conn, scope, subject_id)
        newest = conn.execute(
            "SELECT * FROM sign_in_codes WHERE scope = ? AND subject_id = ? ORDER BY id DESC LIMIT 1", (scope, int(subject_id))
        ).fetchone()
        if newest is not None and 0 <= now - int(newest["sent_epoch"]) < SEND_EVERY_SECONDS:
            conn.commit()
            wait = SEND_EVERY_SECONDS - (now - int(newest["sent_epoch"]))
            return (str(newest["public_id"]) if _usable(newest, now) else None), None, wait
        # One pending sign-in per person: an older one stops working when a new one starts.
        conn.execute("UPDATE sign_in_codes SET used = 1 WHERE scope = ? AND subject_id = ? AND used = 0", (scope, int(subject_id)))
        conn.execute("DELETE FROM sign_in_codes WHERE expires_epoch < ?", (now - 24 * 60 * 60,))
        conn.execute(
            "INSERT INTO sign_in_codes (public_id, scope, subject_id, code_hash, expires_epoch, sent_epoch, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (public_id, scope, int(subject_id), _hash(api, public_id, code), now + CODE_SECONDS, now, api.timestamp_now()),
        )
        conn.commit()
    return public_id, code, 0


def forget(api, scope: str, public_id: str) -> None:
    """Drop a sign-in whose code never left: an email that was not sent does not use up the ten minutes."""
    with api.get_db_connection() as conn:
        conn.execute("DELETE FROM sign_in_codes WHERE public_id = ? AND scope = ?", (str(public_id), scope))
        conn.commit()


def pending(api, scope: str, public_id: str | None) -> dict | None:
    """The sign-in still waiting for its code, or None if there is none, it ran out, or it was used up."""
    if not public_id:
        return None
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM sign_in_codes WHERE public_id = ? AND scope = ?", (str(public_id), scope)).fetchone()
    return dict(row) if row is not None and _usable(row, int(time.time())) else None


def check(api, scope: str, public_id: str | None, typed: object) -> tuple[int | None, str]:
    """Try a code. Returns (who it is, "ok") or (None, why not): "wrong", "expired".

    A right code works once. Each wrong one is counted before it is compared, so two requests
    at once cannot get more tries than one.
    """
    waiting = pending(api, scope, public_id)
    if waiting is None:
        return None, "expired"
    with api.get_db_connection() as conn:
        counted = conn.execute(
            "UPDATE sign_in_codes SET tries = tries + 1 WHERE id = ? AND used = 0 AND tries < ?", (int(waiting["id"]), MAX_TRIES)
        ).rowcount
        conn.commit()
        if counted != 1:
            return None, "expired"
        if not hmac.compare_digest(str(waiting["code_hash"]), _hash(api, waiting["public_id"], tidy(typed))):
            return None, "wrong" if int(waiting["tries"]) + 1 < MAX_TRIES else "expired"
        taken = conn.execute("UPDATE sign_in_codes SET used = 1 WHERE id = ? AND used = 0", (int(waiting["id"]),)).rowcount
        conn.commit()
    return (int(waiting["subject_id"]), "ok") if taken == 1 else (None, "expired")
