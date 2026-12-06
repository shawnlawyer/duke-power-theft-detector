"""A form submitted twice is done once.

Clicking a button twice, pressing Enter twice, or the browser re-sending a POST after a lost
response all arrive as two identical requests. Each form on a page carries a random `_submit_id`
(added by static/form-guard.js). The first request with a given id and body does the work; a
repeat is answered with the first one's result (the same redirect and the same messages) and the
work is not done again.

What counts as "the same submission": same endpoint, same signed-in person or browser session,
same `_submit_id`, and the same form values. Change any field and it is a new submission. A fresh
page load gets fresh ids, so doing something a second time on purpose always works.

Only results that are redirects are kept. A page re-shown with validation errors, or a failure, is
forgotten immediately so the person can correct it and submit again.

This is a safety net for every form. Money-moving code does not rely on it: checkout, payouts and
sign-up each have their own guards, because a request can also arrive without the script.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import time
from datetime import datetime, timedelta

RUNNING_STALE_SECONDS = 90     # A first request still "running" after this long has died.
REPLAY_SECONDS = 600           # How long a finished result is replayed to an identical repeat.
KEEP_SECONDS = 3600            # Rows older than this are deleted.
WAIT_SECONDS = 4.0             # How long a repeat waits for the first request to finish.
EXEMPT_ENDPOINTS = {"stripe_webhook", "stripe_connect_webhook", "xcel_notification"}
SUBMIT_ID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
FIELD = "_submit_id"


def ensure_tables(api, conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS form_submissions (
            submission_key TEXT PRIMARY KEY, endpoint TEXT NOT NULL, status TEXT NOT NULL,
            sealed_result TEXT, created_at TEXT NOT NULL, finished_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_form_submissions_created ON form_submissions (created_at)")


def _ago(seconds: float) -> str:
    return (datetime.now() - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def key_for(api, request, session) -> str | None:
    """The identity of this submission, or None when the form carries no usable id."""
    if request.method != "POST" or not request.endpoint or request.endpoint in EXEMPT_ENDPOINTS:
        return None
    submit_id = request.form.get(FIELD) or ""
    if not SUBMIT_ID.match(submit_id):
        return None
    who = "|".join(str(session.get(name) or "") for name in ("staff_user_id", "customer_user_id", "_csrf_token"))
    who += "|" + str(request.cookies.get(getattr(api, "AFFILIATE_SESSION_COOKIE", "hew_affiliate")) or "")[:200]
    body = hashlib.sha256()
    for name in sorted(request.form.keys()):
        if name in (FIELD, "_csrf_token"):
            continue
        for value in request.form.getlist(name):
            body.update(f"{name}\x1f{value}\x1e".encode("utf-8", "replace"))
    for name in sorted(request.files.keys()):
        for upload in request.files.getlist(name):
            body.update(f"file:{name}\x1f{upload.filename}\x1f{upload.mimetype}\x1e".encode("utf-8", "replace"))
    material = "\x1d".join((request.endpoint, request.path, who, submit_id, body.hexdigest()))
    return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()


def _read(api, key: str) -> dict | None:
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM form_submissions WHERE submission_key = ?", (key,)).fetchone()
    return dict(row) if row is not None else None


def _state(api, row: dict | None) -> tuple[str, dict | None]:
    if row is None:
        return "gone", None
    if row["status"] == "done" and str(row["created_at"]) >= _ago(REPLAY_SECONDS):
        try:
            return "done", json.loads(api.unseal_secret_value(str(row["sealed_result"])) or "")
        except Exception:
            return "expired", None
    if row["status"] == "running" and str(row["created_at"]) >= _ago(RUNNING_STALE_SECONDS):
        return "running", None
    return "expired", None


def begin(api, key: str, endpoint: str) -> tuple[str, dict | None]:
    """Claim this submission. Returns ("new", None), ("done", result) or ("running", None)."""
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        if random.random() < 0.02:
            conn.execute("DELETE FROM form_submissions WHERE created_at < ?", (_ago(KEEP_SECONDS),))
        inserted = conn.execute(
            "INSERT INTO form_submissions (submission_key, endpoint, status, created_at) VALUES (?, ?, 'running', ?) ON CONFLICT (submission_key) DO NOTHING",
            (key, endpoint[:120], timestamp),
        ).rowcount
        conn.commit()
    if inserted:
        return "new", None
    for _attempt in range(2):
        row = _read(api, key)
        state, result = _state(api, row)
        if state in ("done", "running"):
            return state, result
        with api.get_db_connection() as conn:
            if row is None:
                took = conn.execute(
                    "INSERT INTO form_submissions (submission_key, endpoint, status, created_at) VALUES (?, ?, 'running', ?) ON CONFLICT (submission_key) DO NOTHING",
                    (key, endpoint[:120], timestamp),
                ).rowcount
            else:
                # Too old to replay, or a first request that died. Take it over, but only if nobody else just did.
                took = conn.execute(
                    """UPDATE form_submissions SET status = 'running', sealed_result = NULL, created_at = ?, finished_at = NULL
                       WHERE submission_key = ? AND status = ? AND created_at = ?""",
                    (timestamp, key, row["status"], row["created_at"]),
                ).rowcount
            conn.commit()
        if took:
            return "new", None
    return "running", None


def wait(api, key: str, seconds: float = WAIT_SECONDS) -> tuple[str, dict | None]:
    """The first request is still working. Wait briefly for its result."""
    deadline = time.monotonic() + seconds
    while True:
        state, result = _state(api, _read(api, key))
        if state != "running" or time.monotonic() >= deadline:
            return state, result
        time.sleep(0.2)


def finish(api, key: str, location: str, flashes: list) -> None:
    sealed = api.seal_secret_value(json.dumps({"location": location, "flashes": flashes}, separators=(",", ":")))
    with api.get_db_connection() as conn:
        conn.execute(
            "UPDATE form_submissions SET status = 'done', sealed_result = ?, finished_at = ? WHERE submission_key = ? AND status = 'running'",
            (sealed, api.timestamp_now(), key),
        )
        conn.commit()


def release(api, key: str) -> None:
    """Forget a submission that did not end in a result worth replaying, so it can be tried again."""
    with api.get_db_connection() as conn:
        conn.execute("DELETE FROM form_submissions WHERE submission_key = ? AND status = 'running'", (key,))
        conn.commit()
