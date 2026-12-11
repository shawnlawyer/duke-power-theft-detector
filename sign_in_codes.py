"""A short code sent by email as the second step of a sign-in.

Used where a sign-in starts with a password: knowing the password is the first step, and
reading a code from the account's own inbox is the second. (Customer and staff sign-in already
goes through the inbox or a passkey, so a second emailed code there would be the same step twice.)

A code is six digits, lasts ten minutes and can be tried five times. Only a keyed hash of it is
stored. The browser holds a signed reference to the pending sign-in, never the code and never
a session: nothing is signed in until the code is right.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from uuid import uuid4

CODE_SECONDS = 10 * 60
MAX_TRIES = 5
MAX_SENDS = 3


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
            tries INTEGER NOT NULL DEFAULT 0,
            sends INTEGER NOT NULL DEFAULT 1,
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


def start(api, scope: str, subject_id: int) -> tuple[str, str]:
    """Begin the second step for someone whose password was right. Returns the reference and the code to send."""
    public_id, code, now = uuid4().hex, _new_code(), int(time.time())
    with api.get_db_connection() as conn:
        # One pending sign-in per person: an older one stops working when a new one starts.
        conn.execute("UPDATE sign_in_codes SET used = 1 WHERE scope = ? AND subject_id = ? AND used = 0", (scope, int(subject_id)))
        conn.execute("DELETE FROM sign_in_codes WHERE expires_epoch < ?", (now - 24 * 60 * 60,))
        conn.execute(
            "INSERT INTO sign_in_codes (public_id, scope, subject_id, code_hash, expires_epoch, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (public_id, scope, int(subject_id), _hash(api, public_id, code), now + CODE_SECONDS, api.timestamp_now()),
        )
        conn.commit()
    return public_id, code


def pending(api, scope: str, public_id: str | None) -> dict | None:
    """The sign-in still waiting for its code, or None if there is none, it ran out, or it was used up."""
    if not public_id:
        return None
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM sign_in_codes WHERE public_id = ? AND scope = ?", (str(public_id), scope)).fetchone()
    if row is None or int(row["used"]) or int(row["expires_epoch"]) < int(time.time()) or int(row["tries"]) >= MAX_TRIES:
        return None
    return dict(row)


def resend(api, scope: str, public_id: str | None) -> str | None:
    """A fresh code for the same pending sign-in. None when no more may be sent."""
    waiting = pending(api, scope, public_id)
    if waiting is None or int(waiting["sends"]) >= MAX_SENDS:
        return None
    code = _new_code()
    with api.get_db_connection() as conn:
        changed = conn.execute(
            "UPDATE sign_in_codes SET code_hash = ?, sends = sends + 1, tries = 0, expires_epoch = ? WHERE id = ? AND used = 0 AND sends < ?",
            (_hash(api, waiting["public_id"], code), int(time.time()) + CODE_SECONDS, int(waiting["id"]), MAX_SENDS),
        ).rowcount
        conn.commit()
    return code if changed == 1 else None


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
