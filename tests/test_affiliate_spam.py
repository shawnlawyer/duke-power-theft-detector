"""Affiliate applications: bots are screened out quietly, and admins can reject the spam that gets through."""
import time

import pytest

import app
from test_app import bootstrap_staff, configure_tmp_paths, sign_in

MARKETING = "https://homeenergywatch.com"
APP = "http://localhost"


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    yield tmp_path


def stamp(seconds_ago=30):
    return app.affiliate_form_serializer().dumps({"shown": int(time.time()) - seconds_ago})


def apply(client, **fields):
    data = {"name": "Real Person", "email": "real@example.com", "note": "My neighborhood newsletter", "form_stamp": stamp(), "website": ""}
    data.update(fields)
    return client.post("/affiliate/apply", base_url=MARKETING, data=data)


def applications():
    return {item["email"]: item for item in app.list_affiliate_accounts()}


def test_a_person_filling_in_the_form_is_saved(env):
    client = app.web_app.test_client()
    page = client.get("/affiliate", base_url=MARKETING).get_data(as_text=True)
    assert 'name="form_stamp"' in page and 'name="website"' in page

    response = apply(client)

    assert response.status_code == 302
    assert applications()["real@example.com"]["status"] == "pending"


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"website": "http://spam.example"}, "honeypot"),
        ({"form_stamp": ""}, "missing stamp"),
        ({"form_stamp": "forged.value.here"}, "forged stamp"),
        ({"form_stamp": stamp(seconds_ago=0)}, "submitted the instant the page loaded"),
        ({"form_stamp": stamp(seconds_ago=2 * 24 * 60 * 60)}, "stamp older than a day"),
        ({"name": "Buy pills https://spam.example"}, "link in name"),
        ({"name": "bot@spam.example"}, "email in name"),
        ({"note": "http://a.example http://b.example http://c.example"}, "many links"),
    ],
)
def test_bot_submissions_look_accepted_but_are_not_saved(env, fields, reason):
    client = app.web_app.test_client()

    response = apply(client, email="bot@example.com", **fields)

    assert response.status_code == 302, reason
    assert "bot@example.com" not in applications(), reason
    thanks = client.get("/affiliate", base_url=MARKETING)
    assert b"Thanks for applying." in thanks.data, reason


def test_one_network_cannot_flood_applications(env):
    client = app.web_app.test_client()
    for number in range(app.AFFILIATE_APPLY_LIMIT_PER_HOUR):
        apply(client, email=f"person{number}@example.com")

    blocked = apply(client, email="one-too-many@example.com")

    assert blocked.status_code == 302
    assert "one-too-many@example.com" not in applications()
    assert len(applications()) == app.AFFILIATE_APPLY_LIMIT_PER_HOUR
    assert b"several applications from your network" in client.get("/affiliate", base_url=MARKETING).data


def test_same_email_does_not_create_duplicate_pending_applications(env):
    client = app.web_app.test_client()
    apply(client)
    apply(client, name="Real Person Again")

    assert [item["email"] for item in app.list_affiliate_accounts()].count("real@example.com") == 1


def test_admin_can_reject_selected_or_all_pending_without_deleting(env):
    for number in range(4):
        app.create_affiliate_account(f"Spam {number}", f"spam{number}@example.com", f"spam-{number}", "10", status="pending")
    keep = app.create_affiliate_account("Good Partner", "good@example.com", "good-partner", "10", status="active")
    ids = {item["email"]: item["id"] for item in app.list_affiliate_accounts()}
    admin = app.web_app.test_client()
    sign_in(admin)

    page = admin.get("/admin/partners", base_url=APP).get_data(as_text=True)
    assert "Waiting for approval (4)" in page and "Reject all 4 waiting" in page

    selected = admin.post("/admin/affiliates/reject", base_url=APP, data={"affiliate_id": [ids["spam0@example.com"], ids["spam1@example.com"]]}, follow_redirects=True)
    assert b"Rejected 2 applications." in selected.data
    assert b"Waiting for approval (2)" in selected.data

    everything = admin.post("/admin/affiliates/reject", base_url=APP, data={"scope": "all_pending"}, follow_redirects=True)
    assert b"Rejected 2 applications." in everything.data
    assert b"Waiting for approval" not in everything.data
    assert b"Rejected applications (4)" in everything.data

    statuses = {item["email"]: item["status"] for item in app.list_affiliate_accounts()}
    assert statuses == {**{f"spam{n}@example.com": "rejected" for n in range(4)}, "good@example.com": "active"}
    assert keep["status"] == "active"
    # A rejected application cannot be approved by accident later.
    late = admin.post(f"/admin/affiliates/{ids['spam0@example.com']}/approve", base_url=APP, follow_redirects=True)
    assert b"Only a pending application can be approved." in late.data

    # A mistaken rejection can be undone.
    restored = admin.post(f"/admin/affiliates/{ids['spam0@example.com']}/restore", base_url=APP, follow_redirects=True)
    assert b"Moved back to Waiting for approval." in restored.data
    assert b"Waiting for approval (1)" in restored.data


def test_only_admins_can_reject(env):
    bootstrap_staff()
    affiliate = app.create_affiliate_account("Someone", "someone@example.com", "someone", "10", status="pending")
    outsider = app.web_app.test_client()

    response = outsider.post("/admin/affiliates/reject", base_url=APP, data={"scope": "all_pending"})

    assert response.status_code == 302 and "/login" in response.headers["Location"]
    assert applications()["someone@example.com"]["status"] == "pending"
    assert affiliate["id"]
