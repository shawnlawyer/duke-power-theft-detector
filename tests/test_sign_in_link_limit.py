"""One sign-in link is emailed to an address every ten minutes, however often it is asked for."""
import re

import pytest

import app
from test_access_control import COMMISSION_EMAIL
from test_app import bootstrap_staff, configure_tmp_paths, token_from_latest_email

OWNER = "owner@example.com"
STAFF = "commission@example.gov"


@pytest.fixture
def site(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.EMAIL_OUTBOX.clear()
    bootstrap_staff()
    app.create_customer_user(OWNER, "Home Owner", "customer-password-123")
    yield app.web_app.test_client()
    app.EMAIL_OUTBOX.clear()


def ask(client, email):
    return client.post("/login", data={"email": email})


def later(monkeypatch, seconds):
    real = app.time.time
    monkeypatch.setattr(app.time, "time", lambda: real() + seconds)


def notice(response):
    """The part of the page a person reads, without the per-visit form tokens around it."""
    return re.search(r"<main.*?</main>", response.get_data(as_text=True), re.S).group(0)


def test_a_second_request_inside_ten_minutes_sends_nothing(site, monkeypatch):
    assert app.SIGN_IN_LINK_SECONDS == 600
    first = ask(site, OWNER)
    assert first.status_code == 200 and "Your sign-in link is on its way." in notice(first)
    assert "Only one link is sent to an address every ten minutes." in notice(first)
    assert len(app.EMAIL_OUTBOX) == 1
    token = token_from_latest_email()

    again = ask(site, OWNER)
    assert again.status_code == 429 and len(app.EMAIL_OUTBOX) == 1
    text = notice(again)
    assert "A sign-in link was already requested." in text and "You can ask for another in 10 minutes." in text
    assert "on its way" not in text

    # It goes by the address, not the browser, and not how the address was typed.
    for client, typed in ((app.web_app.test_client(), OWNER), (site, "  Owner@Example.com ")):
        assert ask(client, typed).status_code == 429
    assert len(app.EMAIL_OUTBOX) == 1

    later(monkeypatch, 3 * 60 + 20)
    assert "You can ask for another in 7 minutes." in notice(ask(site, OWNER))
    later(monkeypatch, 6 * 60)                                              # 9 minutes 20 seconds after the link went out.
    assert "You can ask for another in 1 minute." in notice(ask(site, OWNER))
    assert len(app.EMAIL_OUTBOX) == 1

    # The link that was sent is untouched by the refused requests.
    assert site.post("/login/token", data={"token": token}).status_code == 302
    assert site.get("/customer").status_code == 200


def test_ten_minutes_later_another_link_is_sent(site, monkeypatch):
    ask(site, OWNER)
    first = token_from_latest_email()
    later(monkeypatch, app.SIGN_IN_LINK_SECONDS)
    answer = ask(site, OWNER)
    assert answer.status_code == 200 and len(app.EMAIL_OUTBOX) == 2
    assert token_from_latest_email() != first
    assert ask(site, OWNER).status_code == 429 and len(app.EMAIL_OUTBOX) == 2


def test_each_address_has_its_own_ten_minutes(site):
    app.create_customer_user("second@example.com", "Second Owner", "customer-password-123")
    assert [ask(site, email).status_code for email in (OWNER, "second@example.com", STAFF, COMMISSION_EMAIL)] == [200] * 4
    assert sorted(message["recipient"] for message in app.EMAIL_OUTBOX) == sorted([OWNER, "second@example.com", STAFF, COMMISSION_EMAIL])
    # Team members and commission reviewers wait the same ten minutes as customers.
    assert [ask(site, email).status_code for email in (OWNER, "second@example.com", STAFF, COMMISSION_EMAIL)] == [429] * 4
    assert len(app.EMAIL_OUTBOX) == 4


def test_the_answer_does_not_say_whether_an_address_has_an_account(site):
    known_first, stranger_first = ask(site, OWNER), ask(site, "stranger@example.com")
    known_again, stranger_again = ask(site, OWNER), ask(site, "stranger@example.com")
    assert (known_first.status_code, known_again.status_code) == (stranger_first.status_code, stranger_again.status_code) == (200, 429)
    assert notice(known_first) == notice(stranger_first) and notice(known_again) == notice(stranger_again)
    assert [message["recipient"] for message in app.EMAIL_OUTBOX] == [OWNER]


def test_signing_out_and_asking_again_still_waits(site):
    ask(site, OWNER)
    site.post("/login/token", data={"token": token_from_latest_email()})
    assert site.get("/customer").status_code == 200
    site.post("/logout")
    assert ask(site, OWNER).status_code == 429 and len(app.EMAIL_OUTBOX) == 1


def test_a_link_that_could_not_be_sent_does_not_use_up_the_ten_minutes(site, monkeypatch):
    working = app.deliver_transactional_email

    def broken(*_args, **_kwargs):
        raise RuntimeError("mail service refused")

    monkeypatch.setattr(app, "deliver_transactional_email", broken)
    assert ask(site, OWNER).status_code == 200 and app.EMAIL_OUTBOX == []
    monkeypatch.setattr(app, "deliver_transactional_email", working)
    assert ask(site, OWNER).status_code == 200 and len(app.EMAIL_OUTBOX) == 1
    assert ask(site, OWNER).status_code == 429 and len(app.EMAIL_OUTBOX) == 1


def test_asking_too_soon_many_times_does_not_lock_the_address_for_longer(site, monkeypatch):
    ask(site, OWNER)
    for _click in range(30):                                                # More than any other sign-in limit allows.
        refused = ask(site, OWNER)
        assert refused.status_code == 429 and "A sign-in link was already requested." in notice(refused)
    later(monkeypatch, app.SIGN_IN_LINK_SECONDS)
    assert ask(site, OWNER).status_code == 200 and len(app.EMAIL_OUTBOX) == 2


def test_an_empty_form_sends_nothing_and_counts_nothing(site):
    assert ask(site, "").status_code == 200 and ask(site, "   ").status_code == 200
    assert app.EMAIL_OUTBOX == []
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM auth_rate_limits WHERE scope = 'sign_in_link'").fetchone()["n"] == 0
