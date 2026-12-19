"""Team members and commission reviewers must use an authenticator app. Customers are not asked for one."""
import re
from pathlib import Path

import pyotp
import pytest
from lxml import html as lxml_html

import app
from test_access_control import COMMISSION_EMAIL
from test_app import configure_tmp_paths, email_token_sign_in

STAFF = "commission@example.gov"
OWNER = "owner@example.com"


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A server that requires the authenticator, as every real one does."""
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.delenv("POWER_STAFF_MFA_REQUIRED")
    app.web_app.config["TESTING"] = True
    app.create_first_staff_user(STAFF, "Commissioner One", "test-password-123")
    app.create_customer_user(OWNER, "Home Owner", "customer-password-123")
    return app.web_app.test_client()


def set_up_authenticator(client):
    """Go through setup on the Sign-in security page the way a person does. Returns the app's secret."""
    assert client.post("/staff/security/mfa/start").status_code == 302
    page = client.get("/staff/security").get_data(as_text=True)
    secret = re.search(r'<code class="mfa-secret">([A-Z2-7 ]+)</code>', page).group(1).replace(" ", "")
    done = client.post("/staff/security/mfa/confirm", data={"code": pyotp.TOTP(secret).now()})
    assert done.status_code == 200 and b"Recovery" in done.data
    return secret


def test_it_is_required_unless_a_copy_that_is_not_production_switches_it_off(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    for environment in ("production", "staging", "development", "test"):
        monkeypatch.setenv("POWER_ENV", environment)
        monkeypatch.delenv("POWER_STAFF_MFA_REQUIRED", raising=False)
        assert app.staff_mfa_required() is True, environment
        for setting in ("true", "1", "yes", ""):
            monkeypatch.setenv("POWER_STAFF_MFA_REQUIRED", setting)
            assert app.staff_mfa_required() is True, (environment, setting)
        for setting in ("false", "0", "no", "off", " FALSE "):
            monkeypatch.setenv("POWER_STAFF_MFA_REQUIRED", setting)
            # Production cannot switch it off.
            assert app.staff_mfa_required() is (environment == "production"), (environment, setting)


def test_the_production_files_ask_for_it():
    compose = (Path(app.__file__).parent / "deploy/ec2/docker-compose.prod.yml").read_text()
    example = (Path(app.__file__).parent / "deploy/ec2/.env.production.example").read_text()
    assert "POWER_STAFF_MFA_REQUIRED: ${POWER_STAFF_MFA_REQUIRED:-true}" in compose
    assert "POWER_STAFF_MFA_REQUIRED=true" in example and "POWER_STAFF_MFA_REQUIRED=false" not in example


def test_a_team_member_without_one_can_do_nothing_but_set_it_up(site):
    assert email_token_sign_in(site, STAFF).status_code == 302
    for path in ("/", "/admin", "/admin/team", "/admin/billing", "/admin/partners", "/audit", "/audit/export.csv", "/commission-review", "/staff/utilities", "/customer"):
        sent = site.get(path)
        assert sent.status_code == 302 and sent.headers["Location"].endswith("/staff/security"), path
    refused = site.get("/api/files")
    assert refused.status_code == 403 and refused.get_json() == {"error": "Set up authenticator protection to continue."}
    assert site.post("/staff/security/passkeys/start", data={"nickname": "Laptop"}).status_code in (302, 403)
    page = site.get("/staff/security")
    assert page.status_code == 200 and b"Set up an authenticator before opening anything else." in page.data
    assert b"Home Energy Watch requires one for every team member and commission reviewer." in page.data
    # A passkey cannot be added ahead of the authenticator, so the form is not offered yet.
    assert b"data-passkey-enroll" not in page.data and b"Set up the authenticator first." in page.data

    set_up_authenticator(site)
    assert site.get("/").status_code == 200
    assert b"data-passkey-enroll" in site.get("/staff/security").data
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT mfa_enabled_at FROM staff_users WHERE email = ?", (STAFF,)).fetchone()["mfa_enabled_at"]


def test_after_setup_the_emailed_link_alone_does_not_sign_in(site, monkeypatch):
    email_token_sign_in(site, STAFF)
    secret = set_up_authenticator(site)
    site.post("/logout")

    answer = email_token_sign_in(site, STAFF)
    assert answer.status_code == 302 and answer.headers["Location"].endswith("/staff/mfa/challenge")
    # The link was right, and nothing is open yet.
    held = site.get("/")
    assert held.status_code == 302 and "/login" in held.headers["Location"]

    answer = email_token_sign_in(site, STAFF)
    wrong = "000000" if pyotp.TOTP(secret).now() != "000000" else "111111"
    assert site.post("/staff/mfa/challenge", data={"code": wrong}).status_code == 400
    still_held = site.get("/")
    assert still_held.status_code == 302 and "/login" in still_held.headers["Location"]

    # The code used at setup cannot be used again, so wait for the next one as a person would.
    real = app.time.time
    monkeypatch.setattr(app.time, "time", lambda: real() + 30)
    right = site.post("/staff/mfa/challenge", data={"code": pyotp.TOTP(secret).at(real() + 30)})
    assert right.status_code == 302 and right.headers["Location"].endswith("/")
    assert site.get("/").status_code == 200


def test_it_cannot_be_turned_off(site):
    email_token_sign_in(site, STAFF)
    secret = set_up_authenticator(site)
    page = site.get("/staff/security").get_data(as_text=True)
    assert "Turn off authenticator" not in page
    assert "Signing in with an emailed link also asks for a code from your authenticator app." in page
    site.post("/staff/security/mfa/disable", data={"password": "test-password-123", "code": pyotp.TOTP(secret).now()})
    with app.get_db_connection() as conn:
        assert conn.execute("SELECT mfa_enabled_at FROM staff_users WHERE email = ?", (STAFF,)).fetchone()["mfa_enabled_at"]


def test_a_commission_reviewer_sets_one_up_at_their_first_sign_in(site):
    answer = email_token_sign_in(site, COMMISSION_EMAIL)
    assert answer.status_code == 302
    with app.get_db_connection() as conn:
        reviewer = conn.execute("SELECT id, mfa_enabled_at FROM staff_users WHERE email = ?", (COMMISSION_EMAIL,)).fetchone()
    assert reviewer is not None and not reviewer["mfa_enabled_at"]
    sent = site.get("/")
    assert sent.status_code == 302 and sent.headers["Location"].endswith("/staff/security")
    assert site.get("/staff/security").status_code == 200

    set_up_authenticator(site)
    assert site.get("/").status_code == 200
    site.post("/logout")
    # From now on their emailed link stops at the authenticator step.
    assert email_token_sign_in(site, COMMISSION_EMAIL).headers["Location"].endswith("/staff/mfa/challenge")


def test_customers_are_not_asked_for_one(site):
    answer = email_token_sign_in(site, OWNER)
    assert answer.status_code == 302 and "/staff" not in answer.headers["Location"]
    assert site.get("/customer").status_code == 200


# ---------------------------------------------------------------------------------------------
# Replacing recovery codes: optional, and clear about what to type.
# ---------------------------------------------------------------------------------------------


def later(monkeypatch, seconds):
    real = app.time.time
    monkeypatch.setattr(app.time, "time", lambda: real() + seconds)
    return real() + seconds


def first_codes(client):
    """Set up the authenticator and return (secret, the recovery codes shown once)."""
    assert client.post("/staff/security/mfa/start").status_code == 302
    page = client.get("/staff/security").get_data(as_text=True)
    secret = re.search(r'<code class="mfa-secret">([A-Z2-7 ]+)</code>', page).group(1).replace(" ", "")
    done = client.post("/staff/security/mfa/confirm", data={"code": pyotp.TOTP(secret).now()})
    return secret, [code.text_content() for code in lxml_html.fromstring(done.data).xpath('//*[@class="recovery-code-grid"]/code')]


def test_the_replacement_form_says_it_is_optional_and_what_to_type(site):
    email_token_sign_in(site, STAFF)
    first_codes(site)
    document = lxml_html.fromstring(site.get("/staff/security").data)
    text = re.sub(r"\s+", " ", document.xpath("string(//main)"))

    count = document.xpath('//*[@class="metric-line"][span="Recovery codes remaining"]/strong')
    assert len(count) == 1 and int(count[0].text_content()) == app.MFA_RECOVERY_CODE_COUNT
    assert "These backup codes let you sign in if you cannot use your authenticator app. Each code works once." in text

    form = document.xpath('//form[contains(@action, "/staff/security/mfa/recovery-codes")]')[0]
    assert form.xpath("string(h3)") == "Replace your recovery codes"
    words = re.sub(r"\s+", " ", form.text_content())
    assert "Only use this form if you want a new set of recovery codes. If you already saved your codes, you do not need to do anything here." in words
    field = form.xpath('.//input[@name="code"]')[0]
    assert field.getparent().xpath("string(span)") == "Code to confirm it\'s you"
    # The help and the warning sit beside the field, stay there while typing, and are read out with it.
    described = [document.get_element_by_id(name) for name in field.get("aria-describedby").split()]
    assert [re.sub(r"\s+", " ", note.text_content()).strip() for note in described] == [
        "Enter the current six-digit code from your authenticator app, or one unused recovery code from the set you saved earlier.",
        "Replacing your codes immediately stops all your old recovery codes from working. Save the new set somewhere secure.",
    ]
    assert all(note.getparent() is form for note in described) and field.get("placeholder") is None
    assert form.xpath("string(.//button)") == "Replace recovery codes"
    # What the field accepts and how the form is sent are as before.
    assert (field.get("required"), field.get("maxlength"), field.get("autocomplete")) == ("", "32", "one-time-code")
    assert form.get("method") == "post" and form.xpath('.//input[@name="_csrf_token"]')
    for gone in ("Unused recovery codes", "Create new recovery codes", "Authenticator or recovery code"):
        assert gone not in text, gone                          # The one other use of that label is on the turn-off form, hidden here.


@pytest.mark.parametrize("confirm_with", ["authenticator", "recovery"])
def test_either_kind_of_code_replaces_the_set_and_the_old_ones_stop_working(site, monkeypatch, confirm_with):
    email_token_sign_in(site, STAFF)
    secret, old = first_codes(site)
    assert len(old) == app.MFA_RECOVERY_CODE_COUNT
    moment = later(monkeypatch, 30)                              # A fresh authenticator code, as a person would have.
    typed = pyotp.TOTP(secret).at(moment) if confirm_with == "authenticator" else old[0]

    answer = site.post("/staff/security/mfa/recovery-codes", data={"code": typed})
    assert answer.status_code == 200
    document = lxml_html.fromstring(answer.data)
    new = [code.text_content() for code in document.xpath('//*[@class="recovery-code-grid"]/code')]
    words = re.sub(r"\s+", " ", document.xpath("string(//main)"))
    assert "Save your new recovery codes." in words and "These replace your old codes, which no longer work." in words
    assert "This is the only time the full codes are shown." in words
    assert len(new) == app.MFA_RECOVERY_CODE_COUNT and not set(new) & set(old)

    with app.get_db_connection() as conn:
        staff_id = int(conn.execute("SELECT id FROM staff_users WHERE email = ?", (STAFF,)).fetchone()["id"])
    assert app.count_staff_mfa_recovery_codes(staff_id) == app.MFA_RECOVERY_CODE_COUNT
    assert all(app.verify_staff_mfa_code(staff_id, code) is None for code in old[1:3])           # Old codes are dead.
    assert app.verify_staff_mfa_code(staff_id, new[0]) == "recovery_code"                        # New ones work.


def test_a_wrong_code_replaces_nothing(site):
    email_token_sign_in(site, STAFF)
    _secret, old = first_codes(site)
    answer = site.post("/staff/security/mfa/recovery-codes", data={"code": "not-a-code"})
    assert answer.status_code == 302 and answer.headers["Location"].endswith("/staff/security")
    with app.get_db_connection() as conn:
        staff_id = int(conn.execute("SELECT id FROM staff_users WHERE email = ?", (STAFF,)).fetchone()["id"])
    assert app.verify_staff_mfa_code(staff_id, old[1]) == "recovery_code"


def test_first_setup_still_says_keep_these_codes(site):
    email_token_sign_in(site, STAFF)
    assert site.post("/staff/security/mfa/start").status_code == 302
    page = site.get("/staff/security").get_data(as_text=True)
    secret = re.search(r'<code class="mfa-secret">([A-Z2-7 ]+)</code>', page).group(1).replace(" ", "")
    done = site.post("/staff/security/mfa/confirm", data={"code": pyotp.TOTP(secret).now()}).get_data(as_text=True)
    assert "Keep these recovery codes." in done and "Save your new recovery codes." not in done
