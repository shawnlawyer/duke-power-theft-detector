"""Affiliates sign in with a password and then a code from their email. Nothing is signed in until both are right."""
import re
import threading

import pytest

import app
import sign_in_codes
from test_affiliate_portal import APP, admin_client, approved_affiliate, set_up_portal
from test_app import configure_tmp_paths

PASSWORD = "affiliate-pass-123"


@pytest.fixture
def pat(tmp_path, monkeypatch):
    """An approved affiliate with a portal sign-in, signed out, on a server that asks for the code."""
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    approved_affiliate("Pat Partner", "pat@example.com", "pat-1", admin_client())
    set_up_portal(app.web_app.test_client(), "pat", PASSWORD)
    app.EMAIL_OUTBOX.clear()
    monkeypatch.setenv("POWER_AFFILIATE_SIGN_IN_CODE", "1")
    yield app.web_app.test_client()
    app.EMAIL_OUTBOX.clear()


def password_step(client, password=PASSWORD):
    return client.post("/affiliates/sign-in", base_url=APP, data={"username": "pat", "password": password})


def emailed_code():
    message = app.EMAIL_OUTBOX[-1]
    assert message["recipient"] == "pat@example.com"
    return re.search(r"\b(\d{6})\b", message["text_body"]).group(1)


def enter(client, code):
    return client.post("/affiliates/sign-in/code", base_url=APP, data={"code": code})


def signed_in(client):
    return client.get("/affiliates", base_url=APP).status_code == 200


def a_wrong_code():
    return "000000" if emailed_code() != "000000" else "111111"


def test_the_right_password_alone_signs_nobody_in(pat):
    answer = password_step(pat)
    assert answer.status_code == 302 and answer.headers["Location"].endswith("/affiliates/sign-in/code")
    assert not signed_in(pat)
    assert pat.get_cookie(app.AFFILIATE_SESSION_COOKIE, domain="localhost", path="/affiliates") is None
    for path in ("/affiliates", "/affiliates/payouts", "/affiliates/account", "/affiliates/share"):
        assert pat.get(path, base_url=APP).headers["Location"].endswith("/affiliates/sign-in"), path

    assert len(app.EMAIL_OUTBOX) == 1
    message = app.EMAIL_OUTBOX[0]
    assert message["subject"].endswith("is your Home Energy Watch affiliate sign-in code") and emailed_code() in message["subject"]
    assert "It works once, for 10 minutes." in message["text_body"] and "someone has your password" in message["text_body"]

    page = pat.get("/affiliates/sign-in/code", base_url=APP)
    text = page.get_data(as_text=True)
    assert page.status_code == 200 and page.headers["Cache-Control"] == "no-store"
    assert "We emailed a 6-digit code to p***@example.com" in text and "pat@example.com" not in text
    assert emailed_code() not in text and 'autocomplete="one-time-code"' in text
    # The browser holds a signed reference, not the code.
    cookie = pat.get_cookie(app.AFFILIATE_CODE_COOKIE, domain="localhost", path="/affiliates")
    assert cookie is not None and cookie.http_only and emailed_code() not in cookie.value
    # Only a keyed hash of the code is stored.
    with app.get_db_connection() as conn:
        stored = dict(conn.execute("SELECT * FROM sign_in_codes").fetchone())
    assert emailed_code() not in str(stored) and len(stored["code_hash"]) == 64


def test_the_code_from_the_email_finishes_the_sign_in_once(pat):
    password_step(pat)
    code = emailed_code()
    done = enter(pat, f" {code[:3]}-{code[3:]} ")                            # Typed the way people copy it.
    assert done.status_code == 302 and done.headers["Location"].endswith("/affiliates")
    assert signed_in(pat) and b"Welcome, Pat Partner" in pat.get("/affiliates", base_url=APP).data
    assert pat.get_cookie(app.AFFILIATE_CODE_COOKIE, domain="localhost", path="/affiliates") is None
    events = app.list_audit_events()["events"]
    finished = next(event for event in events if event["action"] == "affiliate.signed_in")
    assert finished["metadata"] == {"second_step": "email_code"}
    assert any(event["action"] == "affiliate.sign_in_code_sent" for event in events)

    # The same code cannot be used again, by this browser or another that has the password.
    other = app.web_app.test_client()
    assert password_step(other).headers["Location"].endswith("/affiliates/sign-in") and len(app.EMAIL_OUTBOX) == 1
    assert enter(other, code).headers["Location"].endswith("/affiliates/sign-in") and not signed_in(other)
    with app.get_db_connection() as conn:
        assert [int(row["used"]) for row in conn.execute("SELECT used FROM sign_in_codes ORDER BY id").fetchall()] == [1]


def test_wrong_codes_are_counted_and_the_sign_in_is_thrown_away_after_five(pat):
    password_step(pat)
    wrong = a_wrong_code()
    for attempt in range(sign_in_codes.MAX_TRIES - 1):
        refused = enter(pat, wrong)
        assert refused.status_code == 400 and b"That code isn&#39;t right." in refused.data, attempt
        assert not signed_in(pat)
    last = enter(pat, wrong)
    assert last.status_code == 302 and last.headers["Location"].endswith("/affiliates/sign-in")
    # Even the right code is no use now: the password step has to be done again.
    late = enter(pat, emailed_code())
    assert late.status_code == 302 and late.headers["Location"].endswith("/affiliates/sign-in") and not signed_in(pat)
    assert pat.get("/affiliates/sign-in/code", base_url=APP).headers["Location"].endswith("/affiliates/sign-in")


def test_a_code_stops_working_after_ten_minutes(pat, monkeypatch):
    password_step(pat)
    code = emailed_code()
    real = sign_in_codes.time.time
    monkeypatch.setattr(sign_in_codes.time, "time", lambda: real() + sign_in_codes.CODE_SECONDS + 1)
    late = enter(pat, code)
    assert late.status_code == 302 and late.headers["Location"].endswith("/affiliates/sign-in") and not signed_in(pat)


def later(monkeypatch, seconds):
    real = sign_in_codes.time.time
    monkeypatch.setattr(sign_in_codes.time, "time", lambda: real() + seconds)


def test_only_one_code_is_emailed_in_ten_minutes(pat, monkeypatch):
    assert sign_in_codes.SEND_EVERY_SECONDS == 600
    password_step(pat)
    code = emailed_code()
    page = pat.get("/affiliates/sign-in/code", base_url=APP).get_data(as_text=True)
    assert "One code is sent every 10 minutes" in page and "send a new code" not in page
    # There is no way to ask for another from the code page.
    assert pat.post("/affiliates/sign-in/code/resend", base_url=APP).status_code in (404, 405)

    # Signing in again, here or on another device, sends nothing and carries on with the same code.
    laptop = app.web_app.test_client()
    for client in (pat, laptop, laptop):
        again = password_step(client)
        assert again.headers["Location"].endswith("/affiliates/sign-in/code") and len(app.EMAIL_OUTBOX) == 1
    told = laptop.get("/affiliates/sign-in/code", base_url=APP).get_data(as_text=True)
    assert "Your sign-in code was already emailed and still works. A new one can be sent in 10 minutes." in told
    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS n FROM sign_in_codes").fetchone()["n"]) == 1
    assert enter(laptop, code).headers["Location"].endswith("/affiliates") and signed_in(laptop)

    # Used, and still inside the ten minutes: signing in again waits, and says for how long.
    later(monkeypatch, 4 * 60 + 30)
    waiting = app.web_app.test_client()
    assert password_step(waiting).headers["Location"].endswith("/affiliates/sign-in") and len(app.EMAIL_OUTBOX) == 1
    notice = waiting.get("/affiliates/sign-in", base_url=APP).get_data(as_text=True)
    assert "A sign-in code was emailed in the last ten minutes and can no longer be used. A new one can be sent in 6 minutes." in notice
    assert waiting.get_cookie(app.AFFILIATE_CODE_COOKIE, domain="localhost", path="/affiliates") is None

    # Ten minutes after the first email, the next sign-in gets a new code.
    later(monkeypatch, sign_in_codes.SEND_EVERY_SECONDS)
    assert password_step(waiting).headers["Location"].endswith("/affiliates/sign-in/code") and len(app.EMAIL_OUTBOX) == 2
    assert enter(waiting, emailed_code()).headers["Location"].endswith("/affiliates") and signed_in(waiting)


def test_five_wrong_codes_do_not_earn_a_new_email(pat):
    password_step(pat)
    wrong = a_wrong_code()
    for _attempt in range(sign_in_codes.MAX_TRIES):
        enter(pat, wrong)
    assert password_step(pat).headers["Location"].endswith("/affiliates/sign-in") and len(app.EMAIL_OUTBOX) == 1
    assert "can no longer be used. A new one can be sent in 10 minutes." in pat.get("/affiliates/sign-in", base_url=APP).get_data(as_text=True)


def test_signing_in_after_ten_minutes_cancels_the_earlier_code(pat, monkeypatch):
    password_step(pat)
    first = emailed_code()
    later(monkeypatch, sign_in_codes.SEND_EVERY_SECONDS)
    laptop = app.web_app.test_client()
    password_step(laptop)
    second = emailed_code()
    assert len(app.EMAIL_OUTBOX) == 2
    # The first browser's pending sign-in is gone, whatever it types.
    assert enter(pat, first).headers["Location"].endswith("/affiliates/sign-in") and not signed_in(pat)
    assert enter(laptop, second).headers["Location"].endswith("/affiliates") and signed_in(laptop)


def test_two_sign_ins_at_once_send_one_code(pat):
    affiliate_user_id = None
    with app.get_db_connection() as conn:
        affiliate_user_id = int(conn.execute("SELECT id FROM affiliate_users").fetchone()["id"])
    results = []

    def begin():
        results.append(sign_in_codes.start(app, "affiliate", affiliate_user_id))

    threads = [threading.Thread(target=begin) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert len(results) == 8 and sum(1 for _reference, code, _wait in results if code is not None) == 1
    assert len({reference for reference, _code, _wait in results}) == 1      # Everyone is pointed at the one code.
    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS n FROM sign_in_codes").fetchone()["n"]) == 1


def test_a_code_cannot_be_used_from_a_browser_that_never_gave_the_password(pat):
    password_step(pat)
    code = emailed_code()
    stranger = app.web_app.test_client()
    refused = enter(stranger, code)
    assert refused.status_code == 302 and refused.headers["Location"].endswith("/affiliates/sign-in") and not signed_in(stranger)
    # A made-up reference is refused too.
    stranger.set_cookie(app.AFFILIATE_CODE_COOKIE, "made-up", domain="localhost", path="/affiliates")
    assert enter(stranger, code).headers["Location"].endswith("/affiliates/sign-in") and not signed_in(stranger)
    assert len(app.EMAIL_OUTBOX) == 1
    # The real browser is unaffected.
    assert enter(pat, code).headers["Location"].endswith("/affiliates") and signed_in(pat)


def test_a_wrong_password_sends_nothing(pat):
    refused = password_step(pat, "not-the-password")
    assert refused.headers["Location"].endswith("/affiliates/sign-in") and app.EMAIL_OUTBOX == []
    assert pat.get_cookie(app.AFFILIATE_CODE_COOKIE, domain="localhost", path="/affiliates") is None
    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS n FROM sign_in_codes").fetchone()["n"]) == 0


def test_if_the_email_cannot_be_sent_nobody_is_signed_in(pat, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("mail service refused: secret-detail")

    working = app.deliver_transactional_email
    monkeypatch.setattr(app, "deliver_transactional_email", broken)
    answer = password_step(pat)
    assert answer.headers["Location"].endswith("/affiliates/sign-in") and not signed_in(pat)
    page = pat.get("/affiliates/sign-in", base_url=APP).get_data(as_text=True)
    assert "We couldn&#39;t email your sign-in code just now." in page and "secret-detail" not in page
    # An email that never left does not use up the ten minutes.
    monkeypatch.setattr(app, "deliver_transactional_email", working)
    assert password_step(pat).headers["Location"].endswith("/affiliates/sign-in/code") and len(app.EMAIL_OUTBOX) == 1
    assert enter(pat, emailed_code()).headers["Location"].endswith("/affiliates") and signed_in(pat)


def test_a_paused_or_removed_affiliate_cannot_finish_with_a_code_sent_earlier(pat):
    password_step(pat)
    code = emailed_code()
    affiliate = next(a for a in app.list_affiliate_accounts() if a["slug"] == "pat-1")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE affiliate_accounts SET status = 'ended' WHERE id = ?", (affiliate["id"],))
        conn.commit()
    assert enter(pat, code).headers["Location"].endswith("/affiliates/sign-in") and not signed_in(pat)


def test_two_tries_at_once_cannot_get_more_than_the_five_allowed(pat):
    password_step(pat)
    reference = None
    with app.get_db_connection() as conn:
        reference = conn.execute("SELECT public_id FROM sign_in_codes").fetchone()["public_id"]
    wrong, outcomes = a_wrong_code(), []

    def guess():
        outcomes.append(sign_in_codes.check(app, "affiliate", reference, wrong)[1])

    threads = [threading.Thread(target=guess) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    with app.get_db_connection() as conn:
        assert int(conn.execute("SELECT tries FROM sign_in_codes").fetchone()["tries"]) == sign_in_codes.MAX_TRIES
    # Twelve guesses arrived together; no more than five were ever compared with the code.
    assert outcomes.count("wrong") <= sign_in_codes.MAX_TRIES and set(outcomes) <= {"wrong", "expired"}
    assert sign_in_codes.check(app, "affiliate", reference, emailed_code()) == (None, "expired")


def test_the_setting_and_what_stays_as_it_was(pat, monkeypatch):
    # Under test the step is off unless asked for; on a real server it is on unless switched off.
    monkeypatch.delenv("POWER_AFFILIATE_SIGN_IN_CODE")
    assert app.affiliate_sign_in_code_required() is False
    monkeypatch.setenv("POWER_ENV", "production")
    assert app.affiliate_sign_in_code_required() is True
    monkeypatch.setenv("POWER_AFFILIATE_SIGN_IN_CODE", "0")
    assert app.affiliate_sign_in_code_required() is False
    monkeypatch.setenv("POWER_ENV", "test")
    # With it off, the password signs in as before and no code is sent.
    assert password_step(pat).headers["Location"].endswith("/affiliates") and signed_in(pat) and app.EMAIL_OUTBOX == []
    assert sign_in_codes.tidy(" 12 34-56 ") == "123456" and sign_in_codes.tidy(None) == ""
