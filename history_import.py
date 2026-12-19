"""Adding a usage file to a home's history without making anyone wait on one long request.

The old importer asked the database three questions for every reading in the file and answered
the browser only when all of them were done. A two-year file is about 73,000 readings, which is
over 200,000 round trips, and the web server stops any request at two minutes.

Here the work is done by the database in a handful of statements, and in stages:

  received   the file is on disk and a job row says so
  reading    the file is parsed and its readings are put in a staging table
  adding     staged readings are merged into the home's history, a few thousand at a time
  succeeded  the file is recorded against the home and the staging rows are gone
  failed     the job stopped, with a sentence the customer can act on

Every stage is committed before the next begins, so a job can be picked up from the last
committed batch by whoever comes next.

Who moves a job forward: when a file is received, the web request starts a separate process
(`python app.py --run-import <id>`) and answers. That process carries the job to the end and
exits. It does not depend on any page staying open, and it is not a thread inside a web worker,
so a recycled worker does not take it down. The job's lease is how everyone can tell it is alive:
it is renewed with every batch, and a job whose lease has run out is shown as interrupted.

Reading is the one stage that holds a whole file in memory, and a large file takes several
hundred megabytes. Files are therefore read one at a time on a server: a job whose turn has not
come stays "received" and is tried again a moment later.

If the process cannot be started, or the server is restarted while it is working, the job waits.
Opening its page starts a new process for it, and if that fails three times the page does the
work itself, a few seconds per request.

What is kept the same as before:

  * A reading is one (home, start, length). A reading already saved is left alone.
  * A reading that is already saved with the same value is "already saved", not an error.
  * A reading saved with a different value is never overwritten, summed or averaged. It is counted,
    and the file's value is kept as a source observation marked as not matching.
  * Every reading in the file is recorded against the file in interval_reading_sources, so a
    utility's data can still be traced and withdrawn.

Importing does not analyse anything. Pages work out their figures from the saved readings when
they are opened.
"""

from __future__ import annotations

import hashlib
import math
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

try:
    import fcntl
except ImportError:                                  # Not a Unix system. Files are then read without taking turns.
    fcntl = None

BATCH_ROWS = 5000
# How long one call to `advance` keeps working before it answers. Well inside the web server's limit.
STEP_SECONDS = 4.0
# A step that has not reported for this long is taken to have died, and another request may take over.
READ_LEASE_SECONDS = 150
ADD_LEASE_SECONDS = 45
# How long the separate process waits before asking again for its turn to read a file.
WAIT_FOR_TURN_SECONDS = 1.0
# A job that is taken over this many times is stopped instead of being retried for ever.
MAX_TAKEOVERS = 4

# The separate process works in longer steps than a web request may.
RUNNER_STEP_SECONDS = 20.0
# A new process is not started for a job more often than this, however many pages ask.
RUNNER_RESTART_SECONDS = 15
# After this many processes have been started for one job, the page does the work itself.
MAX_RUNNER_STARTS = 3

ACTIVE = ("received", "reading", "adding")
FINISHED = ("succeeded", "failed")

NOT_READ = "We could not finish reading this file after several tries. Nothing from it was added. Please try uploading it again."
NOT_FINISHED = "This import was interrupted too many times to finish."


def ensure_tables(conn, table_columns=None) -> None:
    postgres = conn.kind == "postgres"
    identity = "BIGSERIAL PRIMARY KEY" if postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    big = "BIGINT" if postgres else "INTEGER"
    real = "DOUBLE PRECISION" if postgres else "REAL"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS import_jobs (
            id {identity},
            public_id TEXT NOT NULL UNIQUE,
            batch_key TEXT NOT NULL UNIQUE,
            account_id {big} NOT NULL,
            account_number TEXT NOT NULL,
            actor_kind TEXT NOT NULL,
            actor_email TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_name TEXT NOT NULL,
            file_bytes {big} NOT NULL,
            file_sha256 TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('received', 'reading', 'adding', 'succeeded', 'failed')),
            total_count INTEGER,
            staged_count INTEGER NOT NULL DEFAULT 0,
            next_seq INTEGER NOT NULL DEFAULT 0,
            added_count INTEGER NOT NULL DEFAULT 0,
            present_count INTEGER NOT NULL DEFAULT 0,
            conflict_count INTEGER NOT NULL DEFAULT 0,
            adapter_id TEXT NOT NULL DEFAULT '',
            adapter_name TEXT NOT NULL DEFAULT '',
            lease_token TEXT,
            lease_until {real},
            takeovers INTEGER NOT NULL DEFAULT 0,
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_import_jobs_account ON import_jobs (account_id, id)")
    if table_columns is not None:
        # Added after the table first shipped.
        present = table_columns(conn, "import_jobs")
        for name, kind in (("actor_id", big), ("runner_starts", "INTEGER NOT NULL DEFAULT 0"), ("runner_started_at", real)):
            if name not in present:
                conn.execute(f"ALTER TABLE import_jobs ADD COLUMN {name} {kind}")
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS import_staged_readings (
            batch_key TEXT NOT NULL,
            seq INTEGER NOT NULL,
            start_epoch {big} NOT NULL,
            duration_s INTEGER NOT NULL,
            wh {real} NOT NULL,
            kind INTEGER NOT NULL,
            matches INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (batch_key, seq)
        )
    """)


# ---------------------------------------------------------------------------------------------
# The merge itself: file readings into a staging table, then set-based statements into history.
# ---------------------------------------------------------------------------------------------

def stage_frame(conn, batch_key: str, frame) -> dict[str, int]:
    """Put a parsed file's readings where the database can compare them with what is saved.

    A reading repeated in the file with the same value is kept once. A reading repeated with a
    different value is kept as well (kind 2) so that it is recorded as a source that disagrees;
    only the first value in the file can become the saved one.
    """
    if frame.empty:
        raise ValueError("No interval rows were found to import.")
    readings = frame[["start_epoch", "duration_s", "wh"]].copy()
    readings["start_epoch"] = readings["start_epoch"].astype("int64")
    readings["duration_s"] = readings["duration_s"].astype("int64")
    readings["wh"] = readings["wh"].astype("float64")
    if not readings["wh"].map(math.isfinite).all():
        raise ValueError("Interval usage must be a finite number.")
    total = int(len(readings))
    readings["rounded"] = readings["wh"].round(9)
    distinct = readings.drop_duplicates(subset=["start_epoch", "duration_s", "rounded"], keep="first")
    later_value = distinct.duplicated(subset=["start_epoch", "duration_s"], keep="first")
    rows = [
        (batch_key, seq, int(start), int(duration), float(wh), 2 if repeat else 0)
        for seq, (start, duration, wh, repeat) in enumerate(
            zip(distinct["start_epoch"], distinct["duration_s"], distinct["wh"], later_value)
        )
    ]
    conn.execute("DELETE FROM import_staged_readings WHERE batch_key = ?", (batch_key,))
    conn.copy_rows("import_staged_readings", ("batch_key", "seq", "start_epoch", "duration_s", "wh", "kind"), rows)
    return {"total": total, "staged": len(rows), "repeated": total - len(rows)}


def lock_home(conn, account_id: int) -> None:
    """Hold this home until the transaction ends, so two imports cannot compare and save at once."""
    if conn.kind == "postgres":
        conn.execute("SELECT id FROM accounts WHERE id = ? FOR UPDATE", (account_id,))
    else:
        # SQLite has one writer at a time; a write that changes nothing takes that place now.
        conn.execute("UPDATE accounts SET id = id WHERE id = ?", (account_id,))


def _same(left: float, right: float) -> bool:
    return round(float(left), 9) == round(float(right), 9)


def merge_batch(
    conn,
    *,
    batch_key: str,
    account_id: int,
    source_path: str,
    adapter_id: str,
    guarded_connection_id: int | None,
    imported_at: str,
    low: int,
    high: int,
) -> dict[str, int]:
    """Merge staged readings with low <= seq < high. The caller commits."""
    # One importer at a time per home. The row lock also makes the counts below exact: nothing can
    # save a reading for this home between the comparison and the insert.
    lock_home(conn, account_id)
    span = (batch_key, low, high)
    in_range = int(conn.execute(
        "SELECT COUNT(*) AS n FROM import_staged_readings WHERE batch_key = ? AND seq >= ? AND seq < ?", span
    ).fetchone()["n"])
    if not in_range:
        return {"processed": 0, "added": 0, "present": 0, "conflicts": 0}

    compare = """
        SELECT s.seq AS seq, s.wh AS file_wh, r.wh AS saved_wh
        FROM import_staged_readings s
        JOIN interval_readings r
          ON r.account_id = ? AND r.start_epoch = s.start_epoch AND r.duration_s = s.duration_s
        WHERE s.batch_key = ? AND s.seq >= ? AND s.seq < ? AND s.kind = ?
    """
    saved = conn.execute(compare, (account_id, *span, 0)).fetchall()
    differing = [int(row["seq"]) for row in saved if not _same(row["file_wh"], row["saved_wh"])]

    added = conn.execute(
        """
        INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at)
        SELECT ?, s.start_epoch, s.duration_s, s.wh, ?, ?
        FROM import_staged_readings s
        WHERE s.batch_key = ? AND s.seq >= ? AND s.seq < ? AND s.kind = 0
          AND NOT EXISTS (
              SELECT 1 FROM interval_readings r
              WHERE r.account_id = ? AND r.start_epoch = s.start_epoch AND r.duration_s = s.duration_s
          )
        ON CONFLICT (account_id, start_epoch, duration_s) DO NOTHING
        """,
        (account_id, source_path, imported_at, *span, account_id),
    ).rowcount

    # Later values for a reading the file gives more than once: compared with what is saved now.
    repeats = conn.execute(compare, (account_id, *span, 2)).fetchall()
    differing += [int(row["seq"]) for row in repeats if not _same(row["file_wh"], row["saved_wh"])]
    first_values = in_range - len(repeats)
    if added != first_values - len(saved):
        raise RuntimeError("The readings saved for this home changed while the file was being added.")

    if differing:
        conn.executemany(
            "UPDATE import_staged_readings SET matches = 0 WHERE batch_key = ? AND seq = ?",
            [(batch_key, seq) for seq in differing],
        )
    conn.execute(
        """
        INSERT INTO interval_reading_sources
            (account_id, start_epoch, duration_s, source_path, asserted_wh,
             matches_retained_value, record_kind, adapter_id, guarded_connection_id,
             first_observed_at, last_observed_at)
        SELECT ?, s.start_epoch, s.duration_s, ?, s.wh, s.matches, 'observed_import', ?, ?, ?, ?
        FROM import_staged_readings s
        WHERE s.batch_key = ? AND s.seq >= ? AND s.seq < ?
        ON CONFLICT (account_id, start_epoch, duration_s, source_path, asserted_wh, record_kind)
        DO UPDATE SET last_observed_at = excluded.last_observed_at
        """,
        (account_id, source_path, adapter_id, guarded_connection_id, imported_at, imported_at, *span),
    )
    return {
        "processed": in_range,
        "added": int(added),
        "present": in_range - int(added) - len(differing),
        "conflicts": len(differing),
    }


def record_file(conn, account_id: int, source_path: str, modified_time: float, interval_count: int, imported_at: str) -> None:
    conn.execute(
        """
        INSERT INTO imported_files (account_id, path, modified_time, interval_count, imported_at, service_point_id)
        VALUES (?, ?, ?, ?, ?, NULL)
        ON CONFLICT(account_id, path) DO UPDATE SET
            modified_time = excluded.modified_time,
            interval_count = excluded.interval_count,
            imported_at = excluded.imported_at
        """,
        (account_id, source_path, modified_time, interval_count, imported_at),
    )


def import_frame(
    conn,
    frame,
    *,
    account_id: int,
    source_path: str,
    adapter_id: str,
    guarded_connection_id: int | None,
    imported_at: str,
    modified_time: float,
) -> dict[str, int]:
    """Merge a whole frame inside the caller's transaction: all of it is saved, or none of it."""
    batch_key = f"direct-{uuid4().hex}"
    staged = stage_frame(conn, batch_key, frame)
    counts = {"added": 0, "present": staged["repeated"], "conflicts": 0}
    for low in range(0, staged["staged"], BATCH_ROWS):
        merged = merge_batch(
            conn, batch_key=batch_key, account_id=account_id, source_path=source_path, adapter_id=adapter_id,
            guarded_connection_id=guarded_connection_id, imported_at=imported_at, low=low, high=low + BATCH_ROWS,
        )
        for name in counts:
            counts[name] += merged[name]
    conn.execute("DELETE FROM import_staged_readings WHERE batch_key = ?", (batch_key,))
    record_file(conn, account_id, source_path, modified_time, staged["total"], imported_at)
    return {"total": staged["total"], **counts}


# ---------------------------------------------------------------------------------------------
# Jobs: one uploaded file each.
# ---------------------------------------------------------------------------------------------

def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_job(api, *, account: dict, actor: dict, path: Path, file_name: str) -> tuple[dict, bool]:
    """Record an uploaded file as a job. Returns the job and whether it is new.

    The same file sent twice while the first is still being added (a second click, a retry, a
    second tab) is the same job: the second copy is discarded and the first job is returned.
    """
    digest = file_digest(path)
    now = api.timestamp_now()
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT id FROM accounts WHERE account_number = ?", (account["account_number"],)).fetchone()
        account_id = int(row["id"])
        lock_home(conn, account_id)
        running = conn.execute(
            f"""
            SELECT * FROM import_jobs
            WHERE account_id = ? AND file_sha256 = ? AND status IN ({", ".join("?" for _ in ACTIVE)})
            ORDER BY id ASC LIMIT 1
            """,
            (account_id, digest, *ACTIVE),
        ).fetchone()
        if running is not None:
            conn.commit()
            try:
                Path(path).unlink()
            except OSError:
                pass
            return dict(running), False
        public_id = uuid4().hex
        conn.execute(
            """
            INSERT INTO import_jobs
                (public_id, batch_key, account_id, account_number, actor_kind, actor_email, actor_id, file_path, file_name,
                 file_bytes, file_sha256, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'received', ?, ?)
            """,
            (public_id, f"job-{public_id}", account_id, account["account_number"], actor["kind"],
             str(actor["user"]["email"]), int(actor["user"]["id"]), Path(path).as_posix(), file_name[:200],
             int(Path(path).stat().st_size), digest, now, now),
        )
        conn.commit()
        created = conn.execute("SELECT * FROM import_jobs WHERE public_id = ?", (public_id,)).fetchone()
    return dict(created), True


def find_job(api, public_id: str | None) -> dict | None:
    if not public_id or len(public_id) != 32 or not all(char in "0123456789abcdef" for char in public_id):
        return None
    with api.get_db_connection() as conn:
        row = conn.execute("SELECT * FROM import_jobs WHERE public_id = ?", (public_id,)).fetchone()
    return None if row is None else dict(row)


def recent_for_account(api, account_number: str, limit: int = 5) -> list[dict]:
    with api.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM import_jobs WHERE account_number = ? ORDER BY id DESC LIMIT ?", (account_number, int(limit))
        ).fetchall()
    return [view(dict(row)) for row in rows]


def _count(value: int, one: str, many: str) -> str:
    return f"{value:,} {one if value == 1 else many}"


def view(job: dict) -> dict:
    """What a page or a status request may show about a job. No paths, no account identifiers."""
    status = job["status"]
    total = job["total_count"]
    added, present, conflicts = int(job["added_count"]), int(job["present_count"]), int(job["conflict_count"])
    processed = added + present + conflicts
    lease_until = job["lease_until"]
    held = lease_until is not None and float(lease_until) > time.time()
    # A step was started and never reported back: the request doing it was cut off.
    interrupted = status in ACTIVE and job["lease_token"] is not None and not held
    if status == "received":
        message = "File received. Waiting for its turn to be read."
    elif status == "reading":
        message = "Reading the file."
    elif status == "adding":
        message = f"Adding missing readings. {processed:,} of {int(total):,} checked so far."
    elif status == "succeeded":
        if added:
            message = f"Added {_count(added, 'new reading', 'new readings')}."
            if present:
                message += f" {_count(present, 'reading was', 'readings were')} already saved."
        else:
            message = f"Nothing new to add. {'The one reading' if present == 1 else f'All {present:,} readings'} in this file {'was' if present == 1 else 'were'} already saved."
        if conflicts:
            message += (
                f" {_count(conflicts, 'reading in this file has', 'readings in this file have')} a different value from the one already"
                " saved for the same time. The saved values were kept and nothing was overwritten."
            )
    else:
        message = job["error_message"] or "This file could not be added."
        if added:
            message += f" {_count(added, 'reading', 'readings')} from it {'was' if added == 1 else 'were'} added and {'is' if added == 1 else 'are'} saved. Upload the file again to add the rest."
        elif total is not None:
            message += " Nothing from it was added. Please upload the file again."
    return {
        "id": job["public_id"],
        "status": status,
        "file_name": job["file_name"],
        "total": None if total is None else int(total),
        "processed": processed,
        "added": added,
        "present": present,
        "conflicts": conflicts,
        "working": status in ACTIVE and held,
        "interrupted": interrupted,
        "done": status in FINISHED,
        "failed": status == "failed",
        "message": message,
        "created_at": job["created_at"],
        "finished_at": job["finished_at"],
    }


def _claim(conn, job_id: int, seconds: int) -> str | None:
    """Take the job for one step, unless another request is working on it right now."""
    token, now = uuid4().hex, time.time()
    taken = conn.execute(
        f"""
        UPDATE import_jobs
        SET takeovers = takeovers + (CASE WHEN lease_token IS NULL THEN 0 ELSE 1 END),
            lease_token = ?, lease_until = ?
        WHERE id = ? AND status IN ({", ".join("?" for _ in ACTIVE)}) AND (lease_until IS NULL OR lease_until < ?)
        """,
        (token, now + seconds, job_id, *ACTIVE, now),
    ).rowcount
    conn.commit()
    return token if taken == 1 else None


def _fail(api, job_id: int, token: str, message: str) -> None:
    now = api.timestamp_now()
    with api.get_db_connection() as conn:
        job = conn.execute("SELECT batch_key FROM import_jobs WHERE id = ? AND lease_token = ?", (job_id, token)).fetchone()
        if job is None:
            return
        conn.execute("DELETE FROM import_staged_readings WHERE batch_key = ?", (job["batch_key"],))
        conn.execute(
            """
            UPDATE import_jobs
            SET status = 'failed', error_message = ?, lease_token = NULL, lease_until = NULL, updated_at = ?, finished_at = ?
            WHERE id = ? AND lease_token = ?
            """,
            (message, now, now, job_id, token),
        )
        conn.commit()


class _UnreadableFile(Exception):
    """The file itself is the problem. Trying again would not help."""


class _NotYourTurn(Exception):
    """Another file is being read on this server. This one waits."""


@contextmanager
def reading_turn(api):
    """Hold the server's one place for reading a file into memory, or raise _NotYourTurn.

    The place is a lock on a file next to the uploads. The operating system gives it up when the
    process that holds it ends, however it ends, so a crash cannot leave it taken.
    """
    if fcntl is None:
        yield
        return
    directory = Path(api.OUTPUT_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "import-reading.lock", "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise _NotYourTurn() from exc
        yield


def _read(api, job: dict, token: str) -> None:
    """Parse the file and stage its readings. One transaction: staged in full, or not at all."""
    try:
        parsed = api.parse_interval_file(job["file_path"])
        if parsed.frame.empty:
            raise ValueError("No interval rows were found to import.")
    except api.USER_FACING_EXCEPTION_TYPES as exc:
        raise _UnreadableFile(str(exc)) from exc
    except Exception as exc:
        api.log_handled_exception("history_import.unreadable_file", exc)
        raise _UnreadableFile("This file could not be read. It may be damaged, or it may not be a usage file from your utility.") from exc
    now = api.timestamp_now()
    with api.get_db_connection() as conn:
        try:
            staged = stage_frame(conn, job["batch_key"], parsed.frame)
        except ValueError as exc:
            conn.rollback()
            raise _UnreadableFile(str(exc)) from exc
        moved = conn.execute(
            """
            UPDATE import_jobs
            SET status = 'adding', total_count = ?, staged_count = ?, next_seq = 0, added_count = 0,
                present_count = ?, conflict_count = 0, adapter_id = ?, adapter_name = ?,
                lease_until = ?, updated_at = ?
            WHERE id = ? AND lease_token = ?
            """,
            (staged["total"], staged["staged"], staged["repeated"], parsed.adapter.adapter_id, parsed.adapter.display_name,
             time.time() + ADD_LEASE_SECONDS, now, job["id"], token),
        ).rowcount
        if moved != 1:
            # Another request took the job over while this one was reading. Leave its work alone.
            conn.rollback()
            raise _Superseded()
        conn.commit()


def _add(api, job: dict, token: str, deadline: float) -> bool:
    """Merge batches until the time is up. Returns True when nothing is left to merge.

    One connection for the whole step. Each batch is its own transaction: the readings, their
    source rows and the job's new position and counts are committed together or not at all.
    """
    low, staged = int(job["next_seq"]), int(job["staged_count"])
    with api.get_db_connection() as conn:
        while low < staged:
            now = api.timestamp_now()
            merged = merge_batch(
                conn, batch_key=job["batch_key"], account_id=int(job["account_id"]), source_path=job["file_path"],
                adapter_id=job["adapter_id"], guarded_connection_id=None, imported_at=now, low=low, high=low + BATCH_ROWS,
            )
            moved = conn.execute(
                """
                UPDATE import_jobs
                SET next_seq = ?, added_count = added_count + ?, present_count = present_count + ?,
                    conflict_count = conflict_count + ?, lease_until = ?, updated_at = ?
                WHERE id = ? AND lease_token = ? AND next_seq = ?
                """,
                (low + BATCH_ROWS, merged["added"], merged["present"], merged["conflicts"],
                 time.time() + ADD_LEASE_SECONDS, now, job["id"], token, low),
            ).rowcount
            if moved != 1:
                conn.rollback()
                raise _Superseded()
            conn.commit()
            low += BATCH_ROWS
            if time.monotonic() >= deadline:
                break
    return low >= staged


def _finish(api, job: dict, token: str) -> bool:
    now = api.timestamp_now()
    path = Path(job["file_path"])
    modified = path.stat().st_mtime if path.exists() else time.time()
    with api.get_db_connection() as conn:
        record_file(conn, int(job["account_id"]), job["file_path"], modified, int(job["total_count"]), now)
        conn.execute("DELETE FROM import_staged_readings WHERE batch_key = ?", (job["batch_key"],))
        moved = conn.execute(
            """
            UPDATE import_jobs
            SET status = 'succeeded', lease_token = NULL, lease_until = NULL, updated_at = ?, finished_at = ?
            WHERE id = ? AND lease_token = ?
            """,
            (now, now, job["id"], token),
        ).rowcount
        if moved != 1:
            conn.rollback()
            raise _Superseded()
        conn.commit()
    return True


class _Superseded(Exception):
    """Another request holds the job now."""


def _state(api, public_id: str) -> dict | None:
    job = find_job(api, public_id)
    return None if job is None else view(job)


def advance(api, public_id: str, seconds: float | None = None) -> tuple[dict | None, bool]:
    """Do a few seconds of work on a job. Returns its state and whether this call just finished it.

    Safe to call from several pages at once and after any interruption: only one caller works at a
    time, and each batch is committed together with the position it reached.
    """
    job = find_job(api, public_id)
    if job is None or job["status"] in FINISHED:
        return (None if job is None else view(job)), False
    with api.get_db_connection() as conn:
        token = _claim(conn, int(job["id"]), READ_LEASE_SECONDS if job["status"] != "adding" else ADD_LEASE_SECONDS)
    if token is None:
        return _state(api, public_id), False

    deadline = time.monotonic() + (STEP_SECONDS if seconds is None else seconds)
    finished = False
    try:
        while True:
            job = find_job(api, public_id)
            if job["lease_token"] != token:
                raise _Superseded()
            if int(job["takeovers"]) > MAX_TAKEOVERS:
                _fail(api, int(job["id"]), token, NOT_FINISHED if job["status"] == "adding" else NOT_READ)
                break
            if job["status"] in ("received", "reading"):
                try:
                    with reading_turn(api):
                        if job["status"] == "received":
                            with api.get_db_connection() as conn:
                                conn.execute(
                                    "UPDATE import_jobs SET status = 'reading', updated_at = ? WHERE id = ? AND lease_token = ?",
                                    (api.timestamp_now(), job["id"], token),
                                )
                                conn.commit()
                        _read(api, job, token)
                except _NotYourTurn:
                    # Nothing was started. The job is handed back below and tried again shortly.
                    break
                except _UnreadableFile as exc:
                    _fail(api, int(job["id"]), token, f"{exc} Nothing from this file was added.")
                    break
            elif _add(api, job, token, deadline):
                finished = _finish(api, job, token)
                if finished:
                    _announce(api, public_id)
                break
            if time.monotonic() >= deadline:
                break
    except _Superseded:
        # Someone else has the job, or it is gone (its home was deleted while it was being added).
        return _state(api, public_id), False
    except Exception as exc:
        # Something unexpected (a database hiccup, a full disk). Keep the lease token in place so the
        # next call counts this as a takeover, and let it run out now so that call need not wait.
        api.log_handled_exception("history_import.step_failed", exc)
        with api.get_db_connection() as conn:
            conn.execute("UPDATE import_jobs SET lease_until = ? WHERE id = ? AND lease_token = ?", (time.time() - 1, job["id"], token))
            conn.commit()
        return _state(api, public_id), False

    if not finished:
        with api.get_db_connection() as conn:
            conn.execute(
                "UPDATE import_jobs SET lease_token = NULL, lease_until = NULL WHERE id = ? AND lease_token = ? AND status IN ('received', 'reading', 'adding')",
                (job["id"], token),
            )
            conn.commit()
    return _state(api, public_id), finished


def _announce(api, public_id: str) -> None:
    """Write the finished import into the audit record. Whoever finished it, a page or the process."""
    try:
        api.record_history_import_finished(find_job(api, public_id))
    except Exception as exc:
        # The readings are saved. A problem writing the record must not make the import look failed.
        api.log_handled_exception("history_import.audit_failed", exc)


def run_to_end(api, public_id: str, limit_seconds: float = 3600.0, step_seconds: float | None = None) -> dict | None:
    """Carry one job through without a browser. This is what the separate process runs."""
    deadline = time.monotonic() + limit_seconds
    state, _finished = advance(api, public_id, step_seconds)
    while state is not None and not state["done"] and time.monotonic() < deadline:
        if state["working"]:
            time.sleep(0.2)
        elif state["status"] in ("received", "reading"):
            # Not read yet and nobody is on it: another file has the turn. Look again in a moment.
            time.sleep(WAIT_FOR_TURN_SECONDS)
        state, _finished = advance(api, public_id, step_seconds)
    return state


# ---------------------------------------------------------------------------------------------
# The separate process that carries a job to the end.
# ---------------------------------------------------------------------------------------------

_STARTED: list = []


def runner_enabled() -> bool:
    """On everywhere except under test, where a test turns it on when it wants a real process."""
    setting = os.getenv("POWER_IMPORT_RUNNER", "").strip().lower()
    if setting in ("1", "true", "yes", "on"):
        return True
    if setting in ("0", "false", "no", "off"):
        return False
    return os.getenv("POWER_ENV", "").strip().lower() != "test"


def start_runner(api, public_id: str) -> bool:
    """Start the process for a job, unless one was started for it moments ago. True if one is (now) expected."""
    if not runner_enabled():
        return False
    # Collect processes that have exited, so none is left as a defunct entry under this worker.
    _STARTED[:] = [process for process in _STARTED if process.poll() is None]
    now = time.time()
    with api.get_db_connection() as conn:
        booked = conn.execute(
            f"""
            UPDATE import_jobs
            SET runner_starts = runner_starts + 1, runner_started_at = ?
            WHERE public_id = ? AND status IN ({", ".join("?" for _ in ACTIVE)})
              AND runner_starts < ? AND (runner_started_at IS NULL OR runner_started_at < ?)
            """,
            (now, public_id, *ACTIVE, MAX_RUNNER_STARTS, now - RUNNER_RESTART_SECONDS),
        ).rowcount
        conn.commit()
        if booked != 1:
            row = conn.execute("SELECT runner_starts, runner_started_at FROM import_jobs WHERE public_id = ?", (public_id,)).fetchone()
            # Either one was started a moment ago (wait for it), or the allowance is used up (do not wait).
            return bool(row and row["runner_started_at"] is not None and float(row["runner_started_at"]) >= now - RUNNER_RESTART_SECONDS)
    program = Path(api.__file__).resolve()
    try:
        process = subprocess.Popen(
            [sys.executable, str(program), "--run-import", public_id],
            cwd=str(program.parent),
            stdin=subprocess.DEVNULL,
            start_new_session=True,         # Not tied to the request, the worker or the worker's terminal.
            close_fds=True,
        )
    except OSError as exc:
        api.log_handled_exception("history_import.runner_not_started", exc)
        return False
    _STARTED.append(process)
    return True


def unfinished(api) -> list[str]:
    with api.get_db_connection() as conn:
        rows = conn.execute(
            f"SELECT public_id FROM import_jobs WHERE status IN ({', '.join('?' for _ in ACTIVE)}) ORDER BY id ASC", ACTIVE
        ).fetchall()
    return [str(row["public_id"]) for row in rows]
