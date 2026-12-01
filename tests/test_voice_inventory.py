"""Voice home inventory: switch, session tokens, saving confirmed items, browser permissions."""
import base64
import hashlib
import hmac
import json

import app
from test_app import authorize_account, configure_tmp_paths, customer_sign_in

SECRET = "voice-shared-secret-0123456789abcdefghij"


def enable_voice(monkeypatch, allowed=""):
    monkeypatch.setenv("POWER_VOICE_ENABLED", "true")
    monkeypatch.setenv("POWER_VOICE_URL", "wss://voice.homeenergywatch.com/voice")
    monkeypatch.setenv("POWER_VOICE_SHARED_SECRET", SECRET)
    monkeypatch.setenv("POWER_VOICE_ALLOWED_EMAILS", allowed)


def signed_in_client(tmp_path, monkeypatch, email="owner@example.com"):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-v", email=email)
    client = app.web_app.test_client()
    customer_sign_in(client, email)
    return client


def csrf(client):
    with client.session_transaction() as flask_session:
        flask_session.setdefault("_csrf_token", "voice-csrf")
        return flask_session["_csrf_token"]


def test_voice_is_off_by_default_and_hidden(tmp_path, monkeypatch):
    client = signed_in_client(tmp_path, monkeypatch)
    page = client.get("/customer/inventory", query_string={"account_number": "acct-v"})
    assert b"voice-inventory" not in page.data
    assert "microphone=()" in page.headers["Permissions-Policy"]
    response = client.post("/api/voice/session", json={"account_number": "acct-v"}, headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 404


def test_voice_needs_a_secure_url_and_strong_secret(monkeypatch):
    enable_voice(monkeypatch)
    assert app.voice_inventory_settings()["enabled"]
    monkeypatch.setenv("POWER_VOICE_SHARED_SECRET", "short")
    assert not app.voice_inventory_settings()["enabled"]
    enable_voice(monkeypatch)
    monkeypatch.setenv("POWER_VOICE_URL", "http://voice.example.com/voice")
    assert not app.voice_inventory_settings()["enabled"]


def test_allow_list_limits_who_sees_voice(tmp_path, monkeypatch):
    enable_voice(monkeypatch, allowed="shawn@example.com")
    client = signed_in_client(tmp_path, monkeypatch)
    page = client.get("/customer/inventory", query_string={"account_number": "acct-v"})
    assert b"voice-inventory" not in page.data
    assert client.post("/api/voice/session", json={"account_number": "acct-v"}, headers={"X-CSRF-Token": csrf(client)}).status_code == 404
    assert app.voice_inventory_available_for("Shawn@Example.com")


def test_session_token_is_signed_for_one_account(tmp_path, monkeypatch):
    enable_voice(monkeypatch)
    client = signed_in_client(tmp_path, monkeypatch)
    app.add_load_item("acct-v", "Refrigerator", 1, 150, True)
    page = client.get("/customer/inventory", query_string={"account_number": "acct-v"})
    assert b'id="voice-inventory"' in page.data
    assert "microphone=(self)" in page.headers["Permissions-Policy"]
    assert "connect-src 'self' wss://voice.homeenergywatch.com;" in page.headers["Content-Security-Policy"]
    other = client.get("/customer/history", query_string={"account_number": "acct-v"})
    assert "microphone=()" in other.headers["Permissions-Policy"]
    assert "wss://" not in other.headers["Content-Security-Policy"]

    response = client.post("/api/voice/session", json={"account_number": "acct-v"}, headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["url"] == "wss://voice.homeenergywatch.com/voice"
    assert "Refrigerator" in payload["appliances"] and len(payload["appliances"]) == len(app.COMMON_LOAD_CATALOG)
    assert payload["inventory"] == [{"label": "Refrigerator", "quantity": 1, "watts_each": 150.0, "always_on": True}]
    body, signature = payload["token"].split(".")
    assert hmac.compare_digest(signature, hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest())
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    assert claims["acct"] == "acct-v" and claims["exp"] - claims["iat"] == app.VOICE_TOKEN_SECONDS
    assert claims["sub"].startswith("customer:")

    denied = client.post("/api/voice/session", json={"account_number": "someone-else"}, headers={"X-CSRF-Token": csrf(client)})
    assert denied.status_code == 403


def test_confirmed_items_are_validated_then_saved(tmp_path, monkeypatch):
    client = signed_in_client(tmp_path, monkeypatch)
    token = csrf(client)
    good = {"label": "Freezer", "quantity": 1, "watts_each": 100, "always_on": True, "notes": "Garage"}
    for bad, message in (
        ({**good, "watts_each": "lots"}, "Enter a number for the wattage"),
        ({**good, "watts_each": float("nan")}, "Enter a number for the wattage"),
        ({**good, "quantity": 2.5}, "whole number for the quantity"),
        ({**good, "always_on": "yes"}, "Choose yes or no"),
        ({**good, "label": ""}, "load name"),
        ({**good, "label": "Pizza oven of dreams"}, "not on the household appliance list"),
    ):
        response = client.post("/api/load-items/confirm", data=json.dumps({"account_number": "acct-v", "items": [good, bad]}),
                               content_type="application/json", headers={"X-CSRF-Token": token})
        assert response.status_code == 400, bad
        assert message in response.get_json()["error"], (bad, response.get_json())
    assert app.list_load_items("acct-v") == []

    response = client.post("/api/load-items/confirm", json={"account_number": "acct-v", "items": [good], "source": "voice"},
                           headers={"X-CSRF-Token": token})
    assert response.status_code == 200 and response.get_json()["saved"] == 1
    saved = app.list_load_items("acct-v")
    assert [(i["label"], i["quantity"], i["watts_each"], bool(i["include_when_off"])) for i in saved] == [("Freezer", 1, 100.0, True)]


def test_appliance_list_is_shared_and_matches_common_wording():
    assert app.match_appliance("an old second fridge")["label"] == "Refrigerator"
    assert app.match_appliance("hot water heater")["label"] == "Electric water heater"
    assert app.match_appliance("tankless water heater")["label"] == "Electric tankless water heater"
    assert app.match_appliance("what's the weather") is None
    labels = [item["label"] for item in app.COMMON_LOAD_CATALOG]
    assert len(labels) == len(set(labels)) and "Refrigerator" in labels
