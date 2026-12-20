"""Regression tests for what the December security audit still found on main.

The critical and high findings were already fixed and are covered in
tests/test_access_control.py. These cover the remaining medium and low ones:
attempt counters that could lose a count, places with no attempt limit at all,
helper buttons that sent no security token, and smaller hardening.
"""

import re
import threading
from pathlib import Path

import pytest

import app

from tests.test_app import (
    FIXTURE,
    authorize_account,
    configure_tmp_paths,
    customer_sign_in,
    sign_in,
)

ROOT = Path(__file__).resolve().parents[1]


def start(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.ensure_database()
    return app.web_app.test_client()


def with_history(tmp_path, monkeypatch, account_number):
    """The helper panels sit on the usage pages, which need readings to show."""
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "Weather is off in this test."})
    history = tmp_path / "input" / "history.xml"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number=account_number, display_name="Test Home")
    authorize_account(account_number, email="owner@example.com")


def messages(client):
    with client.session_transaction() as flask_session:
        return [message for _, message in flask_session.get("_flashes", [])]


# --- Attempt counters count every attempt ---------------------------------------------------


def test_the_limit_allows_exactly_the_stated_number_then_says_how_long_to_wait(tmp_path, monkeypatch):
    start(tmp_path, monkeypatch)
    answers = [app.consume_rate_limit("audit_window", "someone", 3, 600, now_epoch=1_000 + second) for second in range(5)]

    assert [answer["allowed"] for answer in answers] == [True, True, True, False, False]
    # The window is fixed from the first attempt; refused attempts do not push it out.
    assert answers[3]["retry_after"] == 597
    assert answers[4]["retry_after"] == 596
    assert app.consume_rate_limit("audit_window", "someone", 3, 600, now_epoch=1_600)["allowed"] is True
    # Someone else, and another kind of limit, are counted on their own.
    assert app.consume_rate_limit("audit_window", "someone else", 3, 600, now_epoch=1_004)["allowed"] is True
    assert app.consume_rate_limit("audit_other", "someone", 3, 600, now_epoch=1_004)["allowed"] is True


def test_a_limit_of_none_refuses_the_first_attempt(tmp_path, monkeypatch):
    start(tmp_path, monkeypatch)
    assert app.consume_rate_limit("audit_closed", "someone", 0, 600)["allowed"] is False


def test_giving_an_attempt_back_lets_it_be_used_again(tmp_path, monkeypatch):
    start(tmp_path, monkeypatch)
    assert app.consume_rate_limit("audit_release", "someone", 1, 600)["allowed"] is True
    assert app.consume_rate_limit("audit_release", "someone", 1, 600)["allowed"] is False
    app.release_rate_limit("audit_release", "someone")
    assert app.consume_rate_limit("audit_release", "someone", 1, 600)["allowed"] is True


def test_failed_sign_ins_lock_at_the_limit_and_start_over_after_the_window(tmp_path, monkeypatch):
    start(tmp_path, monkeypatch)
    identity = app.auth_rate_limit_identity("audit_login", "person@example.com", "203.0.113.5")
    limit = app.AUTH_RATE_LIMIT_MAX_ATTEMPTS

    results = [app.record_auth_failure("audit_login", identity, now_epoch=5_000 + attempt) for attempt in range(limit)]

    assert [result["attempt_count"] for result in results] == list(range(1, limit + 1))
    assert [result["blocked"] for result in results] == [False] * (limit - 1) + [True]
    assert results[-1]["retry_after"] == app.AUTH_RATE_LIMIT_BLOCK_SECONDS
    locked = app.auth_rate_limit_status("audit_login", identity, now_epoch=5_000 + limit)
    assert locked["blocked"] is True

    later = 5_000 + app.AUTH_RATE_LIMIT_WINDOW_SECONDS + app.AUTH_RATE_LIMIT_BLOCK_SECONDS + 10
    fresh = app.record_auth_failure("audit_login", identity, now_epoch=later)
    assert fresh == {"blocked": False, "retry_after": 0, "attempt_count": 1}
    assert app.auth_rate_limit_status("audit_login", identity, now_epoch=later)["blocked"] is False


def together(work, count):
    """Run the same call on many threads released at the same moment."""
    gate = threading.Barrier(count)
    results, errors = [], []

    def run():
        try:
            gate.wait(timeout=10)
            results.append(work())
        except Exception as exc:  # pragma: no cover - reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert len(results) == count
    return results


def test_requests_that_arrive_together_cannot_get_more_than_the_limit(tmp_path, monkeypatch):
    start(tmp_path, monkeypatch)
    for round_number in range(5):
        answers = together(lambda: app.consume_rate_limit("audit_race", f"round-{round_number}", 4, 600), 16)
        assert sum(1 for answer in answers if answer["allowed"]) == 4


def test_failures_that_arrive_together_are_all_counted(tmp_path, monkeypatch):
    start(tmp_path, monkeypatch)
    for round_number in range(5):
        identity = app.auth_rate_limit_identity("audit_fail_race", f"person{round_number}@example.com", "203.0.113.9")
        results = together(lambda: app.record_auth_failure("audit_fail_race", identity), 4)
        assert sorted(result["attempt_count"] for result in results) == [1, 2, 3, 4]
        assert app.auth_rate_limit_status("audit_fail_race", identity)["attempt_count"] == 4


# --- Places that had no attempt limit ---------------------------------------------------------


def test_passkey_sign_in_starts_are_limited_for_one_network_address(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    statuses = [
        client.post("/login/passkey/start", data={"email": f"person{number}@example.com"}).status_code
        for number in range(app.PASSKEY_START_LIMIT_PER_ADDRESS + 2)
    ]
    assert statuses == [200] * app.PASSKEY_START_LIMIT_PER_ADDRESS + [429, 429]

    refused = client.post("/login/passkey/start", data={"email": "another@example.com"})
    assert refused.status_code == 429
    assert "Too many sign-in attempts" in refused.get_json()["error"]
    assert int(refused.headers["Retry-After"]) >= 1
    assert "publicKey" not in refused.get_json()

    elsewhere = client.post(
        "/login/passkey/start", data={"email": "another@example.com"}, environ_base={"REMOTE_ADDR": "198.51.100.77"}
    )
    assert elsewhere.status_code == 200


def test_passkey_sign_in_starts_are_limited_for_one_email_whatever_the_address(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    authorize_account("acct-passkey", email="owner@example.com")

    def ask(email, attempt):
        return client.post(
            "/login/passkey/start", data={"email": email}, environ_base={"REMOTE_ADDR": f"198.51.100.{attempt + 1}"}
        ).status_code

    real = [ask("Owner@Example.com ", attempt) for attempt in range(app.PASSKEY_START_LIMIT_PER_EMAIL + 1)]
    unknown = [ask("nobody@example.com", attempt + 100) for attempt in range(app.PASSKEY_START_LIMIT_PER_EMAIL + 1)]

    # The same answer for an address with an account and one without, so the limit tells nothing.
    assert real == unknown == [200] * app.PASSKEY_START_LIMIT_PER_EMAIL + [429]


def staff_with_authenticator(client, monkeypatch):
    import pyotp

    sign_in(client)
    staff_user = app.get_staff_user_by_email("commission@example.gov")
    enrollment = app.begin_staff_mfa_enrollment(int(staff_user["id"]))
    app.confirm_staff_mfa_enrollment(int(staff_user["id"]), pyotp.TOTP(str(enrollment["secret"])).now())
    refreshed = app.get_staff_user_by_id(int(staff_user["id"]))
    with client.session_transaction() as flask_session:
        flask_session["staff_auth_version"] = int(refreshed.get("auth_version") or 1)
    checked = []

    def check(staff_user_id, code):
        checked.append(code)
        return "authenticator" if code == "111111" else None

    monkeypatch.setattr(app, "verify_staff_mfa_code", check)
    return refreshed, checked


def test_guessing_the_code_to_replace_recovery_codes_stops_after_five_tries(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    staff_user, checked = staff_with_authenticator(client, monkeypatch)
    before = app.get_staff_user_by_id(int(staff_user["id"]))["auth_version"]

    for guess in range(app.STAFF_CONFIRMATION_ATTEMPTS):
        answer = client.post("/staff/security/mfa/recovery-codes", data={"code": f"00000{guess}"})
        assert answer.status_code == 302
        assert "did not work" in messages(client)[-1]
    assert len(checked) == app.STAFF_CONFIRMATION_ATTEMPTS

    # Even the right code is not looked at until the wait is over.
    blocked = client.post("/staff/security/mfa/recovery-codes", data={"code": "111111"})
    assert blocked.status_code == 302
    assert messages(client)[-1] == "Too many attempts. Wait 15 minutes, then try again."
    assert len(checked) == app.STAFF_CONFIRMATION_ATTEMPTS
    assert app.get_staff_user_by_id(int(staff_user["id"]))["auth_version"] == before


def test_replacing_recovery_codes_still_works_with_the_right_code(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    staff_with_authenticator(client, monkeypatch)

    page = client.post("/staff/security/mfa/recovery-codes", data={"code": "111111"})

    assert page.status_code == 200
    assert b"Recovery Codes" in page.data or b"recovery codes" in page.data


def test_guessing_to_turn_the_authenticator_off_stops_after_five_tries(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    staff_user, _ = staff_with_authenticator(client, monkeypatch)
    assert app.staff_mfa_required() is False  # Only outside production can it be turned off at all.

    for guess in range(app.STAFF_CONFIRMATION_ATTEMPTS):
        client.post("/staff/security/mfa/disable", data={"password": f"wrong-{guess}", "code": "111111"})
    blocked = client.post("/staff/security/mfa/disable", data={"password": "test-password-123", "code": "111111"})

    assert blocked.status_code == 302
    assert messages(client)[-1] == "Too many attempts. Wait 15 minutes, then try again."
    assert app.get_staff_user_by_id(int(staff_user["id"]))["mfa_enabled"]


def test_guessing_the_password_for_a_data_deletion_stops_after_five_tries(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    sign_in(client)
    deletions = []
    monkeypatch.setattr(app, "execute_account_data_deletion", lambda request_id, staff_id: deletions.append(request_id))

    for guess in range(app.STAFF_CONFIRMATION_ATTEMPTS):
        answer = client.post("/data-requests/1/execute", data={"password": f"wrong-{guess}"})
        assert answer.status_code == 302
        assert messages(client)[-1] == "That password did not work."
    blocked = client.post("/data-requests/1/execute", data={"password": "test-password-123"})

    assert blocked.status_code == 302
    assert messages(client)[-1] == "Too many attempts. Wait 15 minutes, then try again."
    assert deletions == []


def test_the_equipment_helper_has_an_hourly_limit_and_a_length_limit(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    authorize_account("acct-helper", email="owner@example.com")
    customer_sign_in(client)
    asked = []
    monkeypatch.setattr(app, "extract_equipment_proposal", lambda statement: asked.append(statement) or [])

    def describe(statement):
        return client.post("/api/equipment-proposal", json={"account_number": "acct-helper", "statement": statement})

    too_long = describe("x" * (app.EQUIPMENT_PROPOSAL_MAX_STATEMENT_CHARS + 1))
    assert too_long.status_code == 400
    assert asked == []  # Nothing over the length limit reaches the paid model.

    statuses = [describe(f"We have heater number {number}").status_code for number in range(app.EQUIPMENT_PROPOSAL_RATE_LIMIT + 1)]
    assert statuses == [200] * app.EQUIPMENT_PROPOSAL_RATE_LIMIT + [429]
    assert len(asked) == app.EQUIPMENT_PROPOSAL_RATE_LIMIT

    refused = describe("One more heater")
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) >= 1


def test_the_data_download_cannot_be_requested_over_and_over(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    authorize_account("acct-export", email="owner@example.com")
    customer_sign_in(client)

    downloads = [client.get("/customer/data-export.zip") for _ in range(app.CUSTOMER_DATA_EXPORT_LIMIT)]
    assert [download.status_code for download in downloads] == [200] * app.CUSTOMER_DATA_EXPORT_LIMIT
    assert all(download.mimetype == "application/zip" for download in downloads)

    refused = client.get("/customer/data-export.zip")
    assert refused.status_code == 302
    assert "/customer/data-requests" in refused.headers["Location"]
    assert "Please wait a little" in messages(client)[-1]


# --- The helper buttons send the security token -------------------------------------------------


def test_the_helper_buttons_send_the_page_security_token():
    script = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    for target in ("assistant.dataset.apiUrl", "onboarding.dataset.proposalUrl", "onboarding.dataset.confirmUrl"):
        call = script[script.index(f"fetch({target}"):]
        call = call[: call.index("});")]
        assert 'method: "POST"' in call
        assert '"X-CSRF-Token"' in call, target
    # No request that changes something is sent without the token anywhere in the scripts.
    for path in (ROOT / "static").glob("*.js"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"fetch\(", text):
            call = text[match.start(): text.index("});", match.start())] if "});" in text[match.start():] else ""
            if 'method: "POST"' in call:
                assert "X-CSRF-Token" in call, f"{path.name}: {call[:80]}"


def test_the_equipment_helper_is_refused_without_the_token_and_works_with_it(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    with_history(tmp_path, monkeypatch, "acct-token")
    customer_sign_in(client)
    monkeypatch.setitem(app.web_app.config, "CSRF_ENFORCE_TESTS", True)
    monkeypatch.setattr(app, "extract_equipment_proposal", lambda statement: [])

    page = client.get("/customer/home-setup", query_string={"account_number": "acct-token"})
    assert page.status_code == 200
    section = re.search(rb'<section[^>]*id="household-onboarding"[^>]*>', page.data)
    assert section is not None
    token = re.search(rb'data-csrf="([^"]+)"', section.group(0)).group(1).decode()
    body = {"account_number": "acct-token", "statement": "We have an electric tankless water heater"}

    without = client.post("/api/equipment-proposal", json=body)
    with_token = client.post("/api/equipment-proposal", json=body, headers={"X-CSRF-Token": token})

    assert without.status_code == 400
    assert with_token.status_code == 200
    assert with_token.get_json()["requires_confirmation"] is True


def test_the_household_guide_carries_the_token_when_it_is_switched_on(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_HOUSEHOLD_GUIDE", "true")
    with_history(tmp_path, monkeypatch, "acct-guide")
    customer_sign_in(client)

    page = client.get("/customer/ask", query_string={"account_number": "acct-guide"})

    assert page.status_code == 200
    section = re.search(rb'<section[^>]*id="household-assistant"[^>]*>', page.data)
    assert section is not None and b'data-csrf="' in section.group(0)


# --- Smaller hardening ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/login",
        "/login/token?token=not-a-real-token",
        "/staff/mfa/challenge",
        "/staff/setup/not-a-real-token",
        "/staff/forgot-password",
        "/staff/reset-password?token=not-a-real-token",
        "/forgot-password",
        "/customer/reset-password?token=not-a-real-token",
        "/affiliates/sign-in",
        "/affiliates/reset/not-a-real-token",
        "/affiliates/setup/not-a-real-token",
    ],
)
def test_sign_in_pages_are_never_kept_by_the_browser(tmp_path, monkeypatch, path):
    client = start(tmp_path, monkeypatch)
    answer = client.get(path)
    assert answer.status_code in (200, 302, 404, 410)
    assert "no-store" in answer.headers.get("Cache-Control", "")


def test_public_pages_are_not_marked_no_store(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    assert "no-store" not in client.get("/pricing").headers.get("Cache-Control", "")


def test_a_team_session_without_a_version_is_signed_out(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    sign_in(client)
    assert client.get("/staff/security").status_code == 200

    with client.session_transaction() as flask_session:
        del flask_session["staff_auth_version"]
    answer = client.get("/staff/security")

    assert answer.status_code == 302
    assert "/login" in answer.headers["Location"]
    with client.session_transaction() as flask_session:
        assert flask_session.get("staff_user_id") is None
        assert flask_session.get("staff_auth_version") is None


def test_a_customer_session_without_a_version_is_signed_out(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    authorize_account("acct-session", email="owner@example.com")
    customer_sign_in(client)
    assert client.get("/customer").status_code == 200

    with client.session_transaction() as flask_session:
        flask_session["customer_auth_version"] = "not a number"
    answer = client.get("/customer")

    assert answer.status_code == 302
    assert "/login" in answer.headers["Location"]
    with client.session_transaction() as flask_session:
        assert flask_session.get("customer_user_id") is None


def test_a_session_with_the_current_version_stays_signed_in(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    authorize_account("acct-stays", email="owner@example.com")
    customer_sign_in(client)
    for _ in range(3):
        assert client.get("/customer").status_code == 200


@pytest.mark.parametrize(
    "value",
    ["=1+1", "+1", "-1", "@SUM(A1)", "\t=1+1", "\r=1+1", "\n=1+1", "  =HYPERLINK(\"http://example.com\")", " \n\t@cmd"],
)
def test_exported_cells_that_a_spreadsheet_would_run_are_made_plain_text(value):
    assert app.audit_csv_value(value) == "'" + value


@pytest.mark.parametrize("value", ["staff.login_succeeded", "Owner changed 2 + 2", "a=b", "", "acct-1"])
def test_ordinary_exported_cells_are_left_alone(value):
    assert app.audit_csv_value(value) == value
    assert app.audit_csv_value(None) == ""
    assert app.audit_csv_value(12) == 12


def test_the_sitemap_escapes_its_addresses(tmp_path, monkeypatch):
    client = start(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_MARKETING_BASE_URL", "https://homeenergywatch.com/?a=1&b=<2>")

    sitemap = client.get("/sitemap.xml")

    assert sitemap.status_code == 200
    text = sitemap.get_data(as_text=True)
    assert "&amp;b=&lt;2&gt;" in text
    assert "<2>" not in text
    from lxml import etree

    etree.fromstring(sitemap.data)  # Still a well-formed document.
