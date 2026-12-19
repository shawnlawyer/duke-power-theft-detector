"""Uploading a usage file: answered at once, added in stages, only what is missing, with true progress."""
import os
import sys
import threading
import time
from io import BytesIO

import pandas as pd
import pytest
from lxml import html as lxml_html

import app
import history_import
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in

START = 1711944000          # April 1st, 2024, 00:00 in New York. Clear of a clock change.
QUARTER = 900
JSON = {"Accept": "application/json"}


def usage_file(readings) -> bytes:
    """A usage file with the given (start, seconds, watt-hours) readings, in the given order."""
    body = "".join(
        f"<IntervalReading><timePeriod><start>{start}</start><duration>{seconds}</duration></timePeriod><value>{wh}</value></IntervalReading>"
        for start, seconds, wh in readings
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><UsagePoint><IntervalBlock>{body}</IntervalBlock></UsagePoint>'.encode()


def quarter_hours(count, first=0, wh=lambda index: 100 + index % 50):
    return [(START + index * QUARTER, QUARTER, wh(index)) for index in range(first, first + count)]


def a_home(number, email):
    authorize_account(number, email=email)
    app.save_account_profile(number, display_name=f"Home {number}", energy_company="Duke Energy Progress, LLC")


@pytest.fixture
def home(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    a_home("acct-1", "owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)
    return client


def send(client, readings, name="usage.xml", account="acct-1", content=None):
    return client.post(
        "/imports",
        data={"account_number": account, "xml_file": (BytesIO(content if content is not None else usage_file(readings)), name)},
        content_type="multipart/form-data",
        headers=JSON,
    )


def step(client, job_id):
    return client.post(f"/imports/{job_id}/advance", headers=JSON).get_json()


def finish(client, job_id):
    for _turn in range(2000):
        state = step(client, job_id)
        if state["done"]:
            return state
    raise AssertionError("the import never finished")


def add(client, readings, **kwargs):
    answer = send(client, readings, **kwargs)
    assert answer.status_code == 202, answer.get_data(as_text=True)
    return finish(client, answer.get_json()["id"])


def saved(account="acct-1"):
    frame = app.load_intervals_from_db(account)
    return {(int(row.start_epoch), int(row.duration_s)): float(row.wh) for row in frame.itertuples()}


def sources(account="acct-1"):
    with app.get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT s.start_epoch, s.asserted_wh, s.matches_retained_value, s.source_path
            FROM interval_reading_sources s JOIN accounts a ON a.id = s.account_id
            WHERE a.account_number = ? ORDER BY s.start_epoch, s.asserted_wh
            """,
            (account,),
        ).fetchall()
    return [dict(row) for row in rows]


def staged_rows():
    with app.get_db_connection() as conn:
        return int(conn.execute("SELECT COUNT(*) AS n FROM import_staged_readings").fetchone()["n"])


def one_step_at_a_time(monkeypatch, batch=4):
    """Small batches and one unit of work per call, so every stage can be looked at."""
    monkeypatch.setattr(history_import, "BATCH_ROWS", batch)
    monkeypatch.setattr(history_import, "STEP_SECONDS", 0.0)


def test_an_upload_is_answered_at_once_and_then_moves_through_each_stage(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    answer = send(home, quarter_hours(10))
    job = answer.get_json()
    assert answer.status_code == 202
    assert (job["status"], job["total"], job["processed"], job["done"]) == ("received", None, 0, False)
    assert job["message"] == "File received. Waiting for its turn to be read."
    assert saved() == {} and app.count_imported_files("acct-1") == 0       # Nothing is added by the upload request itself.

    seen = [job]
    while not seen[-1]["done"]:
        # Looking does no work: the state is the same until a step is asked for.
        assert home.get(f"/imports/{job['id']}/status").get_json()["processed"] == seen[-1]["processed"]
        seen.append(step(home, job["id"]))
    assert [(item["status"], item["processed"], item["added"]) for item in seen] == [
        ("received", 0, 0), ("adding", 0, 0), ("adding", 4, 4), ("adding", 8, 8), ("succeeded", 10, 10),
    ]
    # Every count shown was already saved when it was shown.
    assert seen[1]["total"] == 10 and seen[2]["message"] == "Adding missing readings. 4 of 10 checked so far."
    assert seen[-1]["message"] == "Added 10 new readings."
    assert len(saved()) == 10 and app.count_imported_files("acct-1") == 1 and staged_rows() == 0
    assert step(home, job["id"])["added"] == 10                             # A finished job stays finished.


def test_only_missing_readings_are_added_whatever_the_file_overlaps(home):
    first = add(home, quarter_hours(8, first=10))
    assert (first["added"], first["present"], first["conflicts"]) == (8, 0, 0)

    again = add(home, quarter_hours(8, first=10), name="same-again.xml")
    assert (again["added"], again["present"]) == (0, 8)
    assert again["message"] == "Nothing new to add. All 8 readings in this file were already saved."

    # Older readings, a gap inside the history, the saved stretch, and a new tail, in one file.
    wider = quarter_hours(4, first=2) + quarter_hours(8, first=10) + quarter_hours(6, first=18)
    result = add(home, wider, name="wider.xml")
    assert (result["total"], result["added"], result["present"], result["conflicts"]) == (18, 10, 8, 0)
    assert result["message"] == "Added 10 new readings. 8 readings were already saved."
    assert sorted(start for start, _seconds in saved()) == [START + index * QUARTER for index in list(range(2, 6)) + list(range(10, 24))]

    # The hole left between the two stretches is filled later, not skipped because newer readings exist.
    gap = add(home, quarter_hours(4, first=6), name="gap.xml")
    assert (gap["added"], gap["present"]) == (4, 0) and len(saved()) == 22
    assert app.count_imported_files("acct-1") == 4
    # Every file that carried a reading is recorded against it.
    assert len([row for row in sources() if row["start_epoch"] == START + 10 * QUARTER]) == 3


def test_a_reading_given_twice_in_one_file_is_kept_once(home):
    readings = quarter_hours(3) + [(START, QUARTER, 100), (START + QUARTER, QUARTER, 101)]
    result = add(home, readings)
    assert (result["total"], result["added"], result["present"], result["conflicts"]) == (5, 3, 2, 0)
    assert len(saved()) == 3 and len(sources()) == 3


def test_a_different_value_for_a_saved_reading_is_reported_and_never_overwrites(home):
    add(home, quarter_hours(4))
    changed = quarter_hours(4)
    changed[1] = (START + QUARTER, QUARTER, 999)
    result = add(home, changed + quarter_hours(1, first=4), name="changed.xml")

    assert (result["status"], result["added"], result["present"], result["conflicts"]) == ("succeeded", 1, 3, 1)
    assert "1 reading in this file has a different value from the one already saved for the same time." in result["message"]
    assert "The saved values were kept and nothing was overwritten." in result["message"]
    assert saved()[(START + QUARTER, QUARTER)] == 101.0                    # Not replaced, not summed, not averaged.
    kept = [row for row in sources() if row["start_epoch"] == START + QUARTER]
    assert [(row["asserted_wh"], row["matches_retained_value"]) for row in kept] == [(101.0, 1), (999.0, 0)]

    # Two values for one reading inside a single file: the first is the one saved, the second is recorded as disagreeing.
    both = add(home, [(START + 50 * QUARTER, QUARTER, 5), (START + 50 * QUARTER, QUARTER, 6)], name="both.xml")
    assert (both["added"], both["present"], both["conflicts"]) == (1, 0, 1)
    assert saved()[(START + 50 * QUARTER, QUARTER)] == 5.0


@pytest.mark.parametrize("content, said", [
    (b"<UsagePoint><IntervalBlock><IntervalReading>", "This file could not be read."),
    (b"<?xml version='1.0'?><nothing/>", "Nothing from this file was added."),
    (b"just some words", "Nothing from this file was added."),
])
def test_a_file_that_cannot_be_read_fails_with_a_sentence_and_changes_nothing(home, content, said):
    add(home, quarter_hours(3))
    answer = send(home, None, name="broken.xml", content=content)
    state = finish(home, answer.get_json()["id"])
    assert (state["status"], state["failed"], state["added"]) == ("failed", True, 0)
    assert said in state["message"] and state["message"].endswith("Nothing from this file was added.")
    for leak in ("Traceback", "lxml", "psycopg", "sqlite", "/input/", "SELECT", "acct-1"):
        assert leak not in state["message"], leak
    assert len(saved()) == 3 and app.count_imported_files("acct-1") == 1 and staged_rows() == 0
    page = home.get(f"/imports/{state['id']}", follow_redirects=True).get_data(as_text=True)
    assert "This file could not be added." in page and "Try again" in page and "See your days" not in page.split('data-import-next')[1][:40] or 'hidden' in page.split('data-import-next')[1][:60]


def test_what_is_refused_before_a_job_exists(home):
    for name, content in (("notes.txt", b"hello"), ("usage.pdf", b"%PDF")):
        refused = send(home, None, name=name, content=content)
        assert refused.status_code == 400 and refused.get_json() == {"error": "That file format is not supported yet."}
    nothing = home.post("/imports", data={"account_number": "acct-1"}, content_type="multipart/form-data", headers=JSON)
    assert nothing.status_code == 400 and nothing.get_json() == {"error": "Choose a usage history file."}
    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS n FROM import_jobs").fetchone()["n"]) == 0
    # Without a script the same refusals come back on the upload page.
    plain = home.post("/imports", data={"account_number": "acct-1"}, content_type="multipart/form-data", follow_redirects=True)
    assert b"Choose a usage history file." in plain.data and b"Upload the export." in plain.data


def test_adding_a_file_never_analyses_fetches_weather_writes_a_report_or_asks_a_model(home, monkeypatch):
    def never(name):
        def stop(*_args, **_kwargs):
            raise AssertionError(f"{name} ran during an upload")
        return stop

    for name in (
        "analyze_history_store", "build_report_context", "save_json_report", "register_report_artifacts",
        "attach_weather_context_to_summary", "load_weather_contexts_for_suspicious_days", "load_day_weather",
        "build_output_path", "build_alert_events", "build_daily_summary",
    ):
        if hasattr(app, name):
            monkeypatch.setattr(app, name, never(name))
    monkeypatch.setattr(app.weather_noaa, "locate", never("weather lookup"))
    for module in ("household_assistant", "assistant"):
        if hasattr(app, module):
            monkeypatch.setattr(getattr(app, module), "answer", never("the model"), raising=False)

    for route in ("/imports", "/analyze"):                                  # The older address behaves the same.
        answer = home.post(
            route,
            data={"account_number": "acct-1", "xml_file": (BytesIO(usage_file(quarter_hours(6, first=0 if route == "/imports" else 6))), "usage.xml")},
            content_type="multipart/form-data",
        )
        assert answer.status_code == 302 and "/imports/" in answer.headers["Location"]
        job_id = answer.headers["Location"].split("/imports/")[1].split("?")[0]
        assert finish(home, job_id)["added"] == 6
        assert home.get(f"/imports/{job_id}", follow_redirects=True).status_code == 200
    assert len(saved()) == 12


def test_only_people_on_the_home_can_see_or_move_an_import(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job_id = send(home, quarter_hours(6)).get_json()["id"]

    signed_out = app.web_app.test_client()
    assert signed_out.get(f"/imports/{job_id}/status").status_code == 401
    assert signed_out.post(f"/imports/{job_id}/advance", headers=JSON).status_code == 401
    assert signed_out.get(f"/imports/{job_id}").status_code == 302

    a_home("acct-9", "stranger@example.com")
    stranger = app.web_app.test_client()
    customer_sign_in(stranger, "stranger@example.com")
    assert stranger.get(f"/imports/{job_id}/status").status_code == 403
    assert stranger.post(f"/imports/{job_id}/advance", headers=JSON).status_code == 403
    assert b"usage.xml" not in stranger.get(f"/imports/{job_id}", follow_redirects=True).data
    # Naming their own home does not get them a file added to someone else's.
    assert send(stranger, quarter_hours(2), account="acct-1").status_code == 403

    app.create_customer_user("viewer@example.com", "A Viewer", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, "viewer@example.com")
    assert viewer.get(f"/imports/{job_id}/status").get_json()["status"] == "received"
    assert viewer.post(f"/imports/{job_id}/advance", headers=JSON).status_code == 403
    page = viewer.get(f"/imports/{job_id}", follow_redirects=True).get_data(as_text=True)
    assert "An account manager can finish adding this file." in page and "data-advance-url" not in page
    assert send(viewer, quarter_hours(2)).status_code == 403

    for made_up in ("0" * 32, "not-a-job", "f" * 31):
        assert home.get(f"/imports/{made_up}/status").status_code == 404
        assert home.post(f"/imports/{made_up}/advance", headers=JSON).status_code == 404
        assert home.get(f"/imports/{made_up}").status_code == 404
    assert saved() == {}                                                    # None of that moved the job.
    # What a page is told has no file path and no account number in it.
    told = home.get(f"/imports/{job_id}/status").get_json()
    assert "acct-1" not in str({key: value for key, value in told.items() if not key.endswith("url")}) and "/input/" not in str(told)
    assert finish(home, job_id)["added"] == 6


def test_the_same_file_sent_twice_is_one_import(home, monkeypatch, tmp_path):
    one_step_at_a_time(monkeypatch)
    content = usage_file(quarter_hours(9))
    first = send(home, None, content=content).get_json()
    step(home, first["id"])
    step(home, first["id"])
    # A second click, a retry, a second tab: the same job comes back, and the second copy is not kept.
    second = send(home, None, content=content, name="renamed.xml").get_json()
    assert second["id"] == first["id"] and second["status"] == "adding" and second["processed"] == 4
    assert len(list((tmp_path / "input").glob("*.xml"))) == 1
    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS n FROM import_jobs").fetchone()["n"]) == 1
    done = finish(home, first["id"])
    assert (done["added"], done["present"]) == (9, 0) and len(saved()) == 9

    # Once it has finished, sending it again is a new upload that finds nothing to add.
    later = send(home, None, content=content).get_json()
    assert later["id"] != first["id"]
    assert finish(home, later["id"])["message"] == "Nothing new to add. All 9 readings in this file were already saved."
    assert len(saved()) == 9


def expire_lease(job_id):
    with app.get_db_connection() as conn:
        conn.execute("UPDATE import_jobs SET lease_until = ? WHERE public_id = ?", (time.time() - 1, job_id))
        conn.commit()


def hold_as_if_working(job_id, seconds=60):
    """What a request that was cut off mid-step leaves behind: the job taken, and never handed back."""
    with app.get_db_connection() as conn:
        conn.execute("UPDATE import_jobs SET lease_token = ?, lease_until = ? WHERE public_id = ?", ("cut-off", time.time() + seconds, job_id))
        conn.commit()


def test_a_step_that_was_cut_off_is_picked_up_from_the_last_saved_batch(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job_id = send(home, quarter_hours(10)).get_json()["id"]
    step(home, job_id)
    assert step(home, job_id)["processed"] == 4

    hold_as_if_working(job_id)
    waiting = step(home, job_id)
    assert (waiting["working"], waiting["interrupted"], waiting["processed"]) == (True, False, 4)     # Someone has it: this call only looks.
    assert len(saved()) == 4

    expire_lease(job_id)
    stalled = home.get(f"/imports/{job_id}/status").get_json()
    assert (stalled["working"], stalled["interrupted"], stalled["done"]) == (False, True, False)       # Not shown as working for ever.
    page = home.get(f"/imports/{job_id}", follow_redirects=True).get_data(as_text=True)
    assert "This import was interrupted." in page and "4 of 10 checked." in page

    resumed = step(home, job_id)
    assert (resumed["processed"], resumed["interrupted"]) == (8, False)
    done = finish(home, job_id)
    assert (done["added"], done["present"], done["conflicts"]) == (10, 0, 0) and len(saved()) == 10


def test_reading_that_was_cut_off_starts_again_cleanly(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job_id = send(home, quarter_hours(6)).get_json()["id"]
    with app.get_db_connection() as conn:
        # Cut off part-way through reading: some rows staged, the job still marked as reading.
        job = dict(conn.execute("SELECT * FROM import_jobs WHERE public_id = ?", (job_id,)).fetchone())
        conn.copy_rows("import_staged_readings", ("batch_key", "seq", "start_epoch", "duration_s", "wh", "kind"), [(job["batch_key"], 0, 1, 1, 1.0, 0)])
        conn.execute("UPDATE import_jobs SET status = 'reading', lease_token = 'cut-off', lease_until = ? WHERE id = ?", (time.time() - 1, job["id"]))
        conn.commit()
    assert step(home, job_id)["status"] == "adding" and staged_rows() == 6
    done = finish(home, job_id)
    assert (done["total"], done["added"]) == (6, 6) and (1, 1) not in saved()


def test_an_import_that_keeps_being_cut_off_stops_and_says_what_is_saved(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job_id = send(home, quarter_hours(40)).get_json()["id"]
    step(home, job_id)
    step(home, job_id)
    state = None
    for _turn in range(history_import.MAX_TAKEOVERS + 1):
        hold_as_if_working(job_id)
        expire_lease(job_id)
        state = step(home, job_id)
        if state["done"]:
            break
    assert state["failed"] and state["added"] == 20
    assert state["message"] == "This import was interrupted too many times to finish. 20 readings from it were added and are saved. Upload the file again to add the rest."
    assert len(saved()) == state["added"] and staged_rows() == 0             # What was added stays; nothing is half-recorded.
    assert app.count_imported_files("acct-1") == 0
    # The retry adds the rest and counts the earlier ones as already saved.
    again = add(home, quarter_hours(40), name="again.xml")
    assert (again["added"], again["present"]) == (20, 20) and len(saved()) == 40


def test_an_unexpected_failure_in_a_step_is_retried_not_shown(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job_id = send(home, quarter_hours(10)).get_json()["id"]
    step(home, job_id)
    real, calls = history_import.merge_batch, {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database connection lost: SELECT secret FROM somewhere")
        return real(*args, **kwargs)

    monkeypatch.setattr(history_import, "merge_batch", flaky)
    state = step(home, job_id)
    assert (state["status"], state["processed"], state["failed"]) == ("adding", 0, False)
    assert "secret" not in str(state) and "RuntimeError" not in str(state)
    assert saved() == {}                                                    # The batch that failed saved nothing.
    assert finish(home, job_id)["added"] == 10


def test_two_requests_at_once_cannot_add_a_reading_twice_or_miscount(home, monkeypatch):
    monkeypatch.setattr(history_import, "BATCH_ROWS", 7)
    monkeypatch.setattr(history_import, "STEP_SECONDS", 0.0)
    whole = send(home, quarter_hours(120)).get_json()["id"]
    overlap = send(home, quarter_hours(120, first=60), name="overlap.xml").get_json()["id"]
    problems = []

    def push(job_id):
        try:
            for _turn in range(400):
                state, _finished = history_import.advance(app, job_id)
                if state["done"]:
                    return
                time.sleep(0.001)
            problems.append(f"{job_id} did not finish")
        except Exception as exc:                                             # pragma: no cover - reported below
            problems.append(repr(exc))

    # Two pages on each job, and the two jobs overlapping on the same home.
    threads = [threading.Thread(target=push, args=(job_id,)) for job_id in (whole, whole, overlap, overlap)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert problems == []
    first, second = (history_import.view(history_import.find_job(app, job_id)) for job_id in (whole, overlap))
    assert (first["status"], second["status"]) == ("succeeded", "succeeded")
    assert len(saved()) == 180                                              # 0–179, each once.
    for state in (first, second):
        assert state["added"] + state["present"] == 120 and state["conflicts"] == 0
    assert first["added"] + second["added"] == 180                          # Every reading was added by exactly one of them.
    assert len(sources()) == 240 and staged_rows() == 0


def test_a_connector_import_is_still_all_or_nothing(home, monkeypatch):
    monkeypatch.setattr(history_import, "BATCH_ROWS", 4)
    frame = pd.DataFrame([{"start_epoch": start, "duration_s": seconds, "wh": float(wh)} for start, seconds, wh in quarter_hours(10)])
    real, calls = history_import.merge_batch, {"n": 0}

    def fail_second(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("lost the database")
        return real(*args, **kwargs)

    monkeypatch.setattr(history_import, "merge_batch", fail_second)
    with pytest.raises(RuntimeError):
        app.import_interval_frame_to_db(frame, source_path="xcel://connection/1", account_number="acct-1")
    assert saved() == {} and staged_rows() == 0 and app.count_imported_files("acct-1") == 0

    monkeypatch.setattr(history_import, "merge_batch", real)
    result = app.import_interval_frame_to_db(frame, source_path="xcel://connection/1", account_number="acct-1")
    assert (result["added_count"], result["already_present_count"], result["conflicts_skipped_count"], result["interval_count"]) == (10, 0, 0, 10)
    assert app.import_interval_frame_to_db(frame, source_path="xcel://connection/1", account_number="acct-1")["already_present_count"] == 10
    bad = frame.copy()
    bad.loc[3, "wh"] = float("nan")
    with pytest.raises(ValueError, match="finite"):
        app.import_interval_frame_to_db(bad, source_path="xcel://connection/2", account_number="acct-1")


def test_one_home_never_receives_another_homes_file(home):
    a_home("acct-2", "owner@example.com")
    add(home, quarter_hours(5), account="acct-1")
    other = add(home, quarter_hours(5, wh=lambda index: 900 + index), account="acct-2", name="other.xml")
    assert (other["added"], other["present"], other["conflicts"]) == (5, 0, 0)    # The same times on another home are that home's own.
    assert set(saved("acct-1").values()) == {100.0, 101.0, 102.0, 103.0, 104.0}
    assert set(saved("acct-2").values()) == {900.0, 901.0, 902.0, 903.0, 904.0}
    assert {row["id"] for row in history_import.recent_for_account(app, "acct-2")} == {other["id"]}


class Counting:
    """Counts the statements one import sends to the database."""

    def __init__(self, monkeypatch):
        self.statements = 0
        execute, executemany = app.DatabaseConnection.execute, app.DatabaseConnection.executemany
        counter = self

        def counted(conn, query, params=None):
            counter.statements += 1
            return execute(conn, query, params)

        def counted_many(conn, query, rows):
            rows = list(rows)
            counter.statements += len(rows)
            return executemany(conn, query, rows)

        monkeypatch.setattr(app.DatabaseConnection, "execute", counted)
        monkeypatch.setattr(app.DatabaseConnection, "executemany", counted_many)


def test_a_two_year_file_is_added_in_a_few_hundred_statements_not_one_per_reading(home, monkeypatch):
    """The size that timed out in production: 72,960 quarter-hour readings, about 760 days."""
    readings = quarter_hours(72960, wh=lambda index: 50 + (index * 37) % 2350)
    content = usage_file(readings)
    counting = Counting(monkeypatch)

    started = time.monotonic()
    first = add(home, None, content=content, name="two-years.xml")
    first_seconds, first_statements = time.monotonic() - started, counting.statements
    assert (first["total"], first["added"], first["present"], first["conflicts"]) == (72960, 72960, 0, 0)
    assert first["message"] == "Added 72,960 new readings."

    counting.statements = 0
    started = time.monotonic()
    repeat = add(home, None, content=content, name="two-years-again.xml")
    repeat_seconds, repeat_statements = time.monotonic() - started, counting.statements
    assert (repeat["added"], repeat["present"], repeat["conflicts"]) == (0, 72960, 0)

    # The old importer sent at least two statements per reading: 145,920 for the repeat alone.
    assert first_statements < 1500 and repeat_statements < 1500, (first_statements, repeat_statements)
    # Each request finishes far inside the web server's two-minute limit; the whole import does too.
    assert first_seconds < 60 and repeat_seconds < 60, (first_seconds, repeat_seconds)

    # An overlapping file with a new month on the end, and one changed value in the middle.
    tail = readings[70000:] + quarter_hours(2880, first=72960)
    tail[10] = (tail[10][0], QUARTER, 123456)
    counting.statements = 0
    more = add(home, tail, name="next-month.xml")
    assert (more["total"], more["added"], more["present"], more["conflicts"]) == (5840, 2880, 2959, 1)
    assert counting.statements < 400

    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS n FROM interval_readings").fetchone()["n"]) == 75840
        assert int(conn.execute("SELECT COUNT(*) AS n FROM interval_reading_sources").fetchone()["n"]) == 72960 * 2 + 5840      # Each file is its own source.
        assert int(conn.execute("SELECT COUNT(*) AS n FROM interval_reading_sources WHERE matches_retained_value = 0").fetchone()["n"]) == 1
    assert staged_rows() == 0 and app.count_imported_files("acct-1") == 3


def test_no_single_request_in_a_large_import_runs_long(home, monkeypatch):
    monkeypatch.setattr(history_import, "STEP_SECONDS", 0.0)
    answer = send(home, quarter_hours(30000))
    job_id, longest, turns = answer.get_json()["id"], 0.0, 0
    while True:
        started = time.monotonic()
        state = step(home, job_id)
        longest, turns = max(longest, time.monotonic() - started), turns + 1
        if state["done"]:
            break
    assert state["added"] == 30000 and turns >= 2
    assert longest < 30, longest                                            # One batch of 5,000 per request; nowhere near two minutes.


def test_the_pages_show_where_an_import_is_and_what_it_did(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job_id = send(home, quarter_hours(10)).get_json()["id"]

    def page():
        response = home.get(f"/imports/{job_id}", follow_redirects=True)
        assert response.status_code == 200
        return lxml_html.fromstring(response.data), response.get_data(as_text=True)

    def steps(document):
        return [(item.get("data-step"), (item.get("class") or "").strip()) for item in document.xpath('//ol[contains(@class, "import-steps")]/li')]

    document, html = page()
    assert steps(document) == [("upload", "is-done"), ("reading", "is-current"), ("adding", ""), ("complete", "")]
    assert [item.xpath("string(strong)") for item in document.xpath('//ol[contains(@class, "import-steps")]/li')] == [
        "Uploading file", "Reading file", "Adding missing readings", "Complete",
    ]
    assert "Adding your file." in html and "usage.xml" in html and "File received. Waiting for its turn to be read." in html
    assert document.xpath('//*[@data-import-totals]/@hidden') and document.xpath('//*[@data-import-actions]/@hidden')
    assert "Analys" not in document.xpath('string(//section[@id="import-job"])')                # No analysis stage inside an import.
    # It sits under Utility & Data, Upload a file, for the home the file belongs to.
    assert document.xpath('//nav[contains(@class, "section-tabs")]//a[@aria-current="page"]/text()') == ["Upload a file"]
    assert document.xpath('string(//header[contains(@class, "app-topbar")]//h1)').strip() == "Adding your file"
    assert "account_number=acct-1" in home.get(f"/imports/{job_id}").headers["Location"]

    step(home, job_id)
    step(home, job_id)
    document, html = page()
    assert steps(document) == [("upload", "is-done"), ("reading", "is-done"), ("adding", "is-current"), ("complete", "")]
    assert "10 readings found." in html and "4 of 10 checked." in html
    bar = document.xpath('//progress[@data-import-bar]')[0]
    assert (bar.get("max"), bar.get("value"), bar.get("hidden")) == ("10", "4", None)
    assert document.xpath('string(//dd[@data-total="added"])') == "4"
    # Coming back to Upload a file finds the import and the way back to it.
    upload = home.get("/customer/history", query_string={"account_number": "acct-1"}).get_data(as_text=True)
    assert "is still being added." in upload and f"/imports/{job_id}" in upload and "See its progress" in upload
    # Without a script, the page still has a way to move it on.
    assert document.xpath(f'//noscript//form[@action="/imports/{job_id}/advance"]')
    plain = home.post(f"/imports/{job_id}/advance")
    assert plain.status_code == 302 and f"/imports/{job_id}" in plain.headers["Location"]

    finish(home, job_id)
    document, html = page()
    assert steps(document) == [("upload", "is-done"), ("reading", "is-done"), ("adding", "is-done"), ("complete", "is-done")]
    assert "Your file was added." in html and "Added 10 new readings." in html
    assert not document.xpath('//*[@data-import-actions]/@hidden')
    links = {link.text.strip(): link.get("href") for link in document.xpath('//*[@data-import-actions]//a')}
    assert links == {"See your days": "/customer/days?account_number=acct-1", "Upload another file": "/customer/history?account_number=acct-1"}
    assert not document.xpath("//noscript//form")
    upload = home.get("/customer/history", query_string={"account_number": "acct-1"}).get_data(as_text=True)
    assert "is still being added." not in upload and "Recent uploads" in upload and "Added 10 new readings." in upload
    assert 'data-history-upload' in upload and 'action="/imports"' in upload and "Files up to 100 MB." in upload


def test_staff_see_the_same_progress_and_reviewers_see_none(home, monkeypatch):
    staff = app.web_app.test_client()
    sign_in(staff)
    answer = staff.post(
        "/imports",
        data={"account_number": "acct-1", "xml_file": (BytesIO(usage_file(quarter_hours(4))), "from-staff.xml")},
        content_type="multipart/form-data",
        headers=JSON,
    )
    assert answer.status_code == 202
    job_id = answer.get_json()["id"]
    assert finish(staff, job_id)["added"] == 4
    page = staff.get(f"/imports/{job_id}", follow_redirects=True).get_data(as_text=True)
    assert "Your file was added." in page and "/days?account_number=acct-1" in page and "/history?account_number=acct-1" in page
    actions = {event["action"]: event for event in app.list_audit_events(account_number="acct-1")["events"]}
    assert "history.upload_received" in actions and "history.imported" in actions
    assert "history.imported_and_analyzed" not in actions


def test_an_operator_can_finish_what_no_page_is_open_on(home, monkeypatch, capsys):
    left = send(home, quarter_hours(12)).get_json()["id"]
    assert history_import.unfinished(app) == [left]
    monkeypatch.setattr(app.sys, "argv", ["app.py", "--finish-imports"])
    app.main()
    printed = capsys.readouterr().out
    assert f"{left}: succeeded - Added 12 new readings." in printed and "acct-1" not in printed
    assert history_import.unfinished(app) == [] and len(saved()) == 12


def test_the_report_is_its_own_step_after_the_file_is_in(home, tmp_path):
    done = add(home, quarter_hours(96 * 3))
    assert done["added"] == 288
    output = tmp_path / "output"
    assert not list(output.glob("*.csv")) and not list(output.glob("*.json"))      # Adding the file wrote no report.
    page = home.get(f"/imports/{done['id']}", follow_redirects=True).get_data(as_text=True)
    assert 'action="/history-report"' in page and "Build a report of all days" in page

    report = home.post("/history-report", data={"account_number": "acct-1"})
    assert report.status_code == 200 and b"Download CSV" in report.data and b"Download JSON" in report.data
    assert len(list(output.glob("*.csv"))) == 1 and len(list(output.glob("*.json"))) == 1
    actions = [event["action"] for event in app.list_audit_events(account_number="acct-1")["events"]]
    assert "history.report_built" in actions

    # The same people who may add a file may ask for the report; nobody else.
    app.create_customer_user("viewer@example.com", "A Viewer", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, "viewer@example.com")
    assert viewer.post("/history-report", data={"account_number": "acct-1"}).status_code == 403
    assert "Build a report of all days" not in viewer.get(f"/imports/{done['id']}", follow_redirects=True).get_data(as_text=True)
    assert app.web_app.test_client().post("/history-report", data={"account_number": "acct-1"}).status_code == 302
    assert len(list(output.glob("*.csv"))) == 1


# ---- The import carries on by itself: a process of its own, started when the file is received. ----

class FakeProcess:
    started = []

    def __init__(self, command, **options):
        self.command, self.options = command, options
        FakeProcess.started.append(self)

    def poll(self):
        return 0


@pytest.fixture
def own_process(monkeypatch):
    """The setting a real server runs with, with the process itself replaced by a record of it."""
    FakeProcess.started = []
    monkeypatch.setenv("POWER_IMPORT_RUNNER", "1")
    monkeypatch.setattr(history_import.subprocess, "Popen", FakeProcess)
    return FakeProcess


def long_ago(job_id):
    with app.get_db_connection() as conn:
        conn.execute("UPDATE import_jobs SET runner_started_at = ? WHERE public_id = ?", (time.time() - 600, job_id))
        conn.commit()


def test_receiving_a_file_starts_a_process_of_its_own_and_the_request_does_none_of_the_work(home, own_process):
    answer = send(home, quarter_hours(10))
    job = answer.get_json()
    assert answer.status_code == 202 and job["background"] is True and job["status"] == "received"
    assert saved() == {}                                                    # The request only received the file.

    assert len(own_process.started) == 1
    process = own_process.started[0]
    assert process.command == [sys.executable, str((history_import.Path(app.__file__)).resolve()), "--run-import", job["id"]]
    assert process.options["start_new_session"] is True                     # Not tied to the request or the page.
    assert process.options["stdin"] == history_import.subprocess.DEVNULL
    assert "shell" not in process.options

    # The same file again, a second tab, a page asking: none of them starts another one.
    assert send(home, quarter_hours(10), name="again.xml").get_json()["id"] == job["id"]
    assert step(home, job["id"])["status"] == "received" and home.get(f"/imports/{job['id']}/status").status_code == 200
    assert len(own_process.started) == 1 and saved() == {}
    page = home.get(f"/imports/{job['id']}", follow_redirects=True).get_data(as_text=True)
    assert "You can close this page. The import keeps going on its own" in page and "Keep this page open" not in page

    # What that process runs carries the job to the end with no page involved.
    done = history_import.run_to_end(app, job["id"], step_seconds=history_import.RUNNER_STEP_SECONDS)
    assert (done["status"], done["added"]) == ("succeeded", 10) and len(saved()) == 10
    actions = {event["action"]: event for event in app.list_audit_events(account_number="acct-1")["events"]}
    assert "history.imported" in actions and actions["history.imported"]["actor_type"] == "customer"
    assert step(home, job["id"])["done"] and len(own_process.started) == 1  # Finished: nothing more to start.


def test_a_page_restarts_an_import_that_stopped_and_only_works_itself_as_a_last_resort(home, own_process, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job_id = send(home, quarter_hours(10)).get_json()["id"]
    assert len(own_process.started) == 1

    # While something is at work on it, a page asking changes nothing.
    hold_as_if_working(job_id)
    long_ago(job_id)
    assert step(home, job_id)["working"] is True and len(own_process.started) == 1

    # The server was restarted: the lease ran out and nothing is working. Opening the page starts it again.
    expire_lease(job_id)
    stalled = step(home, job_id)
    assert len(own_process.started) == 2 and stalled["status"] == "received" and saved() == {}
    assert step(home, job_id)["status"] == "received" and len(own_process.started) == 2      # Asked again a moment later: wait for it.
    long_ago(job_id)
    step(home, job_id)
    assert len(own_process.started) == history_import.MAX_RUNNER_STARTS == 3

    # Three have been started and none got anywhere. The page does the work itself from here.
    long_ago(job_id)
    assert step(home, job_id)["status"] == "adding" and len(own_process.started) == 3
    assert finish(home, job_id)["added"] == 10 and len(own_process.started) == 3


def test_if_no_process_can_be_started_the_page_still_gets_the_file_in(home, monkeypatch):
    monkeypatch.setenv("POWER_IMPORT_RUNNER", "1")

    def cannot(*_args, **_kwargs):
        raise OSError("cannot fork")

    monkeypatch.setattr(history_import.subprocess, "Popen", cannot)
    answer = send(home, quarter_hours(6))
    assert answer.status_code == 202                                        # The upload is still accepted.
    job_id = answer.get_json()["id"]
    with app.get_db_connection() as conn:
        conn.execute("UPDATE import_jobs SET runner_started_at = NULL WHERE public_id = ?", (job_id,))
        conn.commit()
    assert finish(home, job_id)["added"] == 6


def test_the_import_finishes_with_no_page_open(home, monkeypatch, tmp_path):
    """A real process, started by the upload. Nothing asks the server to move the import forward."""
    monkeypatch.setenv("POWER_IMPORT_RUNNER", "1")
    if not os.environ.get("POWER_DATABASE_URL"):
        monkeypatch.setenv("POWER_DATABASE_URL", f"sqlite://{app.DB_PATH}")
    monkeypatch.setenv("POWER_INPUT_DIR", str(app.INPUT_DIR))
    monkeypatch.setenv("POWER_OUTPUT_DIR", str(app.OUTPUT_DIR))
    app.SCHEMA_READY_TARGETS.clear()

    job_id = send(home, quarter_hours(12000)).get_json()["id"]
    # The customer closes the page here. Only looking, from now on, and not even that is needed.
    deadline, state = time.monotonic() + 90, None
    while time.monotonic() < deadline:
        time.sleep(0.5)
        state = history_import.view(history_import.find_job(app, job_id))
        if state["done"]:
            break
    assert state["status"] == "succeeded", state
    assert (state["total"], state["added"], state["present"]) == (12000, 12000, 0) and len(saved()) == 12000
    assert app.count_imported_files("acct-1") == 1 and staged_rows() == 0
    actions = [event["action"] for event in app.list_audit_events(account_number="acct-1")["events"]]
    assert actions.count("history.imported") == 1                           # Recorded by the process that finished it.
    for process in history_import._STARTED:
        process.wait(30)
    assert [process.returncode for process in history_import._STARTED] == [0]
    history_import._STARTED.clear()


def test_running_an_import_that_does_not_exist_says_so(home, monkeypatch, capsys):
    monkeypatch.setattr(app.sys, "argv", ["app.py", "--run-import", "0" * 32])
    with pytest.raises(SystemExit) as stopped:
        app.main()
    assert stopped.value.code == 1 and "was not found" in capsys.readouterr().err


# ---- Deleting a home takes its uploads with it. ----

def jobs_left(account=None):
    with app.get_db_connection() as conn:
        if account is None:
            return int(conn.execute("SELECT COUNT(*) AS n FROM import_jobs").fetchone()["n"])
        return int(conn.execute("SELECT COUNT(*) AS n FROM import_jobs WHERE account_number = ?", (account,)).fetchone()["n"])


def uploads_on_disk(tmp_path):
    return sorted(path.name.rsplit("-", 1)[0] for path in (tmp_path / "input").glob("*.xml"))


def three_uploads(client, monkeypatch, account):
    """One finished, one stopped part-way with readings still staged, one that failed."""
    add(client, quarter_hours(6), account=account, name="finished.xml")
    one_step_at_a_time(monkeypatch)
    waiting = send(client, quarter_hours(12, first=20), account=account, name="part-way.xml").get_json()["id"]
    step(client, waiting)
    step(client, waiting)
    broken = send(client, None, account=account, name="broken.xml", content=b"<nothing/>").get_json()["id"]
    finish(client, broken)
    return waiting


def test_purging_an_account_removes_its_uploads_staged_readings_and_files(home, monkeypatch, tmp_path):
    import account_cleanup
    a_home("acct-2", "owner@example.com")
    kept = add(home, quarter_hours(5), account="acct-2", name="other-home.xml")
    three_uploads(home, monkeypatch, "acct-1")
    assert jobs_left("acct-1") == 3 and staged_rows() == 12
    assert uploads_on_disk(tmp_path) == ["broken", "finished", "other-home", "part-way"]

    dry = account_cleanup.purge_accounts(app, ["acct-1"])
    assert dry["confirmed"] is False and dry["files"] == 3 and jobs_left("acct-1") == 3      # A dry run counts and deletes nothing.

    summary = account_cleanup.purge_accounts(app, ["acct-1"], confirm=True)
    assert summary["confirmed"] is True and app.find_account("acct-1") is None
    assert jobs_left("acct-1") == 0 and staged_rows() == 0
    assert uploads_on_disk(tmp_path) == ["other-home"]                      # The unfinished and failed uploads' files went too.
    # The other home keeps its readings, its job and its file.
    assert jobs_left("acct-2") == 1 and len(saved("acct-2")) == 5
    assert history_import.view(history_import.find_job(app, kept["id"]))["status"] == "succeeded"


def test_an_approved_deletion_removes_the_homes_uploads_too(home, monkeypatch, tmp_path):
    monkeypatch.setenv("POWER_DATA_DELETION_ENABLED", "true")
    monkeypatch.setenv("POWER_DATA_DELETION_POLICY_VERSION", "retention-2026-07")
    staff = app.create_first_staff_user("commission@example.gov", "Commissioner One", "test-password-123")
    customer = app.get_customer_user_by_email("owner@example.com")
    waiting = three_uploads(home, monkeypatch, "acct-1")
    assert jobs_left() == 3 and staged_rows() == 12

    request = app.create_account_deletion_request("acct-1", int(customer["id"]))
    app.review_account_deletion_request(int(request["id"]), int(staff["id"]), "approve", "Verified.")
    result = app.execute_account_data_deletion(int(request["id"]), int(staff["id"]))

    assert result["deleted_counts"]["import_jobs"] == 3
    assert jobs_left() == 0 and staged_rows() == 0 and uploads_on_disk(tmp_path) == []
    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS n FROM interval_readings").fetchone()["n"]) == 0
    # A process still working on a deleted home's upload finds nothing and stops, without an error.
    assert history_import.advance(app, waiting) == (None, False)
    assert history_import.run_to_end(app, waiting) is None


# ---------------------------------------------------------------------------------------------
# Larger files: the limit, and reading one file at a time so memory stays bounded.
# ---------------------------------------------------------------------------------------------


def test_files_up_to_100_mb_are_accepted_by_default(home):
    assert app.MAX_UPLOAD_BYTES == 100 * 1024 * 1024
    assert app.web_app.config["MAX_CONTENT_LENGTH"] == app.MAX_UPLOAD_BYTES
    # A request that says it is larger is refused before any of it is read.
    def answer(declared_bytes):
        return home.post(
            "/imports", data=b"--x--\r\n", content_type="multipart/form-data; boundary=x", headers=JSON,
            environ_overrides={"CONTENT_LENGTH": str(declared_bytes)},
        ).status_code

    assert answer(app.MAX_UPLOAD_BYTES + 1) == 413
    assert answer(26 * 1024 * 1024) != 413                       # Over the old limit of 25 MB: no longer refused for its size.
    assert app.count_imported_files("acct-1") == 0
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM import_jobs").fetchone()["n"] == 0


def test_a_file_waits_while_another_is_being_read(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    job = send(home, quarter_hours(8)).get_json()
    parsed = []
    real_parse = app.parse_interval_file
    monkeypatch.setattr(app, "parse_interval_file", lambda path: parsed.append(path) or real_parse(path))

    with history_import.reading_turn(app):                       # Some other file has the turn.
        for _ask in range(3):
            waiting = step(home, job["id"])
            assert (waiting["status"], waiting["working"], waiting["interrupted"], waiting["done"]) == ("received", False, False, False)
            assert waiting["message"] == "File received. Waiting for its turn to be read."
        assert parsed == [] and saved() == {}
        with app.get_db_connection() as conn:
            row = conn.execute("SELECT takeovers, lease_token, status FROM import_jobs").fetchone()
        # Waiting is not a failed attempt: nothing counts toward giving up on the file.
        assert (int(row["takeovers"]), row["lease_token"], row["status"]) == (0, None, "received")

    done = finish(home, job["id"])                                # The turn is free again.
    assert done["status"] == "succeeded" and done["added"] == 8 and len(parsed) == 1


def test_only_one_file_is_in_memory_at_a_time(home, monkeypatch):
    """Two files sent together: the second is not opened until the first has been staged."""
    a_home("acct-2", "second@example.com")
    monkeypatch.setattr(history_import, "STEP_SECONDS", 0.0)
    first = send(home, quarter_hours(40)).get_json()
    other = app.web_app.test_client()
    customer_sign_in(other, email="second@example.com")
    second = send(other, quarter_hours(40, first=100), account="acct-2").get_json()

    inside, most, entered, release = [0], [0], threading.Event(), threading.Event()
    real_parse = app.parse_interval_file

    def slow_parse(path):
        inside[0] += 1
        most[0] = max(most[0], inside[0])
        entered.set()
        release.wait(10)
        try:
            return real_parse(path)
        finally:
            inside[0] -= 1

    monkeypatch.setattr(app, "parse_interval_file", slow_parse)
    reader = threading.Thread(target=lambda: history_import.advance(app, first["id"]))
    reader.start()
    assert entered.wait(10)
    # The first file is being read. The second asks for its turn and is told to wait.
    state, _finished = history_import.advance(app, second["id"])
    assert state["status"] == "received" and most[0] == 1
    release.set()
    reader.join(20)
    assert history_import.run_to_end(app, first["id"], limit_seconds=30)["status"] == "succeeded"
    assert history_import.run_to_end(app, second["id"], limit_seconds=30)["status"] == "succeeded"
    assert most[0] == 1


def test_the_turn_is_given_back_when_reading_fails(home, monkeypatch):
    one_step_at_a_time(monkeypatch)
    bad = send(home, [], content=b"this is not a usage file", name="notes.xml").get_json()
    assert finish(home, bad["id"])["status"] == "failed"
    with history_import.reading_turn(app):
        pass                                                      # Free: taking it does not raise.
    good = send(home, quarter_hours(4)).get_json()
    assert finish(home, good["id"])["status"] == "succeeded"


def test_the_separate_process_waits_for_its_turn_without_spinning(home, monkeypatch):
    monkeypatch.setattr(history_import, "WAIT_FOR_TURN_SECONDS", 0.05)
    job = send(home, quarter_hours(6)).get_json()
    asked = []
    real_advance = history_import.advance
    monkeypatch.setattr(history_import, "advance", lambda *args, **kwargs: asked.append(time.monotonic()) or real_advance(*args, **kwargs))
    holder_ready, let_go = threading.Event(), threading.Event()

    def hold():
        with history_import.reading_turn(app):
            holder_ready.set()
            let_go.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holder_ready.wait(10)
    threading.Timer(0.4, let_go.set).start()
    state = history_import.run_to_end(app, job["id"], limit_seconds=30)
    holder.join(10)
    assert state["status"] == "succeeded" and state["added"] == 6
    # It asked a handful of times while waiting, a pause between each, not thousands.
    assert 3 <= len(asked) <= 40
