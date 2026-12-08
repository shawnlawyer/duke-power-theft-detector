"""The app no longer keeps a blank "primary" account, and nothing brings one back.

Older versions made a blank account numbered "primary" in every database, remade it on every
start-up, and filed anything sent without an account number under it. These tests cover that it is
never made, that an old blank one is removed, and that one holding anything at all is left alone.
"""
import logging
import os
import sqlite3
import sys

import pytest

import account_cleanup
import app
import usage_alerts
from test_app import FIXTURE, authorize_account, configure_tmp_paths, sign_in, stub_utility_lookup

ON_POSTGRES = bool(os.environ.get("POWER_TEST_POSTGRES_ADMIN_URL", "").strip())


@pytest.fixture
def db(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    return tmp_path


def restart():
    """What the next process start does: run the schema step again."""
    app.SCHEMA_READY_TARGETS.clear()
    with app.get_db_connection():
        pass


def account_numbers():
    with app.get_db_connection() as conn:
        return sorted(str(row["account_number"]) for row in conn.execute("SELECT account_number FROM accounts").fetchall())


def old_placeholder():
    """The row exactly as older versions seeded it."""
    with app.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO accounts (account_number, display_name, baseline_date, meter_value, created_at, updated_at) "
            "VALUES ('primary', 'Primary account', NULL, NULL, '2026-01-01T00:00:00', '2026-01-01T00:00:00')")
        conn.commit()
        return int(conn.execute("SELECT id FROM accounts WHERE account_number = 'primary'").fetchone()["id"])


def report():
    with app.get_db_connection() as conn:
        return account_cleanup.placeholder_report(app, conn)


# --- Never made -----------------------------------------------------------------------------------

def test_a_new_database_has_no_accounts_and_restarting_adds_none(db):
    assert account_numbers() == []
    restart(), restart()
    assert account_numbers() == [] and report() is None


def test_a_blank_account_number_is_refused_instead_of_filed_under_a_made_up_account(db):
    history = db / "input" / "history.xml"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_bytes(FIXTURE.read_bytes())
    attempts = [
        lambda: app.load_account(None),
        lambda: app.load_account("   "),
        lambda: app.import_interval_file_to_db(history),
        lambda: app.save_household_profile(None, {"address": "1 Real St", "zip_code": "28715"}),
        lambda: app.list_load_items(None),
        lambda: app.load_household_profile(""),
        lambda: app.add_account_access_email("", "owner@example.com"),
    ]
    for attempt in attempts:
        with pytest.raises(app.NoAccountChosen):
            attempt()
    assert account_numbers() == [] and app.normalize_account_number(None) == ""


def test_the_command_line_report_for_one_file_still_works_without_an_account(db, monkeypatch, capsys):
    history = db / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    monkeypatch.setattr(sys, "argv", ["app.py", "--input", str(history), "--output", str(db / "report.csv")])

    app.main()

    assert "Daily summary saved to" in capsys.readouterr().out and account_numbers() == []


# --- An old blank one is removed ------------------------------------------------------------------

def test_the_old_blank_placeholder_is_removed_at_the_next_start_and_stays_gone(db):
    real = app.save_account_profile("910-555-0101", display_name="Winterberry Lane")
    app.import_interval_file_to_db(FIXTURE, account_number="910-555-0101")
    old_placeholder()
    assert report()["empty"] is True

    restart()

    assert account_numbers() == ["910-555-0101"] and report() is None
    restart()
    assert account_numbers() == ["910-555-0101"]
    # The real account is the same record with the same readings.
    assert app.find_account("910-555-0101")["id"] == real["id"]
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM interval_readings WHERE account_id = ?", (real["id"],)).fetchone()["n"] > 0


def test_things_filed_automatically_do_not_keep_a_blank_placeholder_alive(db):
    authorize_account("910-555-0101", email="owner@example.com")
    placeholder_id = old_placeholder()
    with app.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO household_profiles (account_id, address, zip_code, notes, updated_at) VALUES (?, '', NULL, '  ', '2026-01-01T00:00:00')",
            (placeholder_id,))
        conn.execute(
            "INSERT INTO weather_daily_cache (account_id, weather_date, latitude, longitude, timezone, data_json, fetched_at) "
            "VALUES (?, '2026-01-01', 35.5, -82.5, 'America/New_York', '{}', '2026-01-02T00:00:00')", (placeholder_id,))
        conn.execute("UPDATE customer_users SET last_account_id = ? WHERE email = 'owner@example.com'", (placeholder_id,))
        conn.commit()
    assert report()["disposable"] == {"household_profiles": 1, "weather_daily_cache": 1}

    restart()

    assert account_numbers() == ["910-555-0101"]
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM household_profiles WHERE account_id = ?", (placeholder_id,)).fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM weather_daily_cache").fetchone()["n"] == 0
        assert conn.execute("SELECT last_account_id FROM customer_users WHERE email = 'owner@example.com'").fetchone()["last_account_id"] is None
    assert app.choose_customer_account_number("owner@example.com") == "910-555-0101"


def test_a_delete_the_database_refuses_leaves_the_row_and_the_app_still_starts(db, monkeypatch, caplog):
    # Something points at the account from a place the check does not know to look.
    placeholder_id = old_placeholder()
    with app.get_db_connection() as conn:
        key = "BIGINT" if conn.kind == "postgres" else "INTEGER"
        conn.execute(f"CREATE TABLE elsewhere (owner {key} NOT NULL REFERENCES accounts(id))")
        conn.execute("INSERT INTO elsewhere (owner) VALUES (?)", (placeholder_id,))
        conn.commit()
    if not ON_POSTGRES:
        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            raw = real_connect(*args, **kwargs)
            raw.execute("PRAGMA foreign_keys = ON")
            return raw
        monkeypatch.setattr(app.sqlite3, "connect", connect)

    with caplog.at_level(logging.ERROR, logger=app.APP_LOGGER_NAME):
        restart()

    assert any("account.placeholder_removal_failed" in record.getMessage() for record in caplog.records)
    assert account_numbers() == ["primary"]
    app.save_account_profile("910-555-0101", display_name="Winterberry Lane")      # Everything else still works.
    assert account_numbers() == ["910-555-0101", "primary"]


# --- One that holds anything is left alone --------------------------------------------------------

def _rename(account_id):
    _update("display_name = 'The lake house'")


def _update(assignment):
    with app.get_db_connection() as conn:
        conn.execute(f"UPDATE accounts SET {assignment} WHERE account_number = 'primary'")
        conn.commit()


def _customer():
    return app.get_customer_user_by_email("owner@example.com") or app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")


def _oauth_state(account_id):
    with app.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO national_grid_oauth_states (state_hash, account_number, customer_id, browser_hash, expires_at) "
            "VALUES ('abc', 'primary', 1, 'def', 9999999999)")
        conn.commit()


REAL_CONTENT = {
    "a new name": (_rename, None),
    "an electric company": (lambda account_id: _update("energy_company = 'Duke Energy Progress, LLC'"), None),
    "a meter value": (lambda account_id: _update("meter_value = 'M-1'"), None),
    "a reference day": (lambda account_id: _update("baseline_date = '2026-01-01'"), None),
    "being disabled": (lambda account_id: _update("disabled_at = '2026-01-01T00:00:00'"), None),
    "readings": (lambda account_id: app.import_interval_file_to_db(FIXTURE, account_number="primary"), "interval_readings"),
    "a person with access": (lambda account_id: app.add_account_access_email("primary", "owner@example.com"), "account_access_emails"),
    "a data permission": (lambda account_id: authorize_account("primary", email="owner@example.com"), "account_data_authorizations"),
    "an address": (lambda account_id: app.save_household_profile("primary", {"address": "1 Real St", "zip_code": "28715"}), "household_profiles"),
    "an inventory item": (lambda account_id: app.add_load_item("primary", "Freezer", 1, 120, True), "account_load_items"),
    "a note": (lambda account_id: app.add_customer_account_note("primary", _customer(), "2026-01-02", "Furnace serviced"), "account_notes"),
    "a billing record": (lambda account_id: app.record_customer_plan_selection(int(_customer()["id"]), "home", account_id=account_id), "customer_billing"),
    "an audit event": (lambda account_id: app.record_audit_event("account.profile_updated", actor_type="system", account_number="primary"), "audit_events"),
    "an alert choice": (lambda account_id: usage_alerts.save_preferences(app, int(_customer()["id"]), account_id, {"stale_data": True}), "usage_alert_preferences"),
    "a utility sign-in under way": (_oauth_state, "national_grid_oauth_states"),
}


@pytest.mark.parametrize("what", sorted(REAL_CONTENT))
def test_a_placeholder_that_holds_anything_is_kept_and_reported(db, what, caplog):
    add, table = REAL_CONTENT[what]
    placeholder_id = old_placeholder()
    add(placeholder_id)
    before = report()
    assert before["empty"] is False
    if table:
        assert before["holds"].get(table), before
    else:
        assert before["filled_in"], before

    with caplog.at_level(logging.WARNING, logger=app.APP_LOGGER_NAME):
        restart()

    assert "primary" in account_numbers() and app.find_account("primary")["id"] == placeholder_id
    assert report() == before                                 # Not one row under it was touched.
    kept = [record.getMessage() for record in caplog.records if "account.placeholder_kept" in record.getMessage()]
    assert kept and "Real St" not in kept[0] and "owner@example.com" not in kept[0]      # Counts only.


def test_every_table_filed_under_an_account_is_checked_without_being_listed(db):
    with app.get_db_connection() as conn:
        tables = account_cleanup._tables_with_account_id(app, conn)
    assert {"interval_readings", "imported_files", "customer_billing", "account_access_emails", "account_notes",
            "audit_events", "utility_connections", "usage_alert_preferences", "pending_signups", "affiliate_commissions",
            "account_legal_holds", "household_profiles"} <= set(tables)
    assert "accounts" not in tables


def test_the_report_command_prints_counts_and_changes_nothing(db, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["app.py", "--placeholder-account-report"])
    app.main()
    assert '"present": false' in capsys.readouterr().out

    placeholder_id = old_placeholder()
    app.save_household_profile("primary", {"address": "1 Real St", "zip_code": "28715"})
    app.main()
    printed = capsys.readouterr().out
    assert '"empty": false' in printed and '"household_profiles": 1' in printed and "Real St" not in printed
    assert app.find_account("primary")["id"] == placeholder_id


def test_a_person_can_then_remove_a_filled_placeholder_and_it_does_not_come_back(db):
    old_placeholder()
    app.save_household_profile("primary", {"address": "33 Test Lane", "zip_code": "28715"})
    app.record_audit_event("account.profile_updated", actor_type="system", account_number="primary")
    restart()
    assert account_numbers() == ["primary"]

    account_cleanup.purge_accounts(app, ["primary"], confirm=True)
    restart()

    assert account_numbers() == [] and app.verify_audit_chain()["valid"]


def test_removing_an_account_also_removes_its_alert_choices(db):
    authorize_account("fake-1", email="tester@example.com")
    customer = app.get_customer_user_by_email("tester@example.com")
    usage_alerts.save_preferences(app, int(customer["id"]), int(app.find_account("fake-1")["id"]), {"stale_data": True})

    account_cleanup.purge_accounts(app, ["fake-1"], confirm=True)

    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM usage_alert_preferences").fetchone()["n"] == 0


# --- Pages ----------------------------------------------------------------------------------------

def test_staff_with_no_accounts_see_an_empty_page_and_nothing_is_created(db):
    client = app.web_app.test_client()
    sign_in(client)

    for path in ("/", "/alerts", "/days", "/compare", "/notes", "/account", "/people", "/utility", "/inventory", "/history"):
        page = client.get(path)
        assert page.status_code == 200 and b"No electric accounts yet." in page.data, path
        assert b"account_number=primary" not in page.data and b"Primary account" not in page.data
    assert account_numbers() == []


def test_opening_a_number_that_is_not_on_file_creates_nothing(db):
    app.save_account_profile("910-555-0101", display_name="Winterberry Lane")
    client = app.web_app.test_client()
    sign_in(client)

    # An old bookmark or a link from before the placeholder was removed.
    for path in ("/", "/account", "/history", "/notes"):
        missing = client.get(path, query_string={"account_number": "primary"})
        assert missing.status_code == 404 and b"That account is not on file." in missing.data, path
    api = client.get("/api/day-detail", query_string={"account_number": "primary", "date": "2024-01-01"})
    assert api.status_code == 404 and api.get_json()["error"] == "No electric account with that number is on file."

    assert account_numbers() == ["910-555-0101"]
    # It is not remembered either: the next plain visit opens the real account.
    home = client.get("/")
    assert home.status_code == 200 and b"<strong>910-555-0101</strong>" in home.data


def test_staff_land_on_a_real_account_even_before_any_readings(db):
    app.save_account_profile("b-second", display_name="Birch Road")
    app.save_account_profile("a-first", display_name="Alder Court")
    client = app.web_app.test_client()
    sign_in(client)

    home = client.get("/account")

    assert home.status_code == 200 and b'name="account_number" value="a-first"' in home.data
    assert account_numbers() == ["a-first", "b-second"]


def test_staff_can_start_the_first_account_from_the_empty_page(db, monkeypatch):
    stub_utility_lookup(monkeypatch)
    client = app.web_app.test_client()
    sign_in(client)
    assert b"Start an account" in client.get("/").data

    saved = client.post("/account", data={"account_number": "910-555-0101", "display_name": "Winterberry Lane", "zip_code": "28715"})

    assert saved.status_code == 302 and account_numbers() == ["910-555-0101"]
    account = app.find_account("910-555-0101")
    assert account["display_name"] == "Winterberry Lane" and account["energy_company"] == "Duke Energy Progress, LLC"
    assert b"<strong>910-555-0101</strong>" in client.get("/").data


def test_a_form_sent_without_an_account_changes_nothing(db):
    client = app.web_app.test_client()
    sign_in(client)

    client.post("/account/notes", data={"account_number": "", "note_date": "2024-01-02", "body": "Furnace serviced"})
    client.post("/load-items", data={"account_number": "", "label": "Freezer", "quantity": "1", "watts_each": "120"})

    assert account_numbers() == []
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM account_notes").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM account_load_items").fetchone()["n"] == 0


def test_account_lists_are_in_name_order_with_nothing_pinned_first(db):
    for number, name in (("zz-9", "Alder Court"), ("primary", "Maple Street"), ("aa-1", "Zinnia Way")):
        app.save_account_profile(number, display_name=name)

    assert [item["display_name"] for item in app.list_accounts()] == ["Alder Court", "Maple Street", "Zinnia Way"]
    assert [item["display_name"] for item in app.list_account_page()["accounts"]] == ["Alder Court", "Maple Street", "Zinnia Way"]


# --- Databases from before accounts existed -------------------------------------------------------

def _legacy_database(with_rows):
    app.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(app.DB_PATH)
    conn.execute("CREATE TABLE imported_files (path TEXT PRIMARY KEY, modified_time REAL NOT NULL, interval_count INTEGER NOT NULL, imported_at TEXT NOT NULL)")
    conn.execute("CREATE TABLE interval_readings (start_epoch INTEGER NOT NULL, duration_s INTEGER NOT NULL, wh REAL NOT NULL, source_path TEXT NOT NULL, imported_at TEXT NOT NULL, PRIMARY KEY (start_epoch, duration_s))")
    if with_rows:
        conn.execute("INSERT INTO imported_files VALUES ('old.xml', 1.0, 2, '2024-01-01T00:00:00')")
        conn.execute("INSERT INTO interval_readings VALUES (1700000000, 900, 250.0, 'old.xml', '2024-01-01T00:00:00')")
        conn.execute("INSERT INTO interval_readings VALUES (1700000900, 900, 300.0, 'old.xml', '2024-01-01T00:00:00')")
    conn.commit()
    conn.close()


@pytest.mark.skipif(ON_POSTGRES, reason="Databases from before accounts existed were SQLite files.")
def test_readings_from_before_accounts_existed_keep_a_home_and_are_never_removed(db):
    _legacy_database(with_rows=True)

    restart(), restart()

    assert account_numbers() == ["primary"]
    held = report()
    assert held["empty"] is False and held["holds"]["interval_readings"] == 2 and held["holds"]["imported_files"] == 1


@pytest.mark.skipif(ON_POSTGRES, reason="Databases from before accounts existed were SQLite files.")
def test_an_old_database_with_nothing_in_it_gets_no_account(db):
    _legacy_database(with_rows=False)

    restart()

    assert account_numbers() == []
    with app.get_db_connection() as conn:
        assert "account_id" in app.table_columns(conn, "interval_readings") and "account_id" in app.table_columns(conn, "imported_files")
