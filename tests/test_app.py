from urllib.parse import unquote
import base64
import csv
import logging
import json
import os
import re
import time
import zipfile
from html import unescape
from io import BytesIO, StringIO
from datetime import date as ddate, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import app
import pandas as pd
import pyotp
import pytest
from lxml import html as lxml_html
from cryptography.hazmat.primitives.asymmetric import ec
from fido2.cose import ES256


FIXTURE = Path(__file__).parent / "fixtures" / "sample_interval.xml"
DUKE_FIXTURE = Path(__file__).parent / "fixtures" / "duke_interval_block.xml"
CSV_FIXTURE = Path(__file__).parent / "fixtures" / "utility_interval.csv"


def finish_import(client, response):
    """Carry an upload through its stages the way the page does, and return the page once it has finished."""
    assert response.status_code == 302, response.status_code
    public_id = response.headers["Location"].split("/imports/")[1].split("?")[0]
    for _step in range(500):
        state = client.post(f"/imports/{public_id}/advance", headers={"Accept": "application/json"}).get_json()
        if state["done"]:
            break
    return client.get(f"/imports/{public_id}", follow_redirects=True)


def configure_tmp_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "INPUT_DIR", tmp_path / "input")
    monkeypatch.setattr(app, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(app, "DB_PATH", tmp_path / "output" / "power-history.db")
    monkeypatch.setattr(app, "DATABASE_URL", "")
    monkeypatch.delenv("POWER_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POWER_ENV", "test")
    monkeypatch.setenv("POWER_APP_SECRET", "home-energy-watch-test-secret-0001")
    monkeypatch.setenv("POWER_AUDIT_SIGNING_KEY", "home-energy-watch-test-audit-key-0001")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    monkeypatch.setenv("POWER_MARKETING_BASE_URL", "https://homeenergywatch.com")
    monkeypatch.setenv("POWER_STAFF_MFA_REQUIRED", "false")
    monkeypatch.setenv("POWER_LOG_LEVEL", "INFO")
    monkeypatch.setenv("POWER_LOG_FORMAT", "json")
    monkeypatch.delenv("POWER_DATA_DELETION_ENABLED", raising=False)
    monkeypatch.delenv("POWER_DATA_DELETION_POLICY_VERSION", raising=False)
    monkeypatch.delenv("POWER_BILLING_ENABLED", raising=False)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_HOME", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_HOME_MONTHLY", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_REVIEW", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_AGENCY", raising=False)
    monkeypatch.setenv(
        "POWER_DATA_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(b"home-energy-watch-test-key-0001!").decode("ascii"),
    )
    app.web_app.config["CSRF_ENFORCE_TESTS"] = False
    app.SCHEMA_READY_TARGETS.clear()
    app.ensure_data_dirs()


def stub_utility_lookup(monkeypatch, company="Duke Energy Progress, LLC"):
    monkeypatch.setattr(
        app,
        "lookup_energy_company_by_zip",
        lambda zip_code, address=None: {
            "energy_company": company,
            "eia_utility_id": "3046",
            "zip_code": str(zip_code)[:5],
            "match_address": address or "North Carolina",
            "match_basis": "service address" if address else "ZIP code",
        },
    )


def bootstrap_staff():
    if app.count_staff_users() == 0:
        app.create_first_staff_user("commission@example.gov", "Commissioner One", "test-password-123")


def email_token_sign_in(client, email):
    previous_backend = os.environ.get("POWER_EMAIL_BACKEND")
    os.environ["POWER_EMAIL_BACKEND"] = "memory"
    try:
        app.EMAIL_OUTBOX.clear()
        # Tests sign the same person in many times in a row; the ten-minute wait between
        # links has its own tests (tests/test_sign_in_link_limit.py).
        app.release_rate_limit("sign_in_link", str(email).strip().lower())
        client.post("/login", data={"email": email}, follow_redirects=False)
        token = token_from_latest_email()
        confirm_page = client.get("/login/token", query_string={"token": token}, follow_redirects=False)
        assert confirm_page.status_code == 200
        response = client.post("/login/token", data={"token": token}, follow_redirects=False)
        app.EMAIL_OUTBOX.clear()
        return response
    finally:
        if previous_backend is None:
            os.environ.pop("POWER_EMAIL_BACKEND", None)
        else:
            os.environ["POWER_EMAIL_BACKEND"] = previous_backend


def sign_in(client):
    bootstrap_staff()
    return email_token_sign_in(client, "commission@example.gov")


def customer_sign_in(client, email="owner@example.com", password="customer-password-123"):
    return email_token_sign_in(client, email)


def authorize_account(account_number, email=None):
    normalized_account = app.normalize_account_number(account_number)
    safe_account = re.sub(r"[^a-z0-9]+", "-", normalized_account.lower()).strip("-") or "account"
    customer_email = email or f"{safe_account}@example.com"
    customer = app.get_customer_user_by_email(customer_email)
    if customer is None:
        customer = app.create_customer_user(
            customer_email,
            f"Owner {normalized_account}",
            "customer-password-123",
        )
    if app.find_account(normalized_account) is None:
        app.save_account_profile(normalized_account, display_name=f"Account {normalized_account}")
    app.add_account_access_email(
        normalized_account,
        customer_email,
        full_name=str(customer["full_name"]),
        access_level="Manager",
    )
    app.grant_account_data_authorization(normalized_account, int(customer["id"]))
    return app.find_account(normalized_account)


def make_summary(rows):
    frame = pd.DataFrame(rows)
    frame["date"] = frame["date"].map(ddate.fromisoformat)
    return frame.set_index("date")


def comparison_csv(values):
    rows = ["interval_start,interval_end,usage_kwh"]
    for start, end, usage_kwh in values:
        rows.append(f"{start},{end},{usage_kwh}")
    return ("\n".join(rows) + "\n").encode()


def token_from_latest_email():
    assert app.EMAIL_OUTBOX
    match = re.search(r"[?&]token=([A-Za-z0-9_-]+)", app.EMAIL_OUTBOX[-1]["text_body"])
    assert match is not None
    return match.group(1)


def enroll_staff_mfa(staff_user_id):
    enrollment = app.begin_staff_mfa_enrollment(int(staff_user_id))
    result = app.confirm_staff_mfa_enrollment(
        int(staff_user_id),
        pyotp.TOTP(enrollment["secret"]).now(),
    )
    return enrollment, result


def test_analyze_interval_file_flags_expected_day(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    summary, baseline, report_path = app.analyze_interval_file(FIXTURE)

    assert round(baseline, 2) == 0.95
    assert bool(summary.loc[summary.index[0], "suspicious"]) is True
    assert bool(summary.loc[summary.index[1], "suspicious"]) is False
    assert report_path.exists()


def test_analyze_interval_file_writes_ranked_json_report(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    _, _, report_path = app.analyze_interval_file(FIXTURE)
    json_path = report_path.with_suffix(".json")
    payload = json.loads(json_path.read_text())

    assert json_path.exists()
    assert payload["input_file"] == FIXTURE.name
    assert payload["report_file"] == report_path.name
    assert [item["label"] for item in payload["report_files"]] == ["CSV", "JSON"]
    assert payload["ranked_suspicious_days"][0]["date"] == "2024-01-01"
    assert payload["ranked_suspicious_days"][0]["severity_rank"] == 1
    assert payload["ranked_suspicious_days"][0]["alert_count"] >= 1
    assert report_path.name in app.list_report_files()
    assert json_path.name in app.list_report_files()


def test_analyze_interval_file_writes_weather_context_to_artifacts(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    def fake_load_day_weather(account_number, weather_date, tz_name):
        assert account_number == "acct-1"
        assert weather_date == "2024-01-01"
        assert tz_name == "America/New_York"
        return {
            "available": True,
            "location_name": "Charlotte, North Carolina, United States",
            "summary": {
                "high_temp_f": 96.4,
                "low_temp_f": 77.2,
                "high_apparent_f": 103.1,
                "precipitation_in": 0.02,
                "max_wind_mph": 12.5,
                "conditions": "Clear",
            },
            "hourly": [],
        }

    monkeypatch.setattr(app, "load_day_weather", fake_load_day_weather)

    _, _, report_path = app.analyze_interval_file(
        FIXTURE,
        output_path=tmp_path / "output" / "weather-report.csv",
        account_number="acct-1",
    )
    payload = json.loads(report_path.with_suffix(".json").read_text())
    csv_rows = pd.read_csv(report_path)

    flagged_day = payload["ranked_suspicious_days"][0]
    assert flagged_day["weather_context"]["available"] is True
    assert flagged_day["weather_context"]["signals"] == ["unusual_heat"]
    assert flagged_day["weather_context"]["effect"] == "plausible_explanation"
    assert "hot weather" in flagged_day["weather_context"]["summary"].lower()

    csv_row = csv_rows[csv_rows["date"] == "2024-01-01"].iloc[0]
    assert csv_row["weather_signals"] == "unusual_heat"
    assert "hot weather" in csv_row["weather_context"].lower()
    assert csv_row["weather_high_temp_f"] == 96.4


def test_compute_alert_events_finds_midnight_spike():
    frame = app.parse_duke_xml(FIXTURE)
    events = app.compute_alert_events(frame, min_kw=1.0, alert_multiplier=1.5, jump_kw=0.5)

    assert events
    assert events[0]["date"] == "2024-01-01"
    assert events[0]["timestamp_label"].startswith("January 1st, 2024 at ")
    assert any(event["previous_timestamp_label"] for event in events)
    assert any(event["previous_kw"] is not None for event in events)
    assert events[0]["expected_kw"] is not None
    assert events[0]["excess_kw"] >= 0
    assert "midnight" in events[0]["reasons"] or "overnight" in events[0]["reasons"]


def test_build_spike_intervals_keeps_all_spikes_sorted_by_jump():
    intervals = app.build_spike_intervals(
        [
            {
                "timestamp": "2024-01-01T02:15:00",
                "timestamp_label": "January 1st, 2024 at 2:15 a.m.",
                "previous_timestamp_full": "January 1st, 2024 at 2:00 a.m.",
                "date": "2024-01-01",
                "kw": 3.2,
                "previous_kw": 1.0,
                "delta_kw": 2.2,
                "expected_kw": 1.1,
                "excess_kw": 2.1,
                "is_spike": True,
            },
            {
                "timestamp": "2024-01-02T02:15:00",
                "timestamp_label": "Jan 02, 2024 at 2:15 a.m.",
                "previous_timestamp_full": "January 2nd, 2024 at 2:00 a.m.",
                "date": "2024-01-02",
                "kw": 5.5,
                "previous_kw": 1.0,
                "delta_kw": 4.5,
                "expected_kw": 1.1,
                "excess_kw": 4.4,
                "is_spike": True,
            },
            {
                "timestamp": "2024-01-03T02:15:00",
                "timestamp_label": "Jan 03, 2024 at 2:15 a.m.",
                "date": "2024-01-03",
                "kw": 6.0,
                "previous_kw": 4.8,
                "delta_kw": 1.2,
                "is_spike": False,
            },
        ]
    )

    assert [interval["date"] for interval in intervals] == ["2024-01-02", "2024-01-01"]
    assert intervals[0]["delta_kw"] == 4.5
    assert intervals[0]["previous_timestamp_full"] == "January 2nd, 2024 at 2:00 a.m."


def test_find_top_jumps_includes_previous_reading_time():
    frame = app.parse_duke_xml(DUKE_FIXTURE)

    jumps = app.find_top_jumps(frame, ddate(2023, 7, 10))

    assert jumps
    assert jumps[0]["previous_time"]


def test_parse_duke_interval_block_uses_block_duration_and_kwh_units():
    frame = app.parse_duke_xml(DUKE_FIXTURE)

    assert len(frame) == 3
    assert int(frame.loc[0, "duration_s"]) == 900
    assert round(float(frame.loc[0, "wh"]), 1) == 350.0
    assert round(float(frame.loc[0, "kw"]), 2) == 1.40


def test_detect_utility_feed_adapter_identifies_green_button_espi():
    detected = app.detect_utility_feed_adapter(DUKE_FIXTURE)

    assert detected["adapter_id"] == "green_button_espi"
    assert detected["display_name"] == "Green Button ESPI XML"
    assert detected["standard_label"] == "NAESB REQ.21 ESPI / Green Button"


def test_detect_utility_feed_adapter_identifies_duke_style_interval_xml():
    detected = app.detect_utility_feed_adapter(FIXTURE)

    assert detected["adapter_id"] == "duke_style_interval_xml"
    assert detected["display_name"] == "Interval XML"
    assert detected["format_label"] == "IntervalBlock / IntervalReading XML"


def test_detect_utility_feed_adapter_identifies_interval_csv():
    detected = app.detect_utility_feed_adapter(CSV_FIXTURE)

    assert detected["adapter_id"] == "utility_interval_csv"
    assert detected["display_name"] == "Utility interval CSV"
    assert detected["format_label"] == "Timestamped interval CSV"


def test_parse_interval_csv_uses_kwh_values_and_end_timestamps():
    parsed = app.parse_interval_file(CSV_FIXTURE)
    frame = parsed.frame

    assert parsed.adapter.adapter_id == "utility_interval_csv"
    assert len(frame) == 3
    assert int(frame.loc[0, "duration_s"]) == 900
    assert round(float(frame.loc[0, "wh"]), 1) == 350.0
    assert round(float(frame.loc[0, "kw"]), 2) == 1.40


def test_supported_utility_adapter_registry_lists_current_formats():
    supported = app.list_supported_utility_adapters()
    adapter_ids = {item["adapter_id"] for item in supported}

    assert adapter_ids == {"green_button_espi", "duke_style_interval_xml", "utility_interval_csv"}
    assert any(item["provider_label"] == "Green Button utility exports" for item in supported)
    assert all(item["status"] == "supported" for item in supported)


def test_xcel_customer_guidance_uses_download_path_without_live_connect_claim():
    guides = app.list_utility_access_guides()
    xcel = next(item for item in guides if item["id"] == "xcel_download")
    assert xcel["action_url"] == app.XCEL_MY_ACCOUNT_URL
    assert "Green Button" in xcel["summary"]
    assert "live" not in xcel["summary"].lower()
    assert xcel["secondary_url"] == "https://myenergy.xcelenergy.com/greenbutton/green-vendor"
    assert xcel["secondary_url"] == app.XCEL_GREEN_BUTTON_APPLICATION_URL
    assert xcel["secondary_label"] == "Open Xcel provider registration"
    assert "Green_Button_Program_Service_Application.pdf" not in json.dumps(xcel)


def test_xcel_logo_assets_are_public_safe_and_dimensioned(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    client = app.web_app.test_client()

    svg = client.get("/static/home-energy-watch-mark.svg")
    assert svg.status_code == 200
    assert svg.mimetype == "image/svg+xml"
    svg_text = svg.get_data(as_text=True)
    assert 'width="260"' in svg_text
    assert 'height="260"' in svg_text
    root = ET.fromstring(svg.data)
    assert {element.tag.rsplit("}", 1)[-1] for element in root.iter()} <= {"svg", "title", "desc", "rect", "text"}
    allowed_attributes = {
        "width", "height", "viewBox", "role", "aria-labelledby", "id", "fill", "x", "y",
        "font-family", "font-size", "font-weight", "letter-spacing", "text-anchor",
    }
    assert all(attribute.rsplit("}", 1)[-1] in allowed_attributes for element in root.iter() for attribute in element.attrib)
    assert all(not attribute.lower().startswith("on") for element in root.iter() for attribute in element.attrib)

    png = client.get("/static/home-energy-watch-mark.png")
    assert png.status_code == 200
    assert png.mimetype == "image/png"
    from io import BytesIO
    from PIL import Image
    assert Image.open(BytesIO(png.data)).size == (260, 260)


def test_xcel_account_panel_explains_download_and_does_not_render_oauth_button(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    authorize_account("xcel-1", "xcel-owner@example.com")
    app.save_account_profile(
        "xcel-1",
        display_name="Xcel home",
        energy_company="Xcel Energy",
    )
    client = app.web_app.test_client()
    customer_sign_in(client, "xcel-owner@example.com")
    response = client.get("/customer/get-history", query_string={"account_number": "xcel-1"})
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Start Xcel sign-in" not in client.get("/customer/utility", query_string={"account_number": "xcel-1"}).get_data(as_text=True)
    assert "Download your Xcel history" in body
    assert "Xcel's customer download is available now" in unescape(body)
    assert "Start Xcel sign-in" not in body
    assert "provider application is prepared" not in body
    assert "it has not been submitted" not in body


@pytest.mark.parametrize("provider,slug", [
    ("Duke Energy Progress, LLC", "duke"),
    ("Xcel Energy Inc.", "xcel"),
    ("Central Maine Power Company", "cmp"),
    ("  CMP  ", "cmp"),
    ("New York State Electric and Gas Corporation", "nyseg"),
    ("NYSEG", "nyseg"),
    ("Rochester Gas & Electric Corporation", "rge"),
    ("RG&E", "rge"),
    ("PSEG Long Island LLC", "pseg-long-island"),
    ("The United Illuminating Company", "united-illuminating"),
    ("San Diego Gas and Electric Company", "sdge"),
    ("SDG&E", "sdge"),
    ("SDGE", "sdge"),
    ("Southern California Edison Company", "sce"),
    ("SCE", "sce"),
    ("Pacific Gas and Electric Company", "pge"),
    ("PG&E", "pge"),
    ("Central Hudson Gas & Electric Corporation", "central-hudson"),
    ("Delmarva Power & Light Company", "delmarva"),
    ("ConEd", "coned"),
    ("Consolidated Edison Company of New York, Inc.", "coned"),
    ("Orange and Rockland Utilities, Inc.", "orange-rockland"),
    ("O&R", "orange-rockland"),
    ("ORU", "orange-rockland"),
    ("National Grid USA Service Company, Inc.", "national-grid"),
    ("National Grid", "national-grid"),
    ("Eversource Energy - Massachusetts", "eversource-ma"),
    ("Eversource MA", "eversource-ma"),
    ("Southwestern Electric Power Company", "swepco"),
    ("SWEPCO", "swepco"),
    ("Atlantic City Electric Company", "atlantic-city-electric"),
    ("Potomac Electric Power Company", "pepco"),
    ("Pepco", "pepco"),
    ("PECO Energy Company", "peco"),
    ("PECO", "peco"),
    ("Commonwealth Edison Company", "comed"),
    ("  ComEd  ", "comed"),
    ("Hawaiian Electric Company, Inc.", "hawaiian-electric"),
    ("HECO", "hawaiian-electric"),
    ("Louisville Gas and Electric Company", "lge"),
    ("LG&E", "lge"),
    ("Kentucky Utilities Company", "kentucky-utilities"),
    ("KU", "kentucky-utilities"),
    ("Old Dominion Power Company", "old-dominion-power"),
    ("ODP", "old-dominion-power"),
])
def test_download_guide_matches_only_named_provider_aliases(provider, slug):
    assert app.get_utility_download_guide(provider).slug == slug


@pytest.mark.parametrize("provider", [None, "", "PSE&G", "PSEG", "Not Duke Energy", "UI Services", "PGE", "Portland General Electric", "Southern California Gas", "Edison International", "Exelon", "Pepco Holdings", "Eversource", "Eversource Connecticut", "Eversource New Hampshire", "National Grid Gas", "Rockland Electric", "AEP Ohio"])
def test_download_guide_does_not_guess_a_different_utility(provider):
    assert app.get_utility_download_guide(provider) is None


@pytest.mark.parametrize("provider", ["Dominion Energy", "Dominion Energy Virginia", "Hawaiian Telcom", "Kauai Island Utility Cooperative", "HECO Services", "LG&E and KU Energy"])
def test_new_download_guides_do_not_guess_parent_or_unrelated_companies(provider):
    assert app.get_utility_download_guide(provider) is None


@pytest.mark.parametrize("provider", ["LG&E", "KU", "ODP"])
def test_mymeter_guides_use_customer_login_and_single_meter_download(provider):
    guide = app.get_utility_download_guide(provider)
    assert "My Account" in guide.steps[0]
    assert "Account History" in guide.steps[0]
    assert "Data, then Download" in guide.steps[1]
    assert "15-minute" in guide.steps[1]
    assert "listed interval format" in guide.steps[2]
    assert "advanced meter" in guide.note
    assert "single electric meter" in guide.note
    assert "not Dominion Energy" in guide.note
    assert "registration code" not in " ".join(guide.steps)


def test_hawaiian_guide_keeps_downloads_separate_from_vendor_registration():
    guide = app.get_utility_download_guide("HECO")
    assert "Account Overview" in guide.steps[0]
    assert "Green Button XML" in guide.steps[1]
    assert "key account manager" in guide.note
    assert "does not enable automatic updates" in guide.note


def test_download_guide_names_and_aliases_are_unambiguous():
    from utility_guides import normalize_provider_name

    assert len({guide.slug for guide in app.UTILITY_DOWNLOAD_GUIDES}) == len(app.UTILITY_DOWNLOAD_GUIDES)
    providers_by_name = {}
    for guide in app.UTILITY_DOWNLOAD_GUIDES:
        assert guide.url.startswith("https://")
        assert guide.source_url.startswith("https://")
        for name in (guide.provider, *guide.aliases):
            normalized = normalize_provider_name(name)
            assert normalized
            assert providers_by_name.setdefault(normalized, guide.slug) == guide.slug


@pytest.mark.parametrize("guide", app.UTILITY_DOWNLOAD_GUIDES, ids=lambda guide: guide.slug)
@pytest.mark.parametrize("route", ["/customer/get-history"])
def test_customer_download_guide_is_account_specific_on_utility_and_history(tmp_path, monkeypatch, guide, route):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    authorize_account("guide-account", "guide-owner@example.com")
    app.save_account_profile("guide-account", display_name="Guide account", energy_company=guide.provider)
    client = app.web_app.test_client()
    customer_sign_in(client, "guide-owner@example.com")

    response = client.get(route, query_string={"account_number": "guide-account"})
    assert response.status_code == 200
    document = lxml_html.fromstring(response.data)
    selected = document.xpath('//*[@data-selected-utility]')
    assert len(selected) == 1
    assert selected[0].get("data-selected-utility") == guide.slug
    assert guide.title in selected[0].text_content()
    assert len(selected[0].xpath('.//ol/li')) == 3
    external_link = selected[0].xpath('.//a[@target="_blank"]')[0]
    assert external_link.get("href") == guide.url
    assert {"noopener", "noreferrer"} <= set(external_link.get("rel").split())
    assert "not an automatic connection" in document.text_content()
    if guide.slug != "duke":
        assert not document.xpath('//form[contains(@action, "/utility-connection/duke/")]')
    assert selected[0].xpath('.//a[contains(@href, "/customer/history?account_number=guide-account")]')
    assert app.list_utility_connections("guide-account") == []


def test_download_guidance_changes_when_customer_switches_accounts(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    for number, provider in [("home", "NYSEG"), ("business", "PSEG Long Island")]:
        authorize_account(number, "shared@example.com")
        app.save_account_profile(number, display_name=number, energy_company=provider)
    client = app.web_app.test_client()
    customer_sign_in(client, "shared@example.com")
    for number, slug in [("home", "nyseg"), ("business", "pseg-long-island"), ("home", "nyseg")]:
        response = client.get("/customer/get-history", query_string={"account_number": number})
        document = lxml_html.fromstring(response.data)
        assert document.xpath('//*[@data-selected-utility]/@data-selected-utility') == [slug]


def test_unknown_utility_has_guidance_directory_without_incorrect_primary(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    authorize_account("unknown", "unknown@example.com")
    app.save_account_profile("unknown", energy_company="PSE&G")
    client = app.web_app.test_client()
    customer_sign_in(client, "unknown@example.com")
    response = client.get("/customer/get-history", query_string={"account_number": "unknown"})
    document = lxml_html.fromstring(response.data)
    assert not document.xpath('//*[@data-selected-utility]')
    assert len(document.xpath('//nav[contains(@class, "guide-index")]//a')) == len(app.UTILITY_DOWNLOAD_GUIDES)
    assert not document.xpath('//select[@name="guide"]')
    picked = client.get("/customer/get-history", query_string={"account_number": "unknown", "guide": "pge"})
    assert lxml_html.fromstring(picked.data).xpath('//*[@data-selected-utility]/@data-selected-utility') == ["pge"]
    assert document.xpath('//a[contains(@href, "/customer/utility-account?account_number=unknown")]')


@pytest.mark.parametrize("route", ["/get-history"])
def test_staff_download_guidance_uses_staff_account_routes(tmp_path, monkeypatch, route):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    authorize_account("cmp-staff")
    app.save_account_profile("cmp-staff", energy_company="Central Maine Power")
    client = app.web_app.test_client()
    sign_in(client)
    response = client.get(route, query_string={"account_number": "cmp-staff"})
    assert response.status_code == 200
    document = lxml_html.fromstring(response.data)
    selected = document.xpath('//*[@data-selected-utility="cmp"]')[0]
    assert not selected.xpath('.//a[contains(@href, "/customer/")]')


def test_united_illuminating_guide_warns_about_daily_totals_and_paid_requests():
    guide = app.get_utility_download_guide("United Illuminating")
    assert "hourly downloads are not confirmed" in guide.note
    assert "may charge fees" in guide.note
    assert "only daily totals" in guide.steps[-1]
    assert "cannot show overnight usage" in guide.steps[-1]


def test_new_guides_keep_downloads_separate_from_unverified_feeds():
    sce = app.get_utility_download_guide("SCE")
    assert "verification SCE asks for on its own site" in sce.steps[0]
    assert "verification codes on SCE's site" in sce.note
    assert "does not create an automatic SCE connection" in sce.note
    central_hudson = app.get_utility_download_guide("Central Hudson")
    assert "hourly download is not confirmed" in central_hudson.note
    assert "no charge" in central_hudson.steps[1]
    assert "eligibility and fees" in central_hudson.note
    delmarva = app.get_utility_download_guide("Delmarva Power")
    assert "level of detail need to be checked" in delmarva.note
    assert "not just daily or monthly totals" in delmarva.steps[1]
    assert "not Portland General Electric" in app.get_utility_download_guide("PG&E").note


def test_additional_guides_keep_regions_detail_and_automatic_access_clear():
    assert "not ComEd in Illinois" in app.get_utility_download_guide("ConEd").note
    assert "does not enroll you in Share My Data" in app.get_utility_download_guide("ORU").note
    national_grid = app.get_utility_download_guide("National Grid")
    assert "Access your own data" in national_grid.steps[0]
    assert "not an automatic National Grid connection" in national_grid.note
    assert "gas service cannot provide electricity readings" in national_grid.note
    eversource = app.get_utility_download_guide("Eversource MA")
    assert "does not guarantee hourly readings" in eversource.note
    assert "Massachusetts town" in eversource.steps[0]
    assert "Green Button download, rather than Green Button view" in app.get_utility_download_guide("SWEPCO").steps[0]


@pytest.mark.parametrize("provider,domain", [
    ("Atlantic City Electric", "atlanticcityelectric.com"),
    ("Pepco", "pepco.com"),
    ("PECO", "peco.com"),
    ("ComEd", "comed.com"),
])
def test_exelon_download_guides_use_customer_routes_without_promising_format_or_access(provider, domain):
    guide = app.get_utility_download_guide(provider)
    assert guide.url == f"https://www.{domain}/my-account/my-dashboard/my-usage"
    assert guide.source_url == guide.url
    assert "My Green Button Data" in guide.steps[0]
    assert "hourly or shorter readings" in guide.steps[1]
    assert "CSV that matches the listed interval format" in guide.steps[2]
    assert "stop" in guide.note.lower()
    assert "separate data request" in guide.note
    assert "Pepco, not PECO" in app.get_utility_download_guide("Pepco").note
    assert "PECO and Pepco are different" in app.get_utility_download_guide("PECO").note
    assert "not gas service" in app.get_utility_download_guide("PECO").steps[1]
    assert "not Con Edison in New York" in app.get_utility_download_guide("ComEd").note


def test_similar_utility_names_follow_selected_account_without_cross_linking(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    accounts = [
        ("illinois", "ComEd", "comed"),
        ("new-york", "Con Edison", "coned"),
        ("dc", "Pepco", "pepco"),
        ("pennsylvania", "PECO", "peco"),
        ("louisville", "LG&E", "lge"),
        ("kentucky", "Kentucky Utilities", "kentucky-utilities"),
        ("virginia", "Old Dominion Power", "old-dominion-power"),
        ("hawaii", "Hawaiian Electric", "hawaiian-electric"),
    ]
    for number, provider, _ in accounts:
        authorize_account(number, "multi-utility@example.com")
        app.save_account_profile(number, energy_company=provider)
    client = app.web_app.test_client()
    customer_sign_in(client, "multi-utility@example.com")
    for number, provider, slug in [*accounts, accounts[0]]:
        response = client.get("/customer/get-history", query_string={"account_number": number})
        assert response.status_code == 200
        document = lxml_html.fromstring(response.data)
        selected = document.xpath('//*[@data-selected-utility]')
        assert len(selected) == 1
        assert selected[0].get("data-selected-utility") == slug
        assert selected[0].xpath('.//a[@target="_blank"]/@href') == [app.get_utility_download_guide(provider).url]
        assert selected[0].xpath(f'.//a[contains(@href, "account_number={number}") and contains(@href, "/customer/history?")]')
        assert app.list_utility_connections(number) == []


def test_download_guide_provider_names_are_available_in_company_list():
    assert {guide.provider for guide in app.UTILITY_DOWNLOAD_GUIDES} <= set(app.list_energy_companies())
    first_group = app.list_energy_company_groups()[0]
    assert first_group["label"] == "Electric companies"
    assert first_group["companies"] == sorted(first_group["companies"], key=str.lower)


def test_provider_fields_are_dropdowns_on_signup_and_account(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    client = app.web_app.test_client()
    signup = client.get("/signup")
    document = lxml_html.fromstring(signup.data)
    choices = document.xpath('//select[@name="energy_company"]//option/@value')
    assert "Central Maine Power" in choices
    assert "United Illuminating" in choices
    assert {"San Diego Gas & Electric", "Southern California Edison", "Pacific Gas & Electric", "Central Hudson", "Delmarva Power"} <= set(choices)
    assert {"Con Edison", "Orange & Rockland", "National Grid", "Eversource Massachusetts", "SWEPCO"} <= set(choices)
    assert {"Atlantic City Electric", "Pepco", "PECO", "ComEd"} <= set(choices)
    assert {"Hawaiian Electric", "Louisville Gas & Electric", "Kentucky Utilities", "Old Dominion Power"} <= set(choices)
    assert not document.xpath('//input[@name="energy_company"]')
    assert document.xpath('//select[@name="energy_company"]/option[@value="" and @selected]')
    authorize_account("suggestions", "suggestions@example.com")
    app.save_account_profile("suggestions", energy_company="Public Service Company of Colorado")
    customer_sign_in(client, "suggestions@example.com")
    account = client.get("/customer/utility-account", query_string={"account_number": "suggestions"})
    document = lxml_html.fromstring(account.data)
    # The company is filled in from the address, not picked: no list unless the address cannot be matched.
    assert not document.xpath('//select[@name="energy_company"]')
    assert "Public Service Company of Colorado" in document.xpath('string(//output[contains(@class, "utility-match")][1])')


@pytest.mark.parametrize("provider", [guide.provider for guide in app.UTILITY_DOWNLOAD_GUIDES])
@pytest.mark.parametrize("fixture,reading_count", [(CSV_FIXTURE, 3), (FIXTURE, 6)], ids=["csv", "xml"])
def test_new_provider_account_can_upload_supported_file_without_connection(tmp_path, monkeypatch, provider, fixture, reading_count):
    # A synthetic supported-format fixture checks the app workflow, not vendor certification.
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    authorize_account("upload-account", "upload@example.com")
    app.save_account_profile("upload-account", energy_company=provider)
    client = app.web_app.test_client()
    customer_sign_in(client, "upload@example.com")
    response = client.post("/analyze", data={
        "account_number": "upload-account",
        "xml_file": (BytesIO(fixture.read_bytes()), fixture.name),
    }, content_type="multipart/form-data")
    response = finish_import(client, response)
    assert response.status_code == 200
    assert app.find_account("upload-account")["energy_company"] == provider
    assert len(app.load_intervals_from_db("upload-account")) == reading_count
    assert app.count_imported_files("upload-account") == 1
    assert app.list_utility_connections("upload-account") == []


def test_energy_company_lookup_uses_service_location_and_territory(monkeypatch):
    requested_urls = []

    def fake_fetch_json(url):
        requested_urls.append(url)
        if "findAddressCandidates" in url:
            return {
                "candidates": [
                    {
                        "score": 100,
                        "address": "28205, Charlotte, North Carolina",
                        "attributes": {"Region": "NC", "Postal": "28205"},
                        "location": {"x": -80.788139, "y": 35.219597},
                    }
                ]
            }
        if "/FeatureServer/2/query" in url:
            return {
                "features": [
                    {
                        "attributes": {
                            "OWNER_1": "Duke Energy Carolinas",
                            "EIA_UTIL_1": 5416,
                        }
                    }
                ]
            }
        return {"features": []}

    monkeypatch.setattr(app, "fetch_json", fake_fetch_json)

    match = app.lookup_energy_company_by_zip("28205", "123 Main Street, Charlotte")

    assert match["energy_company"] == "Duke Energy Carolinas, LLC"
    assert match["eia_utility_id"] == "5416"
    assert match["zip_code"] == "28205"
    assert match["match_basis"] == "service address"
    assert len(requested_urls) == 4


def test_energy_company_lookup_asks_for_address_when_zip_crosses_service_areas(monkeypatch):
    def fake_fetch_json(url):
        if "findAddressCandidates" in url:
            return {
                "candidates": [
                    {
                        "score": 100,
                        "address": "27587, Wake Forest, North Carolina",
                        "attributes": {"Region": "NC", "Postal": "27587"},
                        "location": {"x": -78.51, "y": 35.98},
                    }
                ]
            }
        if "/FeatureServer/0/query" in url:
            return {"features": [{"attributes": {"OWNER": "Wake Forest Town of", "EIA_UTILIT": 19974}}]}
        if "/FeatureServer/2/query" in url:
            return {"features": [{"attributes": {"OWNER_1": "Duke Energy Progress", "EIA_UTIL_1": 3046}}]}
        return {"features": []}

    monkeypatch.setattr(app, "fetch_json", fake_fetch_json)

    try:
        app.lookup_energy_company_by_zip("27587")
    except ValueError as exc:
        assert "More than one electric company serves that ZIP code" in str(exc)
    else:
        raise AssertionError("Expected an ambiguous ZIP code to require a street address.")


def national_fetch(features, region="CO", address="80202, Denver, Colorado"):
    requested = []

    def fake_fetch_json(url):
        requested.append(url)
        if "findAddressCandidates" in url:
            assert "North+Carolina" not in url
            return {"candidates": [{"score": 100, "address": address, "attributes": {"Region": region, "Postal": address[:5], "Country": "USA"}, "location": {"x": -104.99, "y": 39.74}}]}
        if "eedgis.pnnl.gov" in url:
            return {"features": [{"attributes": attrs} for attrs in features]}
        raise AssertionError(f"Unexpected lookup {url}")

    return requested, fake_fetch_json


def test_energy_company_lookup_works_outside_north_carolina(monkeypatch):
    requested, fake = national_fetch([{"name": "PUBLIC SERVICE CO OF COLORADO", "id": "15466", "holding_co": "XCEL ENERGY", "type": "INVESTOR OWNED"}])
    monkeypatch.setattr(app, "fetch_json", fake)

    match = app.lookup_energy_company_by_zip("80202")

    assert match["energy_company"] == "Xcel Energy"
    assert match["eia_utility_id"] == "15466"
    assert match["candidates"] == ["Xcel Energy"]
    assert any("eedgis.pnnl.gov" in url for url in requested)
    assert not any("NCDOT" in url or "FeatureServer/2" in url for url in requested)


def test_national_lookup_picks_the_big_utility_and_offers_the_others(monkeypatch):
    _, fake = national_fetch(
        [
            {"name": "CITY OF EAST POINT - (GA)", "id": "5582", "holding_co": "CITY OF EAST POINT - (GA)", "type": "MUNICIPAL"},
            {"name": "GEORGIA POWER CO", "id": "7140", "holding_co": "SOUTHERN COMPANY", "type": "INVESTOR OWNED"},
            {"name": "WAPA-- WESTERN AREA POWER ADMINISTRATION", "id": "27000", "holding_co": "", "type": "FEDERAL"},
        ],
        region="GA",
        address="30303, Atlanta, Georgia",
    )
    monkeypatch.setattr(app, "fetch_json", fake)

    match = app.lookup_energy_company_by_zip("30303")

    assert match["energy_company"] == "Georgia Power Co"
    assert match["candidates"] == ["Georgia Power Co", "City of East Point"]

    # The customer can pick a company the lookup offered even though it is not on the dropdown list.
    chosen = app.resolve_energy_company_for_form({"energy_company": "City of East Point", "zip_code": "30303"})
    assert chosen == "City of East Point"
    with pytest.raises(ValueError, match="Choose your electric company"):
        app.resolve_energy_company_for_form({"energy_company": "Made Up Power", "zip_code": "30303"})


def test_national_lookup_asks_when_no_company_stands_out(monkeypatch):
    _, fake = national_fetch(
        [
            {"name": "BLUE PLAINS ELECTRIC COOP", "id": "1", "holding_co": "", "type": "COOPERATIVE"},
            {"name": "CITY OF RIVERTON - (WY)", "id": "2", "holding_co": "", "type": "MUNICIPAL"},
        ],
        region="WY",
        address="82501, Riverton, Wyoming",
    )
    monkeypatch.setattr(app, "fetch_json", fake)

    match = app.lookup_energy_company_by_zip("82501")
    assert match["energy_company"] == ""
    assert match["candidates"] == ["Blue Plains Electric Coop", "City of Riverton"]
    with pytest.raises(ValueError, match="Several electric companies serve that area"):
        app.resolve_energy_company_for_form({"zip_code": "82501"})


def test_energy_company_resolver_requires_zip_when_no_company_is_already_saved():
    with pytest.raises(ValueError, match="ZIP code for the service address"):
        app.resolve_energy_company_for_form({}, require_zip=True)


def test_history_database_isolates_accounts_and_dedupes_within_each_account(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    first = tmp_path / "input" / "history-1.xml"
    second = tmp_path / "input" / "history-2.xml"
    first.write_bytes(FIXTURE.read_bytes())
    second.write_bytes(FIXTURE.read_bytes())

    app.import_interval_file_to_db(first, account_number="acct-1")
    app.import_interval_file_to_db(second, account_number="acct-1")
    app.import_interval_file_to_db(first, account_number="acct-2")

    assert app.count_imported_files("acct-1") == 2
    assert app.count_imported_files("acct-2") == 1
    assert len(app.load_intervals_from_db("acct-1")) == 6
    assert len(app.load_intervals_from_db("acct-2")) == 6


def test_import_interval_file_returns_adapter_metadata_when_file_is_unchanged(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    sample = tmp_path / "input" / "history.xml"
    sample.write_bytes(FIXTURE.read_bytes())

    imported = app.import_interval_file_to_db(sample, account_number="acct-1")
    skipped = app.import_interval_file_to_db(sample, account_number="acct-1")

    assert imported["adapter_id"] == "duke_style_interval_xml"
    assert imported["adapter_name"] == "Interval XML"
    assert skipped["imported"] is False
    assert skipped["adapter_id"] == "duke_style_interval_xml"
    assert skipped["adapter_name"] == "Interval XML"
    assert skipped["added_count"] == 0
    assert skipped["already_present_count"] == skipped["interval_count"]
    assert skipped["conflicts_skipped_count"] == 0


def test_import_interval_frame_is_incremental_and_idempotent(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    first_frame = pd.DataFrame(
        [
            {"start_epoch": 1_700_000_000, "duration_s": 900, "wh": 100.0},
            {"start_epoch": 1_700_000_900, "duration_s": 900, "wh": 110.0},
        ]
    )
    second_frame = pd.DataFrame(
        [
            {"start_epoch": 1_700_000_900, "duration_s": 900, "wh": 110.0},
            {"start_epoch": 1_700_001_800, "duration_s": 900, "wh": 120.0},
        ]
    )

    first = app.import_interval_frame_to_db(first_frame, source_path="first.csv", account_number="acct-1")
    second = app.import_interval_frame_to_db(second_frame, source_path="second.csv", account_number="acct-1")
    readings = app.load_intervals_from_db("acct-1")

    assert first["added_count"] == 2
    assert first["already_present_count"] == 0
    assert first["conflicts_skipped_count"] == 0
    assert second["added_count"] == 1
    assert second["already_present_count"] == 1
    assert second["conflicts_skipped_count"] == 0
    assert len(readings) == 3


def test_import_interval_frame_preserves_existing_conflicting_readings(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    first_frame = pd.DataFrame(
        [{"start_epoch": 1_700_000_000, "duration_s": 900, "wh": 100.0}]
    )
    conflict_frame = pd.DataFrame(
        [{"start_epoch": 1_700_000_000, "duration_s": 900, "wh": 150.0}]
    )

    first = app.import_interval_frame_to_db(first_frame, source_path="first.csv", account_number="acct-1")
    conflict = app.import_interval_frame_to_db(conflict_frame, source_path="second.csv", account_number="acct-1")
    readings = app.load_intervals_from_db("acct-1")

    assert first["added_count"] == 1
    assert conflict["added_count"] == 0
    assert conflict["already_present_count"] == 0
    assert conflict["conflicts_skipped_count"] == 1
    assert len(readings) == 1
    assert round(float(readings.iloc[0]["wh"]), 3) == 100.0


def test_baseline_date_uses_selected_reference_day():
    frame = app.parse_duke_xml(FIXTURE)
    summary = app.compute_daily_summary(frame, night_start_str="02:00", night_end_str="04:00")

    flagged, baseline = app.flag_suspicious_days(
        summary,
        min_night_kw=1.0,
        night_multiplier=2.0,
        baseline_date="2024-01-02",
    )

    expected = float(summary.loc[ddate.fromisoformat("2024-01-02"), "night_avg_kw"])
    assert round(baseline, 3) == round(expected, 3)
    assert bool(flagged.loc[ddate.fromisoformat("2024-01-01"), "suspicious"]) is True


def test_build_interval_comparison_aligns_year_over_year_months():
    left_summary = make_summary(
        [
            {"date": "2024-01-01", "total_kwh": 100.0, "night_avg_kw": 0.8, "suspicious": False},
            {"date": "2024-01-02", "total_kwh": 110.0, "night_avg_kw": 0.9, "suspicious": True},
            {"date": "2024-02-01", "total_kwh": 120.0, "night_avg_kw": 1.0, "suspicious": True},
            {"date": "2024-02-02", "total_kwh": 130.0, "night_avg_kw": 1.1, "suspicious": False},
        ]
    )
    right_summary = make_summary(
        [
            {"date": "2025-01-01", "total_kwh": 130.0, "night_avg_kw": 1.1, "suspicious": True},
            {"date": "2025-01-02", "total_kwh": 140.0, "night_avg_kw": 1.2, "suspicious": True},
            {"date": "2025-02-01", "total_kwh": 150.0, "night_avg_kw": 1.4, "suspicious": True},
            {"date": "2025-02-02", "total_kwh": 160.0, "night_avg_kw": 1.5, "suspicious": True},
        ]
    )

    comparison = app.build_interval_comparison(
        left_summary=left_summary,
        right_summary=right_summary,
        left_baseline=0.95,
        right_baseline=1.3,
        left_label="earlier.xml",
        right_label="later.xml",
    )

    assert comparison["alignment_mode"] == "year_over_year"
    assert comparison["offset_months"] == 12
    assert comparison["overview"]["matched_periods"] == 2
    assert comparison["left_only_periods"] == []
    assert comparison["right_only_periods"] == []
    assert comparison["rows"][0]["comparison_label"] == "January 2024 vs January 2025"
    assert round(float(comparison["rows"][0]["total_kwh_delta"]), 1) == 60.0
    assert round(float(comparison["rows"][0]["overnight_baseline_delta_kw"]), 2) == 0.30
    assert comparison["rows"][0]["flagged_nights_delta"] == 1


def test_build_interval_comparison_excludes_unmatched_months_in_mismatched_ranges():
    left_summary = make_summary(
        [
            {"date": "2024-01-01", "total_kwh": 90.0, "night_avg_kw": 0.7, "suspicious": False},
            {"date": "2024-02-01", "total_kwh": 110.0, "night_avg_kw": 0.9, "suspicious": True},
            {"date": "2024-03-01", "total_kwh": 120.0, "night_avg_kw": 1.0, "suspicious": True},
        ]
    )
    right_summary = make_summary(
        [
            {"date": "2025-02-01", "total_kwh": 135.0, "night_avg_kw": 1.2, "suspicious": True},
            {"date": "2025-03-01", "total_kwh": 150.0, "night_avg_kw": 1.4, "suspicious": True},
            {"date": "2025-04-01", "total_kwh": 165.0, "night_avg_kw": 1.5, "suspicious": True},
        ]
    )

    comparison = app.build_interval_comparison(
        left_summary=left_summary,
        right_summary=right_summary,
        left_baseline=0.9,
        right_baseline=1.3,
        left_label="left.xml",
        right_label="right.xml",
    )

    assert comparison["alignment_mode"] == "year_over_year"
    assert comparison["overview"]["matched_periods"] == 2
    assert comparison["left_only_periods"] == ["January 2024"]
    assert comparison["right_only_periods"] == ["April 2025"]
    assert [row["comparison_label"] for row in comparison["rows"]] == [
        "February 2024 vs February 2025",
        "March 2024 vs March 2025",
    ]


def test_household_profile_is_saved_with_account(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    app.save_account_profile("acct-1", display_name="Test Home", baseline_date="2024-01-02")
    profile = app.save_household_profile(
        "acct-1",
        {
            "address": "123 Main St",
            "occupant_count": "3",
            "year_built": "1989",
            "square_footage": "2200",
            "heating_system": "Heat pump",
            "cooling_system": "Central air",
            "water_heater": "Electric tank",
            "notes": "Pool pump and garage fridge",
        },
    )

    assert profile["address"] == "123 Main St"
    assert profile["occupant_count"] == 3
    assert profile["year_built"] == 1989
    assert profile["heating_system"] == "Heat pump"
    assert profile["latitude"] is None


def test_account_access_emails_are_saved_per_account(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    app.save_account_profile("acct-1", display_name="Main house")
    app.add_account_access_email("acct-1", "Owner@example.com", full_name="Home Owner")
    app.add_account_access_email("acct-1", "advisor@example.com", full_name="Energy Advisor")
    app.add_account_access_email("acct-2", "other@example.com", full_name="Other Account")

    access = app.list_account_access_emails("acct-1")

    assert [item["email"] for item in access] == ["advisor@example.com", "owner@example.com"]
    assert access[1]["full_name"] == "Home Owner"


def test_removing_account_access_revokes_permission_and_erases_saved_utility_access(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-1", energy_company="Duke Energy Carolinas, LLC")
    access = app.add_account_access_email(
        "acct-1",
        "owner@example.com",
        full_name="Home Owner",
        access_level="Manager",
    )
    authorize_account("acct-1", "owner@example.com")
    app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy Carolinas, LLC",
            "connection_label": "Main account",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/meter.xml",
            "access_secret": "customer-approved-key-1234",
        },
    )
    client = app.web_app.test_client()
    sign_in(client)

    response = client.post(
        f"/account-access/{access['id']}/delete",
        data={"account_number": "acct-1"},
        follow_redirects=False,
    )
    authorization = app.get_customer_account_data_authorization("acct-1", int(customer["id"]))
    connection = app.list_utility_connections("acct-1")[0]
    with app.get_db_connection() as conn:
        events = conn.execute(
            "SELECT action, metadata_json FROM audit_events WHERE account_id = ? ORDER BY id",
            (app.find_account("acct-1")["id"],),
        ).fetchall()

    assert response.status_code == 302
    assert app.get_customer_account_access("owner@example.com", "acct-1") is None
    assert authorization["status"] == "revoked_access_removed"
    assert connection["access_identifier"] == ""
    assert connection["secret_last4"] is None
    assert connection["status"] == "Authorization withdrawn"
    assert any(row["action"] == "utility.authorization_revoked" for row in events)
    access_event = next(row for row in events if row["action"] == "account.access_revoked")
    assert json.loads(access_event["metadata_json"])["credentials_cleared"] is True


def test_customer_data_export_is_tenant_bounded_and_excludes_secrets(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.create_customer_user("other@example.com", "Other Owner", "other-password-123")
    app.save_account_profile("acct-a", display_name="Main house", energy_company="Duke Energy Carolinas, LLC")
    app.save_household_profile(
        "acct-a",
        {"address": "123 Main Street", "zip_code": "28205", "occupant_count": "3"},
    )
    app.add_account_access_email("acct-a", "owner@example.com", full_name="Home Owner", access_level="Manager")
    owner = app.get_customer_user_by_email("owner@example.com")
    with app.get_db_connection() as conn:
        app.record_customer_policy_acceptance(
            conn,
            int(owner["id"]),
            accepted_at="2026-07-21T12:00:00+00:00",
            remote_hash="private-remote-hash",
            user_agent_hash="private-user-agent-hash",
        )
    authorize_account("acct-a", "owner@example.com")
    app.add_load_item("acct-a", label="Kitchen refrigerator", quantity=1, watts_each=150, include_when_off=True)
    app.save_utility_connection(
        "acct-a",
        {
            "provider_name": "Duke Energy Carolinas, LLC",
            "connection_label": "Main account",
            "access_method": "customer_api_key",
            "access_identifier": "owner-utility-login@example.com",
            "access_secret": "customer-approved-secret-1234",
        },
    )
    app.import_interval_file_to_db(FIXTURE, account_number="acct-a", display_name="Main house")
    report_path = tmp_path / "output" / "authorized-report.csv"
    report_path.write_text("date,total_kwh\n2026-01-01,12.3\n", encoding="utf-8")
    app.register_report_artifacts("acct-a", [report_path])

    app.save_account_profile("acct-b", display_name="Other house", energy_company="Other Utility")
    app.save_household_profile("acct-b", {"address": "999 Other Lane", "zip_code": "27601"})
    app.add_account_access_email("acct-b", "other@example.com", full_name="Other Owner", access_level="Manager")
    app.add_load_item("acct-b", label="Private load", quantity=1, watts_each=999, include_when_off=False)
    app.import_interval_frame_to_db(pd.DataFrame([{ "start_epoch": 1704067200, "duration_s": 900, "wh": 777.0 }]), "other-customer-private.xml", "acct-b")
    client = app.web_app.test_client()
    customer_sign_in(client)

    response = client.get("/customer/data-export.zip")
    with zipfile.ZipFile(BytesIO(response.data)) as archive:
        names = archive.namelist()
        extracted = {name: archive.read(name) for name in names}
    combined = b"\n".join(extracted.values())
    manifest = json.loads(extracted["manifest.json"])
    profile_name = next(name for name in names if name.endswith("/profile.json"))
    profile = json.loads(extracted[profile_name])
    interval_name = next(name for name in names if name.endswith("/interval-readings.csv"))
    sources_name = next(name for name in names if name.endswith("/interval-sources.csv"))
    report_name = next(name for name in names if name.endswith("/reports/authorized-report.csv"))
    with app.get_db_connection() as conn:
        event = conn.execute(
            "SELECT actor_type, metadata_json FROM audit_events WHERE action = 'customer.data_exported' ORDER BY id DESC LIMIT 1"
        ).fetchone()

    assert response.status_code == 200
    assert response.mimetype == "application/zip"
    assert "no-store" in response.headers["Cache-Control"]
    assert "home-energy-watch-data-" in response.headers["Content-Disposition"]
    assert manifest["customer"]["email"] == "owner@example.com"
    assert manifest["account_count"] == 1
    assert manifest["format_version"] == 4
    assert manifest["policy_acceptances"][0]["terms_version"] == app.CURRENT_TERMS_VERSION
    assert profile["account"]["account_number"] == "acct-a"
    assert profile["household"]["address"] == "123 Main Street"
    assert profile["inventory"][0]["label"] == "Kitchen refrigerator"
    assert profile["utility_connections"][0]["provider_name"] == "Duke Energy Carolinas, LLC"
    assert profile["data_authorizations"][0]["status"] == "active"
    assert profile["data_requests"] == []
    assert b"observed_import" in extracted[sources_name]
    assert b"sample_interval.xml" in extracted[sources_name]
    assert b"2024-01-01" in extracted[interval_name]
    assert b"2026-01-01,12.3" in extracted[report_name]
    assert b"acct-b" not in combined
    assert b"999 Other Lane" not in combined
    assert b"Private load" not in combined
    assert b"other-customer-private.xml" not in combined
    assert b"customer-approved-secret-1234" not in combined
    assert b"owner-utility-login@example.com" not in combined
    assert b"password_hash" not in combined
    assert b"stripe_customer_id" not in combined
    assert b"private-remote-hash" not in combined
    assert b"private-user-agent-hash" not in combined
    assert b"/data/" not in combined
    assert event["actor_type"] == "customer"
    assert json.loads(event["metadata_json"])["account_count"] == 1


def test_customer_data_export_requires_customer_sign_in(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/customer/data-export.zip")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_customer_manager_can_request_and_cancel_deletion_but_viewer_cannot(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    manager = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.create_customer_user("viewer@example.com", "Account Viewer", "customer-password-123")
    app.save_account_profile("acct-delete", display_name="Main home")
    app.add_account_access_email("acct-delete", "owner@example.com", access_level="Manager")
    app.add_account_access_email("acct-delete", "viewer@example.com", access_level="Viewer")

    manager_client = app.web_app.test_client()
    customer_sign_in(manager_client)
    page = manager_client.get("/customer/data-requests")
    unconfirmed = manager_client.post(
        "/customer/data-requests",
        data={"account_number": "acct-delete"},
        follow_redirects=True,
    )
    submitted = manager_client.post(
        "/customer/data-requests",
        data={"account_number": "acct-delete", "confirm_deletion_request": "yes"},
        follow_redirects=True,
    )
    requests = app.list_customer_data_requests(int(manager["id"]))
    duplicate = manager_client.post(
        "/customer/data-requests",
        data={"account_number": "acct-delete", "confirm_deletion_request": "yes"},
        follow_redirects=True,
    )

    viewer_client = app.web_app.test_client()
    customer_sign_in(viewer_client, "viewer@example.com")
    viewer_page = viewer_client.get("/customer/data-requests")
    viewer_submit = viewer_client.post(
        "/customer/data-requests",
        data={"account_number": "acct-delete", "confirm_deletion_request": "yes"},
        follow_redirects=True,
    )

    canceled = manager_client.post(
        f"/customer/data-requests/{requests[0]['id']}/cancel",
        follow_redirects=True,
    )
    saved = app.get_account_data_request(int(requests[0]["id"]))
    with app.get_db_connection() as conn:
        actions = {
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_events WHERE target_type = 'account_data_request'"
            ).fetchall()
        }

    assert page.status_code == 200
    assert b"Download my data" not in page.data and b"Ask for your account data to be deleted" in page.data
    assert b"Submit request" in page.data
    assert b"Confirm that you want" in unconfirmed.data
    assert b"submitted for review" in submitted.data
    assert len(requests) == 1
    assert requests[0]["status"] == "pending"
    assert b"already open" in duplicate.data
    assert b"A manager can submit this request" in viewer_page.data
    assert b"Manager access" in viewer_submit.data
    assert canceled.status_code == 200
    assert saved["status"] == "canceled"
    assert actions == {"customer.data_deletion_requested", "customer.data_deletion_canceled"}


def test_data_request_review_is_commissioner_only_and_legal_hold_blocks_approval(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    app.accept_staff_invite(invite["token"], "analyst-password-123")
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-hold", display_name="Held account")
    app.add_account_access_email("acct-hold", "owner@example.com", access_level="Manager")
    data_request = app.create_account_deletion_request("acct-hold", int(customer["id"]))

    analyst_client = app.web_app.test_client()
    email_token_sign_in(analyst_client, "analyst@example.gov")
    analyst_page = analyst_client.get("/data-requests")

    commissioner_client = app.web_app.test_client()
    sign_in(commissioner_client)
    queue = commissioner_client.get("/data-requests")
    hold_response = commissioner_client.post(
        "/data-holds",
        data={
            "account_number": "acct-hold",
            "reason": "Open billing dispute requires preservation.",
        },
        follow_redirects=True,
    )
    blocked = commissioner_client.post(
        f"/data-requests/{data_request['id']}/review",
        data={"decision": "approve", "review_note": "Identity verified."},
        follow_redirects=True,
    )
    active_hold = app.list_account_legal_holds(active_only=True)[0]
    release_response = commissioner_client.post(
        f"/data-holds/{active_hold['id']}/release",
        follow_redirects=True,
    )
    approved = commissioner_client.post(
        f"/data-requests/{data_request['id']}/review",
        data={"decision": "approve", "review_note": "Identity verified."},
        follow_redirects=True,
    )
    execution_paused = commissioner_client.post(
        f"/data-requests/{data_request['id']}/execute",
        data={"password": "test-password-123"},
        follow_redirects=True,
    )
    saved = app.get_account_data_request(int(data_request["id"]))
    with app.get_db_connection() as conn:
        actions = {
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_events WHERE action LIKE 'account.legal_hold_%'"
            ).fetchall()
        }

    assert analyst_page.status_code == 302
    assert analyst_page.headers["Location"].endswith("/")
    assert queue.status_code == 200
    assert b"Customer deletion requests" in queue.data
    assert b"Deletion paused" in queue.data
    assert b"The legal hold is active" in hold_response.data
    assert b"Release the legal hold" in blocked.data
    assert b"legal hold was released" in release_response.data
    assert b"approved, awaiting deletion" in approved.data.lower()
    assert b"deletion remains paused" in execution_paused.data.lower()
    assert saved["status"] == "approved"
    assert actions == {"account.legal_hold_placed", "account.legal_hold_released"}


def test_data_deletion_requires_policy_version_when_enabled(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_DATA_DELETION_ENABLED", "true")

    with pytest.raises(RuntimeError, match="POWER_DATA_DELETION_POLICY_VERSION"):
        app.validate_runtime_security()


def test_approved_data_deletion_removes_customer_data_and_keeps_compliance_record(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_DATA_DELETION_ENABLED", "true")
    monkeypatch.setenv("POWER_DATA_DELETION_POLICY_VERSION", "retention-2026-07")
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile(
        "acct-erase",
        display_name="Erase this home",
        energy_company="Duke Energy Progress, LLC",
        baseline_date="2026-01-15",
    )
    app.save_household_profile(
        "acct-erase",
        {
            "address": "123 Private Lane",
            "zip_code": "27601",
            "occupant_count": "2",
            "year_built": "1990",
            "square_footage": "1800",
            "heating_system": "Heat pump",
            "cooling_system": "Central air",
            "water_heater": "Gas",
            "notes": "Private household note",
        },
    )
    app.add_account_access_email("acct-erase", "owner@example.com", access_level="Manager")
    authorization = app.grant_account_data_authorization("acct-erase", int(customer["id"]))
    app.add_load_item(
        "acct-erase",
        label="Kitchen refrigerator",
        quantity=1,
        watts_each=150,
        include_when_off=True,
    )
    app.save_utility_connection(
        "acct-erase",
        {
            "provider_name": "Duke Energy Progress, LLC",
            "connection_label": "Main account",
            "access_method": "customer_api_key",
            "access_identifier": "owner-utility@example.com",
            "access_secret": "customer-approved-secret-1234",
        },
    )
    input_path = app.INPUT_DIR / "customer-history.xml"
    input_path.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(input_path, account_number="acct-erase")
    report_path = app.OUTPUT_DIR / "customer-report.csv"
    report_path.write_text("date,total_kwh\n2026-01-01,12.3\n", encoding="utf-8")
    app.register_report_artifacts("acct-erase", [report_path])
    account = app.find_account("acct-erase")
    with app.get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO weather_daily_cache (
                account_id, weather_date, latitude, longitude, timezone,
                location_name, data_json, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(account["id"]),
                "2026-01-01",
                35.77,
                -78.64,
                "America/New_York",
                "Raleigh",
                '{"temperature": 40}',
                app.timestamp_now(),
            ),
        )
    data_request = app.create_account_deletion_request("acct-erase", int(customer["id"]))
    app.review_account_deletion_request(
        int(data_request["id"]),
        int(commissioner["id"]),
        "approve",
        "Identity and ownership verified.",
    )

    commissioner_client = app.web_app.test_client()
    sign_in(commissioner_client)
    wrong_password = commissioner_client.post(
        f"/data-requests/{data_request['id']}/execute",
        data={"password": "wrong-password"},
        follow_redirects=True,
    )
    completed = commissioner_client.post(
        f"/data-requests/{data_request['id']}/execute",
        data={"password": "test-password-123"},
        follow_redirects=True,
    )
    saved = app.get_account_data_request(int(data_request["id"]))
    deleted_account = app.find_account(str(saved["account_number"]))
    with app.get_db_connection() as conn:
        erased_counts = {
            table: int(
                conn.execute(
                    f"SELECT COUNT(*) AS count FROM {table} WHERE account_id = ?",
                    (int(account["id"]),),
                ).fetchone()["count"]
            )
            for table in (
                "imported_files",
                "interval_readings",
                "account_load_items",
                "household_profiles",
                "weather_daily_cache",
                "account_access_emails",
                "utility_connections",
                "report_artifacts",
            )
        }
        retained_authorization = conn.execute(
            """
            SELECT status, remote_hash, user_agent_hash
            FROM account_data_authorizations WHERE id = ?
            """,
            (int(authorization["id"]),),
        ).fetchone()
        completion_event = conn.execute(
            """
            SELECT account_id, metadata_json
            FROM audit_events
            WHERE action = 'customer.data_deletion_completed'
            ORDER BY id DESC LIMIT 1
            """
        ).fetchone()

    assert b"That password did not work" in wrong_password.data
    assert b"approved account data was deleted" in completed.data
    assert app.find_account("acct-erase") is None
    assert deleted_account["display_name"] == "Deleted account"
    assert deleted_account["energy_company"] == ""
    assert deleted_account["baseline_date"] is None
    assert set(erased_counts.values()) == {0}
    assert retained_authorization["status"] == "revoked_deletion"
    assert retained_authorization["remote_hash"] is None
    assert retained_authorization["user_agent_hash"] is None
    assert saved["status"] == "completed"
    assert saved["policy_version"] == "retention-2026-07"
    assert saved["account_number"].startswith(f"deleted-{account['id']}-")
    assert not input_path.exists()
    assert not report_path.exists()
    assert app.get_customer_account_access("owner@example.com", "acct-erase") is None
    assert int(completion_event["account_id"]) == int(account["id"])
    assert json.loads(completion_event["metadata_json"])["policy_version"] == "retention-2026-07"
    assert app.verify_audit_chain()["valid"] is True


def test_utility_connection_stores_customer_granted_access_without_exposing_secret(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    connection = app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Main Duke login",
            "access_method": "customer_api_key",
            "access_identifier": "customer@example.com",
            "access_secret": "customer_meter_access_1234",
        },
    )

    assert connection["provider_name"] == "Duke Energy"
    assert connection["access_method"] == "customer_api_key"
    assert connection["access_identifier"] == "customer@example.com"
    assert connection["secret_last4"] == "1234"
    assert "customer_meter_access" not in json.dumps(connection)
    assert app.list_utility_connections("acct-1")[0]["secret_last4"] == "1234"


def test_utility_connection_keeps_retrievable_access_for_sync_without_listing_secret(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_APP_SECRET", "sync-test-secret")

    connection = app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Main Duke login",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/meter.xml",
            "access_secret": "customer-approved-key-1234",
        },
    )

    sync_connection = app.load_utility_connection_for_sync("acct-1", int(connection["id"]))

    assert sync_connection["access_secret"] == "customer-approved-key-1234"
    assert "customer-approved-key" not in json.dumps(app.list_utility_connections("acct-1"))
    assert "customer-approved-key" not in json.dumps(connection)


def test_sync_utility_connection_imports_customer_history(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_APP_SECRET", "sync-test-secret")
    authorize_account("acct-1")

    connection = app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Main Duke login",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/meter.xml",
            "access_secret": "customer-approved-key-1234",
        },
    )
    calls = {}

    def fake_fetch(connection_for_sync):
        calls["identifier"] = connection_for_sync["access_identifier"]
        calls["secret"] = connection_for_sync["access_secret"]
        return {"filename": "duke-history.xml", "content": FIXTURE.read_bytes()}

    monkeypatch.setattr(app, "fetch_utility_connection_export", fake_fetch)

    result = app.sync_utility_connection("acct-1", int(connection["id"]))

    assert calls == {
        "identifier": "https://utility.example.test/meter.xml",
        "secret": "customer-approved-key-1234",
    }
    assert result["imported"] is True
    assert result["interval_count"] == 6
    assert result["status"] == "Synced"
    assert app.count_imported_files("acct-1") == 1
    assert len(app.load_intervals_from_db("acct-1")) == 6
    assert app.list_utility_connections("acct-1")[0]["last_sync_at"]


def test_run_scheduled_utility_sync_records_success_and_failure(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_APP_SECRET", "sync-test-secret")
    authorize_account("acct-1")
    authorize_account("acct-2")

    successful = app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Main meter",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/success.xml",
            "access_secret": "customer-approved-key-1234",
        },
    )
    failed = app.save_utility_connection(
        "acct-2",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Garage meter",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/fail.xml",
            "access_secret": "customer-approved-key-5678",
        },
    )

    def fake_fetch(connection_for_sync):
        if connection_for_sync["access_identifier"].endswith("fail.xml"):
            raise RuntimeError("utility export unavailable")
        return {"filename": "duke-history.xml", "content": FIXTURE.read_bytes()}

    monkeypatch.setattr(app, "fetch_utility_connection_export", fake_fetch)

    result = app.run_scheduled_utility_sync()

    assert result["total"] == 2
    assert result["succeeded"] == 1
    assert result["failed"] == 1
    assert [item["success"] for item in result["connections"]] == [True, False]
    assert app.count_imported_files("acct-1") == 1
    assert app.count_imported_files("acct-2") == 0

    successful_status = app.list_utility_connections("acct-1")[0]
    failed_status = app.list_utility_connections("acct-2")[0]
    assert successful_status["id"] == successful["id"]
    assert successful_status["status"] == "Synced"
    assert successful_status["last_sync_status"] == "success"
    assert successful_status["last_sync_error"] is None
    assert successful_status["last_sync_at"]
    assert successful_status["last_sync_attempt_at"]
    assert failed_status["id"] == failed["id"]
    assert failed_status["status"] == "Sync failed"
    assert failed_status["last_sync_status"] == "failed"
    assert failed_status["last_sync_at"] is None
    assert failed_status["last_sync_attempt_at"]
    assert "utility export unavailable" in failed_status["last_sync_error"]


def test_run_scheduled_utility_sync_can_limit_to_one_account(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_APP_SECRET", "sync-test-secret")
    authorize_account("acct-1")
    authorize_account("acct-2")

    app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Main meter",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/acct-1.xml",
            "access_secret": "customer-approved-key-1234",
        },
    )
    app.save_utility_connection(
        "acct-2",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Garage meter",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/acct-2.xml",
            "access_secret": "customer-approved-key-5678",
        },
    )
    synced_accounts = []

    def fake_fetch(connection_for_sync):
        synced_accounts.append(connection_for_sync["account_number"])
        return {"filename": "duke-history.xml", "content": FIXTURE.read_bytes()}

    monkeypatch.setattr(app, "fetch_utility_connection_export", fake_fetch)

    result = app.run_scheduled_utility_sync(account_number="acct-2")

    assert result["total"] == 1
    assert result["succeeded"] == 1
    assert result["failed"] == 0
    assert synced_accounts == ["acct-2"]
    assert app.list_utility_connections("acct-1")[0]["last_sync_status"] is None
    assert app.list_utility_connections("acct-2")[0]["last_sync_status"] == "success"


def test_customer_can_sync_own_utility_connection(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setenv("POWER_APP_SECRET", "sync-test-secret")

    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-1", display_name="Allowed home")
    app.add_account_access_email("acct-1", "owner@example.com", full_name="Home Owner", access_level="Manager")
    authorize_account("acct-1", "owner@example.com")
    connection = app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy",
            "connection_label": "Main Duke login",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/meter.xml",
            "access_secret": "customer-approved-key-1234",
        },
    )

    def fake_fetch(connection_for_sync):
        assert connection_for_sync["access_secret"] == "customer-approved-key-1234"
        return {"filename": "duke-history.xml", "content": FIXTURE.read_bytes()}

    monkeypatch.setattr(app, "fetch_utility_connection_export", fake_fetch)

    client = app.web_app.test_client()
    customer_sign_in(client)
    response = client.post(
        f"/utility-connection/{connection['id']}/sync",
        data={"account_number": "acct-1"},
        follow_redirects=True,
    )

    assert customer["email"] == "owner@example.com"
    assert response.status_code == 200
    assert b"Utility history synced." in response.data
    assert app.count_imported_files("acct-1") == 1


def test_customer_can_withdraw_and_restore_utility_data_permission(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setenv("POWER_APP_SECRET", "authorization-test-secret")
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile(
        "acct-1",
        display_name="Allowed home",
        energy_company="Duke Energy Carolinas, LLC",
    )
    app.add_account_access_email(
        "acct-1",
        "owner@example.com",
        full_name="Home Owner",
        access_level="Manager",
    )
    authorize_account("acct-1", "owner@example.com")
    connection = app.save_utility_connection(
        "acct-1",
        {
            "provider_name": "Duke Energy Carolinas, LLC",
            "connection_label": "Main account",
            "access_method": "customer_api_key",
            "access_identifier": "https://utility.example.test/meter.xml",
            "access_secret": "customer-approved-key-1234",
        },
    )
    client = app.web_app.test_client()
    customer_sign_in(client)

    utility_page = client.get("/customer/import-permission", query_string={"account_number": "acct-1"})
    revoked = client.post(
        "/account/data-authorization/revoke",
        data={"account_number": "acct-1", "return_to": "/customer/utility?account_number=acct-1"},
        follow_redirects=True,
    )
    connection_after_revoke = app.list_utility_connections("acct-1")[0]
    authorization_after_revoke = app.get_customer_account_data_authorization("acct-1", int(customer["id"]))

    assert utility_page.status_code == 200
    assert b"Customer permission" in utility_page.data
    assert b"Withdraw permission" in utility_page.data
    assert revoked.status_code == 200
    assert b"Saved utility access details were removed" in revoked.data
    assert authorization_after_revoke["status"] == "revoked"
    assert connection_after_revoke["access_identifier"] == ""
    assert connection_after_revoke["secret_last4"] is None
    assert connection_after_revoke["status"] == "Authorization withdrawn"
    with pytest.raises(ValueError, match="Customer authorization is required"):
        app.sync_utility_connection("acct-1", int(connection["id"]))

    restored = client.post(
        "/account/data-authorization",
        data={
            "account_number": "acct-1",
            "confirm_data_authorization": "yes",
            "return_to": "/customer/utility?account_number=acct-1",
        },
        follow_redirects=True,
    )
    authorization_after_restore = app.get_customer_account_data_authorization("acct-1", int(customer["id"]))
    with app.get_db_connection() as conn:
        audit_actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_events WHERE actor_id = ? ORDER BY id",
                (customer["id"],),
            ).fetchall()
        ]

    assert restored.status_code == 200
    assert b"Permission to use this account&#39;s utility data is active" in restored.data
    assert authorization_after_restore["status"] == "active"
    assert "utility.authorization_revoked" in audit_actions
    assert "utility.authorization_granted" in audit_actions


def test_customer_can_connect_duke_with_helper_without_exposing_tokens(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile(
        "acct-1",
        display_name="Allowed home",
        energy_company="Duke Energy Carolinas, LLC",
    )
    app.add_account_access_email("acct-1", "owner@example.com", full_name="Home Owner", access_level="Manager")
    app.grant_account_data_authorization("acct-1", int(customer["id"]))
    authorization_flows = []

    def fake_authorization_flow():
        authorization_flows.append(1)
        return {
            "authorization_url": "https://login.duke-energy.com/authorize-test",
            "state": "state-value",
            "code_verifier": "pkce-verifier-value",
        }

    monkeypatch.setattr(app, "build_duke_authorization_flow", fake_authorization_flow)
    secret_payload = app.serialize_duke_oauth_secret(
        {
            "access_token": "access-token-value",
            "refresh_token": "refresh-token-value",
            "id_token": "id-token-value",
        },
        "acct-1",
    )

    def fake_exchange(authorization_code, code_verifier, expected_account_number):
        assert authorization_code == "duke-code-123"
        assert code_verifier == "pkce-verifier-value"
        assert expected_account_number == "acct-1"
        return {
            "duke_account_number": "acct-1",
            "meter_count": 1,
            "secret_payload": secret_payload,
        }

    monkeypatch.setattr(app, "exchange_duke_authorization_code", fake_exchange)

    client = app.web_app.test_client()
    customer_sign_in(client)
    response = client.get("/customer/utility", query_string={"account_number": "acct-1"})
    start_response = client.post(
        "/utility-connection/duke/start",
        data={
            "account_number": "acct-1",
            "return_to": "/customer/utility?account_number=acct-1",
        },
    )
    repeated_start_response = client.post(
        "/utility-connection/duke/start",
        data={"account_number": "acct-1", "return_to": "/customer/utility?account_number=acct-1"},
    )
    finish_response = client.post(
        "/utility-connection/duke/complete",
        data={
            "account_number": "acct-1",
            "authorization_code": "duke-code-123",
            "return_to": "/customer/utility?account_number=acct-1",
        },
        follow_redirects=True,
    )
    connections = app.list_utility_connections("acct-1")
    with app.get_db_connection() as conn:
        stored_secret = conn.execute(
            "SELECT secret_token FROM utility_connections WHERE id = ?",
            (connections[0]["id"],),
        ).fetchone()["secret_token"]

    assert response.status_code == 200
    # The helper is gone from the pages: no download, no code box, no Duke sign-in button.
    for path in ("/customer/utility", "/customer/automatic-updates", "/customer/get-history"):
        page = client.get(path, query_string={"account_number": "acct-1"}).data
        for gone in (b"Download the helper", b"Start Duke sign-in", b"One-time Duke code", b"/utility-connection/duke/start",
                     b"chrome://extensions", b"sign-in helper", app.DUKE_OAUTH_HELPER_DOWNLOAD_URL.encode()):
            assert gone not in page, (path, gone)
    automatic = client.get("/customer/automatic-updates", query_string={"account_number": "acct-1"}).data
    assert b"Automatic updates aren't available yet." in automatic and b"Upload a file" in automatic
    guide_page = client.get("/customer/get-history", query_string={"account_number": "acct-1"})
    assert b"Download your Duke history" in guide_page.data
    assert b"Open Duke Usage Details" in guide_page.data
    assert b"my-account/usage?tab=day" in guide_page.data
    assert b'data-selected-utility="duke"' in guide_page.data
    assert start_response.status_code == 302
    assert start_response.headers["Location"] == "https://login.duke-energy.com/authorize-test"
    assert repeated_start_response.headers["Location"] == start_response.headers["Location"]
    assert len(authorization_flows) == 1
    assert finish_response.status_code == 200
    assert b"Duke is connected" in finish_response.data
    assert connections[0]["access_method"] == app.DUKE_OAUTH_ACCESS_METHOD
    assert connections[0]["access_identifier"] == "Duke account ending CCT1"
    assert connections[0]["secret_last4"] is None
    assert "access-token-value" not in json.dumps(connections)
    assert "access-token-value" not in stored_secret
    assert json.loads(app.unseal_secret_value(stored_secret))["tokens"]["refresh_token"] == "refresh-token-value"


def test_duke_oauth_connection_uses_returning_id_on_postgres(monkeypatch):
    class FakeCursor:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class FakePostgresConnection:
        kind = "postgres"

        def __init__(self):
            self.queries = []
            self.committed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, query, params):
            self.queries.append((query, params))
            if "INSERT INTO utility_connections" in query:
                return FakeCursor({"id": 42})
            return FakeCursor(None)

        def commit(self):
            self.committed = True

    connection = FakePostgresConnection()
    monkeypatch.setattr(app, "get_db_connection", lambda: connection)
    monkeypatch.setattr(app, "get_or_create_account", lambda *_: {"id": 7, "energy_company": "Duke Energy"})
    monkeypatch.setattr(app, "parse_duke_oauth_secret", lambda *_: {"duke_account_number": "acct-1"})
    monkeypatch.setattr(app, "seal_secret_value", lambda *_: "sealed-secret")
    monkeypatch.setattr(app, "build_secret_hash", lambda *_: "secret-hash")
    monkeypatch.setattr(app, "list_utility_connections", lambda *_: [{"id": 42}])

    saved = app.save_duke_oauth_connection("acct-1", "secret-payload", "acct-1")

    assert saved["id"] == 42
    assert connection.committed
    insert_query, insert_values = next(
        (query, values)
        for query, values in connection.queries
        if "INSERT INTO utility_connections" in query
    )
    assert "RETURNING id" in insert_query
    assert insert_values[0] == 7
    assert insert_values[6] == "sealed-secret"


def test_failed_duke_connection_clears_pending_flow_and_logs_only_failure_stage(tmp_path, monkeypatch, caplog):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-1", energy_company="Duke Energy Progress, LLC")
    app.add_account_access_email("acct-1", "owner@example.com", access_level="Manager")
    app.grant_account_data_authorization("acct-1", int(customer["id"]))
    monkeypatch.setattr(
        app,
        "build_duke_authorization_flow",
        lambda: {
            "authorization_url": "https://login.duke-energy.com/authorize-test",
            "state": "state-value",
            "code_verifier": "pkce-verifier-value",
        },
    )
    monkeypatch.setattr(
        app,
        "exchange_duke_authorization_code",
        lambda *_: (_ for _ in ()).throw(RuntimeError("private-token-error")),
    )
    client = app.web_app.test_client()
    customer_sign_in(client)
    client.post("/utility-connection/duke/start", data={"account_number": "acct-1"})

    with caplog.at_level("INFO", logger=app.APP_LOGGER_NAME):
        response = client.post(
            "/utility-connection/duke/complete",
            data={"account_number": "acct-1", "authorization_code": "private-one-time-code"},
            follow_redirects=True,
        )

    with client.session_transaction() as customer_session:
        assert app.DUKE_OAUTH_PENDING_SESSION_KEY not in customer_session
    assert response.status_code == 200
    assert b"Duke could not complete this connection" in response.data
    assert b"private-token-error" not in response.data
    assert "utility.duke_connection_completion_failed" in caplog.text
    assert "duke_exchange" in caplog.text
    assert "private-one-time-code" not in caplog.text
    assert "private-token-error" not in caplog.text


def test_duke_account_match_accepts_leading_zero_only_when_unambiguous():
    accounts = {"26383591807": {"accountNumber": "26383591807"}}
    assert app.select_duke_account(accounts, "026383591807")[0] == "26383591807"
    assert not app.duke_account_numbers_match("026383591807", "026383591808")
    assert not app.duke_account_numbers_match("ACCT-01", "ACCT-1")

    accounts["026383591807"] = {"accountNumber": "026383591807"}
    with pytest.raises(ValueError, match="More than one Duke account"):
        app.select_duke_account(accounts, "026383591807")


def test_duke_sign_in_reuses_only_current_flow_for_same_account():
    pending = {
        "account_number": "acct-1",
        "started_at": app.timestamp_now(),
        "authorization_url": "https://login.duke-energy.com/authorize?state=one",
    }
    assert app.reusable_duke_authorization_url(pending, "acct-1") == pending["authorization_url"]
    assert app.reusable_duke_authorization_url(pending, "acct-2") is None
    assert app.reusable_duke_authorization_url({**pending, "authorization_url": "https://other.example/authorize"}, "acct-1") is None
    expired = (datetime.now() - timedelta(minutes=app.DUKE_OAUTH_EXPIRY_MINUTES + 1)).isoformat()
    assert app.reusable_duke_authorization_url({**pending, "started_at": expired}, "acct-1") is None


def test_duke_connection_rejects_expired_sign_in_flow(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-1", energy_company="Duke Energy Progress, LLC")
    app.add_account_access_email("acct-1", "owner@example.com", access_level="Manager")
    app.grant_account_data_authorization("acct-1", int(customer["id"]))
    monkeypatch.setattr(
        app,
        "exchange_duke_authorization_code",
        lambda *args: pytest.fail("expired flows must not exchange a code"),
    )

    client = app.web_app.test_client()
    customer_sign_in(client)
    with client.session_transaction() as session_state:
        session_state[app.DUKE_OAUTH_PENDING_SESSION_KEY] = {
            "account_number": "acct-1",
            "code_verifier": "pkce-verifier-value",
            "state": "state-value",
            "started_at": (datetime.now() - timedelta(minutes=11)).isoformat(timespec="seconds"),
        }
    response = client.post(
        "/utility-connection/duke/complete",
        data={"account_number": "acct-1", "authorization_code": "duke-code-123"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b"sign-in code has expired" in response.data
    assert app.list_utility_connections("acct-1") == []


def test_duke_meter_usage_combines_meters_and_sync_is_idempotent(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.save_account_profile("acct-1", energy_company="Duke Energy Progress, LLC")
    authorize_account("acct-1")
    original_secret = app.serialize_duke_oauth_secret(
        {
            "access_token": "old-access-token",
            "refresh_token": "old-refresh-token",
            "id_token": "old-id-token",
        },
        "acct-1",
    )
    refreshed_secret = app.serialize_duke_oauth_secret(
        {
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "id_token": "new-id-token",
        },
        "acct-1",
    )
    connection = app.save_duke_oauth_connection("acct-1", original_secret, "acct-1")
    eastern = app.tz.gettz("America/New_York")
    first_hour = datetime(2026, 9, 19, 1, 0, tzinfo=eastern)
    readings = {}
    app.merge_duke_meter_usage(readings, {first_hour: {"energy": 1.25}}, eastern)
    app.merge_duke_meter_usage(
        readings,
        {
            first_hour: {"energy": 0.75},
            first_hour + timedelta(hours=1): {"energy": 0.5},
        },
        eastern,
    )
    combined_frame = app.build_duke_usage_frame({moment: energy for moment, energy in readings.values()})

    def fake_fetch(connection_for_sync):
        assert connection_for_sync["access_method"] == app.DUKE_OAUTH_ACCESS_METHOD
        return {
            "frame": combined_frame,
            "secret_payload": refreshed_secret,
            "duke_account_number": "acct-1",
            "meter_count": 2,
            "start_date": first_hour,
            "end_date": first_hour + timedelta(days=1),
        }

    monkeypatch.setattr(app, "fetch_duke_usage", fake_fetch)
    first_sync = app.sync_utility_connection("acct-1", int(connection["id"]))
    second_sync = app.sync_utility_connection("acct-1", int(connection["id"]))
    stored_connection = app.load_utility_connection_for_sync("acct-1", int(connection["id"]))
    stored_payload = app.parse_duke_oauth_secret(str(stored_connection["access_secret"]))

    assert list(combined_frame["wh"]) == [2000.0, 500.0]
    assert first_sync["added_count"] == 2
    assert first_sync["already_present_count"] == 0
    assert second_sync["added_count"] == 0
    assert second_sync["already_present_count"] == 2
    assert stored_payload["tokens"]["refresh_token"] == "new-refresh-token"
    assert len(app.load_intervals_from_db("acct-1")) == 2


def test_account_page_filters_by_name_or_address_and_paginates(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    for index in range(25):
        account_number = f"acct-{index:02d}"
        app.save_account_profile(account_number, display_name=f"Customer {index:02d}")
        app.save_household_profile(
            account_number,
            {
                "address": f"{index} Oak Street",
                "occupant_count": "",
                "year_built": "",
                "square_footage": "",
                "heating_system": "",
                "cooling_system": "",
                "water_heater": "",
                "notes": "",
            },
        )
    app.save_household_profile(
        "acct-17",
        {
            "address": "17 Pine Commission Road",
            "occupant_count": "",
            "year_built": "",
            "square_footage": "",
            "heating_system": "",
            "cooling_system": "",
            "water_heater": "",
            "notes": "",
        },
    )

    first_page = app.list_account_page(page=1, per_page=10)
    search_page = app.list_account_page(search="pine", page=1, per_page=10)

    assert len(first_page["accounts"]) == 10
    assert first_page["total"] == 25                        # Only the accounts that were saved.
    assert first_page["has_next"] is True
    assert search_page["total"] == 1
    assert search_page["accounts"][0]["account_number"] == "acct-17"
    assert search_page["accounts"][0]["address"] == "17 Pine Commission Road"


def test_staff_land_on_an_account_with_readings_not_the_empty_placeholder(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.save_account_profile("acct-empty", display_name="Empty")
    account = app.load_account("acct-busy")
    with app.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO interval_readings (account_id, start_epoch, duration_s, wh, source_path, imported_at) VALUES (?, ?, ?, ?, ?, ?)",
            (account["id"], 1_700_000_000, 900, 250.0, "test.csv", "2026-01-01T00:00:00Z"),
        )
        conn.commit()

    assert app.choose_staff_account_number(None) == "acct-busy"
    assert app.choose_staff_account_number("acct-empty") == "acct-empty"
    with app.web_app.test_request_context("/"):
        app.choose_staff_account_number("acct-empty")
        assert app.choose_staff_account_number(None) == "acct-empty"


def test_signed_in_customer_can_add_another_electric_account(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-first", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)

    assert client.get("/accounts/add").headers["Location"].endswith("/signup")
    page = client.get("/signup")
    assert page.status_code == 200
    assert b"Add an electric account." in page.data
    assert b"Add account and continue to payment" in page.data
    assert b'type="email"' not in page.data

    response = client.post(
        "/signup",
        data={
            "email": "someone-else@example.com",  # Ignored: the new account joins the signed-in login.
            "full_name": "Someone Else",
            "account_number": "acct-second",
            "address": "9 Oak St Charlotte NC",
            "zip_code": "28205",
            "accept_policies": "yes",
            "confirm_account_authority": "yes",
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/customer")
    assert app.get_customer_user_by_email("someone-else@example.com") is None
    assert app.get_customer_account_access("owner@example.com", "acct-second")["access_level"] == "Manager"
    assert app.choose_customer_account_number("owner@example.com") == "acct-second"
    dashboard = client.get(response.headers["Location"])
    assert dashboard.status_code == 200
    assert b"Add electric account" in dashboard.data


def test_customer_signup_creates_login_and_account_access(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.post(
        "/signup",
        data={
            "full_name": "Home Owner",
            "email": "owner@example.com",
            "password": "customer-password-123",
            "account_number": "duke-123",
            "address": "123 Main St Charlotte NC",
            "zip_code": "28205",
            "accept_policies": "yes",
            "confirm_account_authority": "yes",
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/customer")
    customer = app.get_customer_user_by_email("owner@example.com")
    assert customer["email"] == "owner@example.com"
    with pytest.raises(ValueError):
        app.authenticate_customer_user("owner@example.com", "customer-password-123")
    account = app.find_account("duke-123")
    assert account["energy_company"] == "Duke Energy Progress, LLC"
    access = app.list_account_access_emails("duke-123")
    assert access[0]["email"] == "owner@example.com"
    assert access[0]["access_level"] == "Manager"
    customer = app.get_customer_user_by_email("owner@example.com")
    authorization = app.get_customer_account_data_authorization("duke-123", int(customer["id"]))
    with app.get_db_connection() as conn:
        policy = conn.execute(
            "SELECT * FROM customer_policy_acceptances WHERE customer_user_id = ?",
            (customer["id"],),
        ).fetchone()
        audit_actions = {
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_events WHERE actor_id = ?",
                (customer["id"],),
            ).fetchall()
        }

    assert policy["terms_version"] == app.CURRENT_TERMS_VERSION
    assert policy["privacy_version"] == app.CURRENT_PRIVACY_VERSION
    assert len(policy["remote_hash"]) == 64
    assert len(policy["user_agent_hash"]) == 64
    assert authorization["active"] is True
    assert authorization["authorization_scope"] == app.UTILITY_AUTHORIZATION_SCOPE
    assert {"customer.policy_accepted", "utility.authorization_granted"} <= audit_actions

    dashboard = client.get("/customer")

    assert dashboard.status_code == 200
    assert b"Your energy history" in dashboard.data
    assert b"billing &amp; privacy" in dashboard.data
    assert b"Upload" in dashboard.data
    assert b"Commission access" not in dashboard.data

    account_page = client.get("/customer/account")
    assert account_page.status_code == 200
    assert b"Duke Energy Progress, LLC" in account_page.data


def test_customer_signup_requires_policy_and_account_authority_confirmations(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    signup_data = {
        "full_name": "Home Owner",
        "email": "owner@example.com",
        "password": "customer-password-123",
        "account_number": "duke-consent",
        "address": "123 Main St Charlotte NC",
        "zip_code": "28205",
    }

    missing_policies = client.post(
        "/signup",
        data={**signup_data, "confirm_account_authority": "yes"},
    )
    missing_authority = client.post(
        "/signup",
        data={**signup_data, "accept_policies": "yes"},
    )
    with app.get_db_connection() as conn:
        customer_count = conn.execute(
            "SELECT COUNT(*) AS count FROM customer_users WHERE email = ?",
            ("owner@example.com",),
        ).fetchone()["count"]

    assert missing_policies.status_code == 200
    assert b"Agree to the Terms and Privacy Notice" in missing_policies.data
    assert missing_authority.status_code == 200
    assert b"Confirm that you are allowed to manage this electric account" in missing_authority.data
    assert int(customer_count) == 0


def test_customer_signup_keeps_entered_values_on_validation_error(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.post(
        "/signup",
        data={
            "full_name": "Home Owner",
            "email": "owner@example.com",
            "password": "ignored",
            "account_number": "",
            "energy_company": "BLUE RIDGE EMC",
            "meter_value": "Meter-99",
            "address": "123 Main St Charlotte NC",
            "zip_code": "28205",
            "plan_id": "home",
            "accept_policies": "yes",
            "confirm_account_authority": "yes",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b"Enter the electric account number." in response.data
    assert b'value="Home Owner"' in response.data
    assert b'value="owner@example.com"' in response.data
    assert b'name="account_number"' in response.data
    assert b'<option value="BLUE RIDGE EMC" selected>' in response.data
    assert b'value="Meter-99"' in response.data
    assert b'value="123 Main St Charlotte NC"' in response.data
    assert b'value="28205"' in response.data
    assert b'value="home"' in response.data
    assert b"checked" in response.data
    assert b'value="short"' not in response.data


def test_customer_signup_cannot_claim_an_existing_electric_account(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("duke-registered", display_name="Existing household")
    client = app.web_app.test_client()

    response = client.post(
        "/signup",
        data={
            "full_name": "Unknown Person",
            "email": "unknown@example.com",
            "password": "customer-password-123",
            "account_number": "duke-registered",
            "address": "123 Main St Charlotte NC",
            "zip_code": "28205",
            "accept_policies": "yes",
            "confirm_account_authority": "yes",
        },
        follow_redirects=True,
    )
    with app.get_db_connection() as conn:
        user_count = conn.execute(
            "SELECT COUNT(*) AS count FROM customer_users WHERE email = ?",
            ("unknown@example.com",),
        ).fetchone()["count"]

    assert response.status_code == 200
    assert b"already registered" in response.data
    assert int(user_count) == 0


def test_customer_signup_rolls_back_every_record_when_account_creation_fails(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    def fail_account_creation(*args, **kwargs):
        raise RuntimeError("simulated account write failure")

    monkeypatch.setattr(app, "get_or_create_account", fail_account_creation)
    with pytest.raises(RuntimeError, match="simulated account write failure"):
        app.create_customer_signup(
            email="rollback@example.com",
            full_name="Rollback Customer",
            password="customer-password-123",
            account_number="rollback-account",
            energy_company="Duke Energy Progress, LLC",
            plan_id="home",
            household_form={"address": "123 Main Street", "zip_code": "28205"},
            accept_policies=True,
            confirm_account_authority=True,
        )
    with app.get_db_connection() as conn:
        user_count = conn.execute(
            "SELECT COUNT(*) AS count FROM customer_users WHERE email = ?",
            ("rollback@example.com",),
        ).fetchone()["count"]
        account_count = conn.execute(
            "SELECT COUNT(*) AS count FROM accounts WHERE account_number = ?",
            ("rollback-account",),
        ).fetchone()["count"]

    assert int(user_count) == 0
    assert int(account_count) == 0


def test_account_forms_keep_zip_lookup_and_allow_manual_provider_names(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    sign_in(client)
    app.save_account_profile("acct-1", display_name="Maple Street")
    home = client.get("/account")
    signup = client.get("/signup")

    assert home.status_code == 200
    assert signup.status_code == 200
    assert b"Matched electric company" in home.data
    assert b"Matched electric company" not in signup.data
    assert b"Service ZIP code" in home.data
    assert b"Service ZIP code" in signup.data
    assert b"supported utility list" in home.data
    assert b"See supported companies" in signup.data
    assert b'name="energy_company"' in home.data
    assert b'name="energy_company"' in signup.data
    assert b'name="meter_value"' in home.data
    assert b'name="meter_value"' in signup.data
    for response in (home, signup):
        document = lxml_html.fromstring(response.data)
        assert not document.xpath('//input[@name="energy_company"]')
        assert document.xpath('//select[@name="energy_company"]//option[@value="NYSEG"]')
    assert b"Home name" not in home.data
    assert b"Home name" not in signup.data


def test_customer_forms_and_server_reject_invalid_field_values(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    signup = lxml_html.fromstring(client.get("/signup").data)
    assert signup.xpath('//input[@name="email" and @type="email" and @maxlength="254"]')
    assert signup.xpath('//input[@name="full_name" and @maxlength="120"]')
    assert signup.xpath('//input[@name="zip_code" and @pattern="[0-9]{5}(-[0-9]{4})?"]')
    assert signup.xpath('//input[@name="address" and @maxlength="300"]')

    with pytest.raises(ValueError, match="valid email"):
        app.clean_email("not an email")
    with pytest.raises(ValueError, match="Enter the name"):
        app.create_customer_signup(
            email="missing-name@example.com",
            full_name="",
            password="customer-password-123",
            account_number="missing-name-account",
            energy_company="Duke Energy",
            plan_id="home",
            household_form={"address": "123 Main Street", "zip_code": "28205"},
            accept_policies=True,
            confirm_account_authority=True,
        )
    with pytest.raises(ValueError, match="electric account number"):
        app.clean_account_number("account\x00number")
    with pytest.raises(ValueError, match="service address"):
        app.clean_household_profile_values({"address": "x" * 301}, require_address=True)
    with pytest.raises(ValueError, match="occupancy"):
        app.clean_household_profile_values({"occupant_count": "2.5"})
    with pytest.raises(ValueError, match="occupancy between"):
        app.clean_household_profile_values({"occupant_count": "101"})
    with pytest.raises(ValueError, match="square footage between"):
        app.clean_household_profile_values({"square_footage": "1000001"})
    with pytest.raises(ValueError, match="not in the future"):
        app.save_account_profile("future-reference", baseline_date="2999-01-01")


def test_supported_utilities_page_lists_every_verified_download_guide(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    response = app.web_app.test_client().get("/utilities")

    assert response.status_code == 200
    document = lxml_html.fromstring(response.data)
    assert b"Green Button Alliance" in response.data
    assert len(document.xpath('//article[contains(@class, "hew-card")]')) == len(app.UTILITY_DOWNLOAD_GUIDES)
    for guide in app.UTILITY_DOWNLOAD_GUIDES:
        assert guide.provider in document.text_content()


def test_account_profile_stores_and_searches_energy_company(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    account = app.save_account_profile(
        "acct-1",
        energy_company="Duke Energy Progress, LLC",
        baseline_date="2024-01-02",
    )
    page = app.list_account_page(search="progress")

    assert account["energy_company"] == "Duke Energy Progress, LLC"
    assert page["total"] == 1
    assert page["accounts"][0]["account_number"] == "acct-1"


def test_account_save_accepts_listed_provider_meter_and_rename(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("acct-old", display_name="Main house", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-old", {"address": "1 Main Street", "zip_code": "27601"})
    authorize_account("acct-old", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)

    response = client.post(
        "/account",
        data={
            "original_account_number": "acct-old",
            "account_number": "acct-new",
            "display_name": "Main house",
            "energy_company": "Xcel Energy",
            "meter_value": "Meter-42",
            "address": "2 New Street",
            "zip_code": "98052",
            "baseline_date": "2024-01-02",
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "acct-new" in response.headers["Location"]
    assert app.find_account("acct-old") is None
    updated = app.find_account("acct-new")
    assert updated["energy_company"] == "Xcel Energy"
    assert updated["meter_value"] == "Meter-42"
    assert app.load_household_profile("acct-new")["address"] == "2 New Street"
    assert app.customer_has_account_access("owner@example.com", "acct-new") is True


def test_account_save_matches_provider_from_service_zip_when_manual_provider_is_blank(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch, company="Duke Energy Carolinas, LLC")
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    sign_in(client)

    response = client.post(
        "/account",
        data={
            "account_number": "acct-new",
            "energy_company": "",
            "address": "123 Main Street, Charlotte, NC",
            "zip_code": "28205",
            "baseline_date": "",
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert app.find_account("acct-new")["energy_company"] == "Duke Energy Carolinas, LLC"
    assert app.load_household_profile("acct-new")["zip_code"] == "28205"


def test_history_import_keeps_zip_matched_provider_when_request_is_tampered(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    stub_utility_lookup(monkeypatch, company="Duke Energy Progress, LLC")
    authorize_account("acct-1")
    app.save_account_profile("acct-1", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-1", {"address": "1 E Edenton St", "zip_code": "27601"})
    client = app.web_app.test_client()
    sign_in(client)

    response = client.post(
        "/analyze",
        data={
            "account_number": "acct-1",
            "energy_company": "",
            "xml_file": (BytesIO(FIXTURE.read_bytes()), "history.xml"),
        },
        content_type="multipart/form-data",
    )

    response = finish_import(client, response)
    assert response.status_code == 200
    assert app.find_account("acct-1")["energy_company"] == "Duke Energy Progress, LLC"


def test_api_history_import_keeps_zip_matched_provider_when_request_is_tampered(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    stub_utility_lookup(monkeypatch, company="Duke Energy Progress, LLC")
    authorize_account("acct-1")
    app.save_account_profile("acct-1", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-1", {"address": "1 E Edenton St", "zip_code": "27601"})
    input_path = app.INPUT_DIR / "history.xml"
    input_path.write_bytes(FIXTURE.read_bytes())
    client = app.web_app.test_client()
    sign_in(client)

    response = client.post(
        "/api/analyze",
        json={
            "account_number": "acct-1",
            "energy_company": "",
            "input_file": input_path.name,
        },
    )

    assert response.status_code == 200
    assert app.find_account("acct-1")["energy_company"] == "Duke Energy Progress, LLC"


def test_utility_connection_uses_account_provider_instead_of_submitted_provider(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("acct-1", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-1", {"address": "1 Main Street", "zip_code": "27601"})
    authorize_account("acct-1")
    client = app.web_app.test_client()
    sign_in(client)

    response = client.post(
        "/utility-connection",
        data={
            "account_number": "acct-1",
            "provider_name": "Town of Apex",
            "connection_label": "Main account",
            "access_method": "utility_authorization",
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert app.list_utility_connections("acct-1")[0]["provider_name"] == "Duke Energy Progress, LLC"


def test_staff_cannot_save_utility_connection_without_customer_permission(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("acct-1", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-1", {"address": "1 Main Street", "zip_code": "27601"})
    client = app.web_app.test_client()
    sign_in(client)

    response = client.post(
        "/utility-connection",
        data={
            "account_number": "acct-1",
            "connection_label": "Main account",
            "access_method": "utility_authorization",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b"Customer authorization is required" in response.data
    assert app.list_utility_connections("acct-1") == []


def test_public_utility_lookup_endpoint_returns_matched_company(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch, company="Duke Energy Carolinas, LLC")
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get(
        "/api/utility-by-zip",
        query_string={"zip_code": "28205", "address": "123 Main Street"},
    )

    assert response.status_code == 200
    assert response.get_json()["energy_company"] == "Duke Energy Carolinas, LLC"


def test_setup_sections_are_separate_menu_pages(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    sign_in(client)
    app.save_account_profile("acct-1", display_name="Maple Street")
    review = client.get("/")

    assert review.status_code == 200
    assert b"Review" in review.data
    assert b"Customer" in review.data
    assert b"People" in review.data
    assert b"Utility" in review.data
    assert b"Inventory" in review.data
    assert b"History" in review.data
    assert b"Team</span>" in review.data and b">Admin<" in review.data
    assert b"Invite staff member" not in review.data
    assert b"People with account access" not in review.data
    assert b"Utility data connection" not in review.data
    assert b"House load list" not in review.data
    assert b"Files that work today" not in review.data

    pages = {
        "/admin/team": b"Invite staff member",
        "/account": b"Matched electric company",
        "/people": b"People with account access",
        "/utility": b"Keep the data source clear.",
        "/inventory": b"All in use at once",
        "/history": b"Files that work today",
    }
    for path, expected_text in pages.items():
        response = client.get(path)
        assert response.status_code == 200
        assert expected_text in response.data

    inventory = client.get("/inventory")
    assert b'datalist id="common-loads"' in inventory.data
    assert b'value="Refrigerator"' in inventory.data
    assert b'value="Stove light"' in inventory.data
    assert b'value="Electric stove or range"' in inventory.data
    assert b'data-watts="150"' in inventory.data


def test_customer_account_page_only_lists_accessible_accounts_and_filters(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    for index in range(25):
        account_number = f"acct-{index:02d}"
        app.save_account_profile(account_number, display_name=f"Customer {index:02d}")
        app.save_household_profile(
            account_number,
            {
                "address": f"{index} Oak Street",
                "occupant_count": "",
                "year_built": "",
                "square_footage": "",
                "heating_system": "",
                "cooling_system": "",
                "water_heater": "",
                "notes": "",
            },
        )
        if index < 18:
            app.add_account_access_email(account_number, "owner@example.com")
    app.save_household_profile(
        "acct-17",
        {
            "address": "17 Pine Commission Road",
            "occupant_count": "",
            "year_built": "",
            "square_footage": "",
            "heating_system": "",
            "cooling_system": "",
            "water_heater": "",
            "notes": "",
        },
    )

    page = app.list_customer_account_page("owner@example.com", page=1, per_page=10)
    search_page = app.list_customer_account_page("owner@example.com", search="pine", page=1, per_page=10)

    assert page["total"] == 18
    assert len(page["accounts"]) == 10
    assert page["has_next"] is True
    assert search_page["total"] == 1
    assert search_page["accounts"][0]["account_number"] == "acct-17"

    client = app.web_app.test_client()
    customer_sign_in(client)
    dashboard = client.get("/customer/account", query_string={"account_search": "pine"})

    assert dashboard.status_code == 200
    assert b"17 Pine Commission Road" in dashboard.data
    assert b"24 Oak Street" not in dashboard.data


def test_customer_administration_manages_account_access(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-admin", display_name="Admin home")
    app.add_account_access_email("acct-admin", "owner@example.com", full_name="Home Owner", access_level="Manager")

    client = app.web_app.test_client()
    customer_sign_in(client)

    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.EMAIL_OUTBOX.clear()
    page = client.get("/customer/admin", query_string={"account_number": "acct-admin"})
    assert page.status_code == 200
    assert b"Administration" in page.data
    assert b"People with access to this account" in page.data
    assert b"Add account access" in page.data

    added = client.post(
        "/customer/account-access",
        data={
            "account_number": "acct-admin",
            "email": "jeff.thomas@psncuc.gov",
            "full_name": "Jeff Thomas",
            "access_level": "Viewer",
            "return_to": "/customer/admin?account_number=acct-admin",
        },
        follow_redirects=False,
    )
    assert added.status_code == 302
    assert added.headers["Location"].endswith("/customer/admin?account_number=acct-admin")
    assert app.get_customer_account_access("jeff.thomas@psncuc.gov", "acct-admin")["access_level"] == "Viewer"
    invite = [mail for mail in app.EMAIL_OUTBOX if mail["recipient"] == "jeff.thomas@psncuc.gov"][-1]
    assert invite["subject"] == "You have access to a Home Energy Watch account"
    assert "Home Owner gave you Viewer access to electric account acct-admin" in invite["text_body"]
    assert "token=" not in invite["text_body"]


def test_customer_viewer_cannot_manage_account_access(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("viewer@example.com", "Account Viewer", "customer-password-123")
    app.save_account_profile("acct-view-admin", display_name="View-only home")
    app.add_account_access_email("acct-view-admin", "viewer@example.com", access_level="Viewer")

    client = app.web_app.test_client()
    customer_sign_in(client, "viewer@example.com")
    page = client.get("/customer/admin", query_string={"account_number": "acct-view-admin"})
    response = client.post(
        "/customer/account-access",
        data={
            "account_number": "acct-view-admin",
            "email": "another@example.com",
            "full_name": "Another Person",
            "access_level": "Viewer",
        },
        follow_redirects=False,
    )

    assert page.status_code == 200
    assert b"Manager access is required" in page.data
    assert response.status_code == 403
    assert app.get_customer_account_access("another@example.com", "acct-view-admin") is None


def test_customer_cannot_access_unshared_account_data(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-1", display_name="Allowed home")
    app.save_account_profile("acct-2", display_name="Other home")
    app.add_account_access_email("acct-1", "owner@example.com")

    client = app.web_app.test_client()
    customer_sign_in(client)
    response = client.get(
        "/api/day-detail",
        query_string={"account_number": "acct-2", "date": "2024-01-01"},
    )

    assert response.status_code == 403


def test_viewer_can_read_account_but_cannot_change_it(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("viewer@example.com", "Account Viewer", "customer-password-123")
    app.save_account_profile("acct-view", display_name="View-only home", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-view", {"address": "1 Read Only Lane", "zip_code": "27601"})
    app.add_account_access_email("acct-view", "viewer@example.com", access_level="Viewer")
    client = app.web_app.test_client()
    customer_sign_in(client, "viewer@example.com")

    page = client.get("/customer/utility-account", query_string={"account_number": "acct-view"})
    account_change = client.post(
        "/account",
        data={
            "original_account_number": "acct-view",
            "account_number": "acct-new",
            "energy_company": "Metro Electric Cooperative",
            "meter_value": "Meter-13",
            "address": "2 Changed Lane",
            "zip_code": "27601",
        },
    )
    inventory_change = client.post(
        "/load-items",
        data={
            "account_number": "acct-view",
            "label": "Unauthorized load",
            "quantity": "1",
            "watts_each": "100",
        },
    )

    assert page.status_code == 200
    assert b"view-only access" in page.data
    assert b"disabled" in page.data
    assert account_change.status_code == 403
    assert inventory_change.status_code == 403
    assert app.load_household_profile("acct-view")["address"] == "1 Read Only Lane"
    assert app.find_account("acct-view")["meter_value"] == ""
    assert app.list_load_items("acct-view") == []


def test_billing_plans_do_not_publish_unapproved_prices(monkeypatch):
    monkeypatch.delenv("POWER_BILLING_ENABLED", raising=False)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_stale")
    monkeypatch.setenv("STRIPE_PRICE_HOME", "price_stale_home")
    plans = app.list_billing_plans()
    home = next(plan for plan in plans if plan["id"] == "home")

    monthly = next(plan for plan in plans if plan["id"] == "home-monthly")

    assert [plan["id"] for plan in plans] == ["home-monthly", "home"]
    assert (home["price_label"], home["unit_amount"], home["billing_interval"]) == ("$99.99 / year", 9999, "year")
    assert (monthly["price_label"], monthly["unit_amount"], monthly["billing_interval"]) == ("$9.99 / month", 999, "month")
    assert monthly["stripe_price_env"] == "STRIPE_PRICE_HOME_MONTHLY"
    assert home["account_limit"] == monthly["account_limit"] == 1
    assert home["payment_ready"] is False and monthly["payment_ready"] is False


def test_customer_signup_saves_selected_billing_plan(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.post(
        "/signup",
        data={
            "full_name": "Home Owner",
            "email": "owner@example.com",
            "password": "customer-password-123",
            "account_number": "duke-123",
            "display_name": "Main house",
            "address": "123 Main St Charlotte NC",
            "zip_code": "28205",
            "plan_id": "home",
            "accept_policies": "yes",
            "confirm_account_authority": "yes",
        },
        follow_redirects=False,
    )

    customer = app.get_customer_user_by_email("owner@example.com")
    billing = app.load_customer_billing(int(customer["id"]))

    assert response.status_code == 302
    assert billing["plan_id"] == "home"
    assert billing["status"] == "not_started"

    dashboard = client.get("/customer")
    assert b"billing &amp; privacy" in dashboard.data
    billing_page = client.get("/customer/billing")
    assert b"Online billing is not open yet" in billing_page.data


class FakeStripeCheckoutSession:
    calls = []
    retrieve_result = None

    @classmethod
    def create(cls, **kwargs):
        cls.calls.append(kwargs)
        return {
            "id": "cs_test_123",
            "url": "https://checkout.stripe.com/c/cs_test_123",
            "customer": "cus_123",
            "subscription": "sub_123",
        }

    @classmethod
    def retrieve(cls, session_id, expand=None):
        cls.calls.append({"retrieve": session_id, "expand": expand})
        return cls.retrieve_result or {
            "id": session_id,
            "customer": "cus_123",
            "subscription": {
                "id": "sub_123",
                "status": "active",
                "current_period_end": 1784505600,
            },
            "payment_intent": {"id": "pi_123", "charges": {"data": [{"receipt_url": "https://pay.stripe.com/receipts/test"}]}},
            "invoice": {"hosted_invoice_url": "https://pay.stripe.com/invoice/test"},
            "payment_status": "paid",
            "metadata": {"customer_user_id": "1", "plan_id": "home"},
        }


class FakeStripeBillingPortalSession:
    calls = []

    @classmethod
    def create(cls, **kwargs):
        cls.calls.append(kwargs)
        return {"url": "https://billing.stripe.com/p/session"}


class FakeStripeWebhook:
    event = None
    calls = []

    @classmethod
    def construct_event(cls, payload, signature, secret):
        cls.calls.append({"payload": payload, "signature": signature, "secret": secret})
        return cls.event


class FakeStripeCheckout:
    Session = FakeStripeCheckoutSession


class FakeStripePrice:
    retrieve_result = {"active": True, "unit_amount": 9999, "currency": "usd", "recurring": {"interval": "year", "interval_count": 1}, "livemode": False}

    @classmethod
    def retrieve(cls, _price_id):
        return cls.retrieve_result


class FakeStripeBillingPortal:
    Session = FakeStripeBillingPortalSession


class FakeStripeAccount:
    calls = []
    retrieve_result = {"id": "acct_1TEP6v39IosmExPF"}

    @classmethod
    def retrieve(cls):
        cls.calls.append({})
        return cls.retrieve_result


class FakeStripeCoupon:
    calls = []
    retrieve_result = None

    @classmethod
    def create(cls, **kwargs):
        cls.calls.append(kwargs)
        return {
            "id": "cpn_test_123",
            "percent_off": 100,
            "duration": "once",
            "metadata": kwargs.get("metadata") or {},
        }

    @classmethod
    def retrieve(cls, coupon_id):
        cls.calls.append({"retrieve": coupon_id})
        return cls.retrieve_result or {
            "id": coupon_id,
            "percent_off": 100,
            "duration": "once",
        }


class FakeStripePromotionCode:
    calls = []
    list_result = None
    create_result = None

    @classmethod
    def list(cls, **kwargs):
        cls.calls.append({"list": kwargs})
        return cls.list_result or {"data": []}

    @classmethod
    def create(cls, **kwargs):
        cls.calls.append({"create": kwargs})
        return cls.create_result or {
            "id": "promo_test_123",
            "code": kwargs.get("code"),
            "active": True,
            "livemode": False,
            "max_redemptions": kwargs.get("max_redemptions"),
            "times_redeemed": 0,
            "expires_at": kwargs.get("expires_at"),
            "promotion": kwargs.get("promotion"),
            "metadata": kwargs.get("metadata") or {},
        }


class FakeStripe:
    checkout = FakeStripeCheckout
    Price = FakeStripePrice
    billing_portal = FakeStripeBillingPortal
    Webhook = FakeStripeWebhook
    Account = FakeStripeAccount
    Coupon = FakeStripeCoupon
    PromotionCode = FakeStripePromotionCode
    api_key = None
    api_version = None


def install_fake_stripe(monkeypatch):
    FakeStripePrice.retrieve_result = {"active": True, "unit_amount": 9999, "currency": "usd", "recurring": {"interval": "year", "interval_count": 1}, "livemode": False}
    FakeStripeCheckoutSession.calls = []
    FakeStripeCheckoutSession.retrieve_result = None
    FakeStripeBillingPortalSession.calls = []
    FakeStripeWebhook.calls = []
    FakeStripeWebhook.event = None
    FakeStripeAccount.calls = []
    FakeStripeAccount.retrieve_result = {"id": "acct_1TEP6v39IosmExPF"}
    FakeStripeCoupon.calls = []
    FakeStripeCoupon.retrieve_result = None
    FakeStripePromotionCode.calls = []
    FakeStripePromotionCode.list_result = None
    FakeStripePromotionCode.create_result = None
    FakeStripe.api_key = None
    FakeStripe.api_version = None
    monkeypatch.setattr(app, "stripe", FakeStripe)
    monkeypatch.setenv("POWER_ENV", "test")
    monkeypatch.setenv("POWER_BILLING_ENABLED", "true")
    monkeypatch.setenv("STRIPE_ACCOUNT_ID", "acct_1TEP6v39IosmExPF")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_home_energy_watch")
    monkeypatch.setenv("STRIPE_PRICE_HOME", "price_home_123")
    monkeypatch.setenv("STRIPE_PRICE_REVIEW", "price_review_456")
    monkeypatch.setenv("STRIPE_API_VERSION", "2026-02-25.clover")


class FakePasskeyServer:
    def __init__(self):
        self.credential_data = app.AttestedCredentialData.create(
            app.Aaguid.NONE,
            b"credential-123",
            ES256.from_cryptography_key(ec.generate_private_key(ec.SECP256R1()).public_key()),
        )
        self.begin_calls = []
        self.complete_calls = []

    def register_begin(self, user, credentials=None, user_verification=None):
        self.begin_calls.append(
            {
                "mode": "register",
                "user": user,
                "credentials": credentials or [],
                "user_verification": user_verification,
            }
        )
        return (
            SimpleNamespace(
                public_key={
                    "rp": {"name": "Home Energy Watch", "id": "app.homeenergywatch.com"},
                    "user": {
                        "name": user.name,
                        "id": "MQ",
                        "displayName": user.display_name,
                    },
                    "challenge": "register-challenge",
                    "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
                }
            ),
            {"challenge": "register-challenge", "user_verification": user_verification},
        )

    def register_complete(self, state, response):
        self.complete_calls.append({"mode": "register", "state": state, "response": response})
        assert state["challenge"] == "register-challenge"
        return SimpleNamespace(credential_data=self.credential_data, counter=7)

    def authenticate_begin(self, credentials=None, user_verification=None):
        self.begin_calls.append(
            {
                "mode": "authenticate",
                "credentials": credentials or [],
                "user_verification": user_verification,
            }
        )
        return (
            SimpleNamespace(
                public_key={
                    "challenge": "login-challenge",
                    "rpId": "app.homeenergywatch.com",
                    "allowCredentials": [
                        {"type": "public-key", "id": "Y3JlZGVudGlhbC0x"},
                    ],
                }
            ),
            {"challenge": "login-challenge", "user_verification": user_verification},
        )

    def authenticate_complete(self, state, credentials, response):
        self.complete_calls.append(
            {"mode": "authenticate", "state": state, "credentials": credentials, "response": response}
        )
        assert state["challenge"] == "login-challenge"
        assert credentials
        return credentials[0]


def install_fake_passkeys(monkeypatch):
    server = FakePasskeyServer()
    monkeypatch.setattr(app, "build_passkey_server", lambda origin=None: server)
    monkeypatch.setattr(
        app.AuthenticationResponse,
        "from_dict",
        staticmethod(lambda payload: SimpleNamespace(response=SimpleNamespace(authenticator_data=SimpleNamespace(counter=9, is_user_verified=lambda: True)))),
    )
    return server


def test_customer_checkout_rejects_monthly_price(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    install_fake_stripe(monkeypatch)
    customer = app.create_customer_user("owner@example.com", "Owner")
    authorize_account("duke-checkout", email="owner@example.com")
    FakeStripePrice.retrieve_result = {
        "active": True, "unit_amount": 1900, "currency": "usd",
        "recurring": {"interval": "month", "interval_count": 1}, "livemode": False,
    }
    monkeypatch.setenv("STRIPE_PRICE_HOME_MONTHLY", "price_home_monthly")
    with pytest.raises(ValueError, match="Home Watch Yearly price is not configured"):
        app.create_customer_checkout_session(customer, "home", "https://app.homeenergywatch.com", "duke-checkout")
    with pytest.raises(ValueError, match="Home Watch Monthly price is not configured"):
        app.create_customer_checkout_session(customer, "home-monthly", "https://app.homeenergywatch.com", "duke-checkout")
    assert FakeStripeCheckoutSession.calls == []
    FakeStripePrice.retrieve_result = {**FakeStripePrice.retrieve_result, "unit_amount": 999}
    app.create_customer_checkout_session(customer, "home-monthly", "https://app.homeenergywatch.com", "duke-checkout")
    assert len(FakeStripeCheckoutSession.calls) == 1


def test_customer_checkout_redirects_to_stripe_checkout_session(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    authorize_account("duke-checkout", email="owner@example.com")
    app.record_customer_plan_selection(int(customer["id"]), "home")

    client = app.web_app.test_client()
    customer_sign_in(client)
    response = client.post("/billing/checkout", data={"plan_id": "home"}, follow_redirects=False)
    billing = app.load_customer_billing(int(customer["id"]))
    checkout_call = FakeStripeCheckoutSession.calls[0]

    assert response.status_code == 302
    assert response.headers["Location"] == "https://checkout.stripe.com/c/cs_test_123"
    assert checkout_call["line_items"] == [{"price": "price_home_123", "quantity": 1}]
    assert checkout_call["allow_promotion_codes"] is True
    assert checkout_call["subscription_data"]["metadata"]["project_name"] == "Home Energy Watch"
    assert billing["checkout_session_id"] == "cs_test_123"
    assert billing["stripe_customer_id"] == "cus_123"
    assert billing["stripe_subscription_id"] == "sub_123"
    assert billing["stripe_payment_reference"] == "cs_test_123"
    assert billing["status"] == "checkout_started"


def test_customer_checkout_stays_closed_without_pricing_approval(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("POWER_BILLING_ENABLED", "false")
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")

    with pytest.raises(ValueError, match="Online payment is not open yet"):
        app.create_customer_checkout_session(customer, "home", "https://app.homeenergywatch.com")
    assert FakeStripeCheckoutSession.calls == []


def test_stripe_checkout_requires_secret_key(monkeypatch):
    monkeypatch.setattr(app, "stripe", FakeStripe)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    try:
        app.configure_stripe()
    except ValueError as exc:
        assert str(exc) == "Payment is not connected yet."
    else:
        raise AssertionError("Stripe checkout was accepted without a backend secret key")


def test_stripe_webhook_updates_customer_subscription(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_home_energy_watch")
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    account = authorize_account("duke-webhook", email="owner@example.com")
    app.record_customer_plan_selection(int(customer["id"]), "home", account_id=int(account["id"]))
    FakeStripeWebhook.event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_123",
                "customer": "cus_123",
                "subscription": "sub_123",
                "payment_status": "paid",
                "metadata": {
                    "customer_user_id": str(customer["id"]),
                    "account_id": str(account["id"]),
                    "plan_id": "home",
                },
            }
        },
    }

    client = app.web_app.test_client()
    response = client.post(
        "/stripe/webhook",
        data=b'{"id":"evt_123"}',
        headers={"Stripe-Signature": "t=123,v1=test"},
    )
    billing = app.load_customer_billing(int(customer["id"]))

    assert response.status_code == 200
    assert FakeStripeWebhook.calls[0]["secret"] == "whsec_test_home_energy_watch"
    assert billing["stripe_customer_id"] == "cus_123"
    assert billing["stripe_subscription_id"] == "sub_123"
    assert billing["checkout_session_id"] == "cs_test_123"
    assert billing["stripe_payment_reference"] == "cs_test_123"
    assert billing["status"] == "active"


def test_billing_success_refreshes_stripe_receipt(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    account = authorize_account("duke-receipt", email="owner@example.com")
    app.upsert_customer_billing(
        int(customer["id"]),
        "home",
        "checkout_started",
        account_id=int(account["id"]),
        checkout_session_id="cs_test_123",
    )

    client = app.web_app.test_client()
    customer_sign_in(client)
    response = client.get("/billing/success", query_string={"session_id": "cs_test_123"}, follow_redirects=False)
    billing = app.load_customer_billing(int(customer["id"]))

    assert response.status_code == 302
    assert FakeStripeCheckoutSession.calls[0]["retrieve"] == "cs_test_123"
    assert billing["status"] == "active"
    assert billing["stripe_payment_intent_id"] == "pi_123"
    assert billing["stripe_payment_reference"] == "pi_123"
    assert billing["stripe_receipt_url"] == "https://pay.stripe.com/invoice/test"
    assert billing["stripe_amount_total"] is None


def test_stripe_webhook_marks_zero_dollar_checkout_active(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_home_energy_watch")
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    account = authorize_account("duke-free", email="owner@example.com")
    app.record_customer_plan_selection(int(customer["id"]), "home", account_id=int(account["id"]))
    FakeStripeWebhook.event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_free",
                "customer": "cus_123",
                "subscription": "sub_123",
                "payment_status": "no_payment_required",
                "amount_total": 0,
                "currency": "usd",
                "metadata": {
                    "customer_user_id": str(customer["id"]),
                    "account_id": str(account["id"]),
                    "plan_id": "home",
                },
            }
        },
    }

    client = app.web_app.test_client()
    response = client.post(
        "/stripe/webhook",
        data=b'{"id":"evt_123"}',
        headers={"Stripe-Signature": "t=123,v1=test"},
    )
    billing = app.load_customer_billing(int(customer["id"]))

    assert response.status_code == 200
    assert billing["status"] == "active"
    assert billing["checkout_session_id"] == "cs_test_free"
    assert billing["stripe_payment_intent_id"] == ""
    assert billing["stripe_payment_reference"] == "cs_test_free"
    assert billing["stripe_amount_total"] == 0
    assert billing["stripe_currency"] == "usd"


def test_billing_success_records_zero_dollar_checkout_without_payment_intent(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    account = authorize_account("duke-free-receipt", email="owner@example.com")
    app.upsert_customer_billing(
        int(customer["id"]),
        "home",
        "checkout_started",
        account_id=int(account["id"]),
        checkout_session_id="cs_test_free",
    )
    FakeStripeCheckoutSession.retrieve_result = {
        "id": "cs_test_free",
        "customer": "cus_123",
        "subscription": None,
        "payment_intent": None,
        "invoice": {"hosted_invoice_url": "https://pay.stripe.com/invoice/free"},
        "payment_status": "no_payment_required",
        "amount_total": 0,
        "currency": "usd",
        "metadata": {
            "customer_user_id": str(customer["id"]),
            "account_id": str(account["id"]),
            "plan_id": "home",
        },
    }

    client = app.web_app.test_client()
    customer_sign_in(client)
    response = client.get("/billing/success", query_string={"session_id": "cs_test_free"}, follow_redirects=False)
    billing = app.load_customer_billing(int(customer["id"]))

    assert response.status_code == 302
    assert FakeStripeCheckoutSession.calls[0]["retrieve"] == "cs_test_free"
    assert billing["status"] == "active"
    assert billing["stripe_payment_intent_id"] == ""
    assert billing["stripe_payment_reference"] == "cs_test_free"
    assert billing["stripe_receipt_url"] == "https://pay.stripe.com/invoice/free"
    assert billing["stripe_amount_total"] == 0
    assert billing["stripe_currency"] == "usd"


def test_ensure_owner_free_play_promotion_code_reuses_existing_active_code(monkeypatch):
    install_fake_stripe(monkeypatch)
    FakeStripePromotionCode.list_result = {
        "data": [
            {
                "id": "promo_existing_123",
                "code": "HEW-OWNER-100",
                "active": True,
                "livemode": False,
                "max_redemptions": 3,
                "times_redeemed": 1,
                "expires_at": 1782864000,
                "promotion": {"type": "coupon", "coupon": "cpn_existing_123"},
            }
        ]
    }

    summary = app.ensure_owner_free_play_promotion_code()

    assert summary["promotion_code"] == "HEW-OWNER-100"
    assert summary["promotion_code_id"] == "promo_existing_123"
    assert summary["mode"] == "test"
    assert summary["discount_percentage"] == 100
    assert summary["redemptions_used"] == 1
    assert FakeStripeCoupon.calls == [{"retrieve": "cpn_existing_123"}]
    assert FakeStripePromotionCode.calls == [{"list": {"code": "HEW-OWNER-100", "active": True, "limit": 10}}]


def test_ensure_owner_free_play_promotion_code_creates_new_code_with_idempotency(monkeypatch):
    install_fake_stripe(monkeypatch)

    summary = app.ensure_owner_free_play_promotion_code(valid_days=14)

    assert summary["promotion_code"] == "HEW-OWNER-100"
    assert summary["promotion_code_id"] == "promo_test_123"
    assert summary["discount_percentage"] == 100
    assert summary["redemption_limit"] == 3
    assert summary["mode"] == "test"
    assert FakeStripePromotionCode.calls[0] == {"list": {"code": "HEW-OWNER-100", "active": True, "limit": 10}}
    assert FakeStripeCoupon.calls[0]["idempotency_key"] == "home-energy-watch:free-play-coupon:test:v1"
    assert FakeStripePromotionCode.calls[1]["create"]["idempotency_key"] == "home-energy-watch:free-play-promotion:test:HEW-OWNER-100:v1"


def test_first_run_bootstraps_commission_access(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/first-run")

    setup = client.post(
        "/first-run",
        data={
            "full_name": "Commissioner One",
            "email": "commission@example.gov",
            "password": "test-password-123",
        },
        follow_redirects=False,
    )

    assert setup.status_code == 302
    assert app.count_staff_users() == 1


def test_marketing_host_renders_public_homepage(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/", base_url="https://homeenergywatch.com")

    assert response.status_code == 200
    assert b"Every kilowatt tells a story. Understand yours." in response.data
    assert b"From your utility data to everyday clarity." in response.data
    assert b"$99.99" in response.data and b"$9.99" in response.data and b"Home Watch" in response.data
    assert b"/month" in response.data and b"/year" in response.data
    # Sample figures are labelled, and no cost estimate is claimed.
    assert b"Sample data" in response.data
    assert b"Est. cost" not in response.data
    # The public page still states how the product works, framed by what it does.
    # The "Good to know" boxes, the full-download promise and the professionals link are gone.
    for removed in (b"Good to know", b"Duke automatic updates take one quick setup.", b"Your password and verification stay with Duke.",
                    b"Your history grows as your utility publishes it.", b"Flags point you to what changed.",
                    b"Every reading is the meter's own.", b"Every reading is the meter&#39;s own.", b"Your records stay yours.",
                    b"everything on file", b"Download everything", b"single ZIP", b"For Professionals"):
        assert removed not in response.data, removed
    assert b"What a change means is for you to decide." in response.data
    assert b">Features</a>" in response.data
    assert b">Get Started</a>" in response.data
    assert b"https://app.homeenergywatch.com/signup" in response.data
    assert b"Commission Sign In" not in response.data
    assert b"style=" not in response.data


def test_new_public_pages_render(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    expected = {
        "/features": b"Powerful insights. A clearer understanding.",
        "/for-professionals": b"How sharing works.",
        "/about": b"Better energy understanding begins with better information.",
        "/contact": b"mailto:support@homeenergywatch.com",
        "/how-it-works": b"From energy data to everyday clarity.",
        "/for-homeowners": b"Feel more connected to your home.",
    }
    for path, text in expected.items():
        response = client.get(path, base_url="https://homeenergywatch.com")
        assert response.status_code == 200, path
        assert text in response.data, path
        assert b"style=" not in response.data, path

    sitemap = client.get("/sitemap.xml", base_url="https://homeenergywatch.com")
    for path in ("/features", "/for-professionals", "/about", "/contact"):
        assert f"https://homeenergywatch.com{path}".encode() in sitemap.data


def test_marketing_host_redirects_app_routes_to_app_subdomain(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/login", base_url="https://homeenergywatch.com", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["Location"] == "https://app.homeenergywatch.com/login"


def test_marketing_commissions_page_uses_customer_facing_sign_in_copy(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/for-commissions", base_url="https://homeenergywatch.com")

    assert response.status_code == 200
    assert b"Pick up your review where you left off." in response.data
    assert b"Sign in to review account history, compare usage periods" in response.data
    assert b'href="https://app.homeenergywatch.com/login"' in response.data
    assert b">Sign in</a>" in response.data
    assert b"app subdomain" not in response.data
    assert b"Commission sign in" not in response.data


def test_marketing_host_exposes_indexable_robots_and_sitemap(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    robots = client.get("/robots.txt", base_url="https://homeenergywatch.com")
    sitemap = client.get("/sitemap.xml", base_url="https://homeenergywatch.com")
    app_robots = client.get("/robots.txt", base_url="https://app.homeenergywatch.com")

    assert robots.status_code == 200
    assert b"Allow: /" in robots.data
    assert b"Sitemap: https://homeenergywatch.com/sitemap.xml" in robots.data
    assert sitemap.status_code == 200
    assert b"https://homeenergywatch.com/for-commissions" in sitemap.data
    assert b"https://homeenergywatch.com/terms" in sitemap.data
    assert b"https://homeenergywatch.com/privacy" in sitemap.data
    assert b"https://homeenergywatch.com/utility-data-authorization" in sitemap.data
    assert b"Disallow: /" in app_robots.data


def test_public_policy_pages_explain_terms_privacy_and_data_permission(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    terms = client.get("/terms", base_url="https://homeenergywatch.com")
    privacy = client.get("/privacy", base_url="https://homeenergywatch.com")
    permission = client.get("/utility-data-authorization", base_url="https://homeenergywatch.com")

    assert terms.status_code == 200
    assert b"A flag is a reason to look more closely" in terms.data
    assert privacy.status_code == 200
    assert b"We do not sell household energy history" in privacy.data
    assert permission.status_code == 200
    assert app.UTILITY_AUTHORIZATION_SCOPE.encode() in permission.data
    assert b"review is separate from the utility-data permission" in permission.data


def test_marketing_pricing_page_uses_public_copy(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/pricing", base_url="https://homeenergywatch.com")

    assert response.status_code == 200
    assert b"Find the right view of your energy." in response.data
    assert b"$99.99" in response.data and b"$9.99" in response.data
    assert b"$9.99 a month or $99.99 a year" in response.data
    assert b"signup?plan_id=home" in response.data
    for name in (b"Essential", b"<h3>Plus</h3>", b"<h3>Professional</h3>", b"$239.88"):
        assert name not in response.data
    assert b"commission access is free, with read-only review" in response.data
    assert b"Pricing being finalized" not in response.data


def test_health_endpoint_only_returns_public_status(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/health")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_request_logs_are_redacted_and_include_request_context(tmp_path, monkeypatch, caplog):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    with caplog.at_level(logging.INFO, logger=app.APP_LOGGER_NAME):
        response = client.post(
            "/login",
            data={
                "email": "owner@example.com",
                "password": "customer-password-123",
            },
            follow_redirects=False,
        )

    assert response.status_code == 200
    log_messages = "\n".join(record.getMessage() for record in caplog.records if record.name == app.APP_LOGGER_NAME)
    assert '"event":"request.completed"' in log_messages
    assert '"route":"/login"' in log_messages
    assert "owner@example.com" not in log_messages
    assert "customer-password-123" not in log_messages


def test_unhandled_exceptions_are_logged_without_leaking_request_payload(tmp_path, monkeypatch, caplog):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    def boom():
        raise RuntimeError("database password leaked")

    monkeypatch.setitem(app.web_app.view_functions, "health", boom)

    with caplog.at_level(logging.INFO, logger=app.APP_LOGGER_NAME):
        response = client.get("/health")

    assert response.status_code == 500
    log_messages = "\n".join(record.getMessage() for record in caplog.records if record.name == app.APP_LOGGER_NAME)
    assert '"event":"request.failed"' in log_messages
    assert '"route":"/health"' in log_messages
    assert "database password leaked" not in log_messages


def test_production_security_configuration_fails_closed(monkeypatch):
    encryption_key = base64.urlsafe_b64encode(b"production-encryption-key-000001").decode("ascii")
    monkeypatch.setenv("POWER_ENV", "production")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    monkeypatch.setenv(
        "POWER_DATABASE_URL",
        "postgresql://test:secret@database.example.test:5432/home_energy_watch?sslmode=require",
    )
    monkeypatch.setenv("POWER_DATA_ENCRYPTION_KEY", encryption_key)

    monkeypatch.setenv("POWER_APP_SECRET", app.DEFAULT_APP_SECRET)
    with pytest.raises(RuntimeError, match="POWER_APP_SECRET"):
        app.validate_runtime_security()

    monkeypatch.setenv("POWER_APP_SECRET", "production-app-secret-value-00001")
    with pytest.raises(RuntimeError, match="POWER_AUDIT_SIGNING_KEY"):
        app.validate_runtime_security()

    monkeypatch.setenv("POWER_AUDIT_SIGNING_KEY", "production-audit-signing-key-00001")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "http://app.homeenergywatch.com")
    with pytest.raises(RuntimeError, match="HTTPS"):
        app.validate_runtime_security()

    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    monkeypatch.delenv("POWER_DATA_ENCRYPTION_KEY")
    with pytest.raises(RuntimeError, match="POWER_DATA_ENCRYPTION_KEY"):
        app.validate_runtime_security()

    monkeypatch.setenv("POWER_DATA_ENCRYPTION_KEY", encryption_key)
    with pytest.raises(RuntimeError, match="POWER_EMAIL_BACKEND"):
        app.validate_runtime_security()

    monkeypatch.setenv("POWER_EMAIL_BACKEND", "ses")
    monkeypatch.setenv("POWER_EMAIL_FROM", "support@homeenergywatch.com")
    app.validate_runtime_security()


def test_production_security_requires_postgres_tls(monkeypatch):
    monkeypatch.setenv("POWER_ENV", "production")
    monkeypatch.setenv("POWER_APP_SECRET", "production-app-secret-value-00001")
    monkeypatch.setenv("POWER_AUDIT_SIGNING_KEY", "production-audit-signing-key-00001")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    monkeypatch.setenv(
        "POWER_DATA_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(b"production-encryption-key-000001").decode("ascii"),
    )
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "ses")
    monkeypatch.setenv("POWER_EMAIL_FROM", "support@homeenergywatch.com")

    monkeypatch.setenv("POWER_DATABASE_URL", "sqlite:///home-energy-watch.db")
    with pytest.raises(RuntimeError, match="Postgres"):
        app.validate_runtime_security()

    monkeypatch.setenv(
        "POWER_DATABASE_URL",
        "postgresql://test:secret@database.example.test:5432/home_energy_watch",
    )
    with pytest.raises(RuntimeError, match="require TLS"):
        app.validate_runtime_security()

    monkeypatch.setenv(
        "POWER_DATABASE_URL",
        "postgresql://test:secret@database.example.test:5432/home_energy_watch?sslmode=verify-full",
    )
    app.validate_runtime_security()


def test_customer_email_confirmation_is_required_hashed_and_single_use(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    app.EMAIL_OUTBOX.clear()
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.post(
        "/signup",
        data={
            "full_name": "Home Owner",
            "email": "owner@example.com",
            "password": "customer-password-123",
            "account_number": "duke-verified",
            "address": "123 Main St Charlotte NC",
            "zip_code": "28205",
            "plan_id": "agency",
            "accept_policies": "yes",
            "confirm_account_authority": "yes",
        },
    )
    customer = app.get_customer_user_by_email("owner@example.com")
    token = token_from_latest_email()
    with app.get_db_connection() as conn:
        saved_token = conn.execute(
            "SELECT token_hash, consumed_at FROM customer_auth_tokens WHERE purpose = 'verify_email'"
        ).fetchone()

    assert response.status_code == 200
    assert b"Check your email" in response.data
    assert customer["email_verified"] is False
    with pytest.raises(ValueError):
        app.authenticate_customer_user("owner@example.com", "customer-password-123")
    assert saved_token["token_hash"] != token
    assert token not in saved_token["token_hash"]
    assert saved_token["consumed_at"] is None

    confirmation_page = client.get("/customer/verify-email", query_string={"token": token})
    with app.get_db_connection() as conn:
        before_confirmation = conn.execute(
            "SELECT consumed_at FROM customer_auth_tokens WHERE token_hash = ?",
            (app.customer_auth_token_hash(token),),
        ).fetchone()
    confirmation = client.post("/customer/verify-email", data={"token": token})
    replay = client.post("/customer/verify-email", data={"token": token})
    verified_customer = app.get_customer_user_by_email("owner@example.com")

    assert confirmation_page.status_code == 200
    assert before_confirmation["consumed_at"] is None
    assert confirmation.status_code == 302
    assert confirmation.headers["Location"].endswith("/customer")
    assert replay.status_code == 302
    assert replay.headers["Location"].endswith("/customer/verification-sent")
    assert verified_customer["email_verified"] is True
    assert verified_customer["email_verified"] is True


def test_resending_confirmation_revokes_the_previous_link(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    app.EMAIL_OUTBOX.clear()
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    client.post(
        "/signup",
        data={
            "full_name": "Home Owner",
            "email": "owner@example.com",
            "password": "customer-password-123",
            "account_number": "duke-resend",
            "address": "123 Main St Charlotte NC",
            "zip_code": "28205",
            "plan_id": "agency",
            "accept_policies": "yes",
            "confirm_account_authority": "yes",
        },
    )
    original_token = token_from_latest_email()
    resend = client.post("/customer/verification/resend", data={"email": "owner@example.com"})
    replacement_token = token_from_latest_email()

    assert resend.status_code == 200
    assert replacement_token != original_token
    assert app.load_valid_customer_auth_token(original_token, "verify_email") is None
    assert app.load_valid_customer_auth_token(replacement_token, "verify_email") is not None


def test_password_reset_is_private_single_use_and_revokes_old_sessions(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.EMAIL_OUTBOX.clear()
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("duke-reset", display_name="Owner account")
    app.add_account_access_email("duke-reset", "owner@example.com", access_level="Manager")
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")

    existing_session = app.web_app.test_client()
    customer_sign_in(existing_session)
    reset_client = app.web_app.test_client()
    known = reset_client.post("/customer/forgot-password", data={"email": "owner@example.com"})
    token = token_from_latest_email()
    with app.get_db_connection() as conn:
        saved_token = conn.execute(
            "SELECT token_hash FROM customer_auth_tokens WHERE purpose = 'password_reset'"
        ).fetchone()["token_hash"]
    unknown = app.web_app.test_client().post(
        "/customer/forgot-password",
        data={"email": "nobody@example.com"},
    )

    assert known.status_code == 200
    assert unknown.status_code == 200
    assert b"If an account uses that address" in known.data
    assert b"If an account uses that address" in unknown.data
    assert b"owner@example.com" not in known.data
    assert b"nobody@example.com" not in unknown.data
    assert saved_token != token
    assert token not in saved_token

    reset = reset_client.post(
        "/customer/reset-password",
        data={
            "token": token,
            "password": "new-customer-password-456",
            "password_confirm": "new-customer-password-456",
        },
    )
    replay = reset_client.post(
        "/customer/reset-password",
        data={
            "token": token,
            "password": "another-password-789",
            "password_confirm": "another-password-789",
        },
    )

    assert reset.status_code == 302
    assert reset.headers["Location"].endswith("/login")
    assert replay.status_code == 302
    assert replay.headers["Location"].endswith("/customer/forgot-password")
    with pytest.raises(ValueError):
        app.authenticate_customer_user("owner@example.com", "customer-password-123")
    assert app.authenticate_customer_user("owner@example.com", "new-customer-password-456")["id"] == customer["id"]
    stale_session = existing_session.get("/customer")
    assert stale_session.status_code == 302
    assert "/login" in stale_session.headers["Location"]


def test_unified_login_password_reset_sends_customer_link(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    app.EMAIL_OUTBOX.clear()
    client = app.web_app.test_client()

    login_page = client.get("/login")
    response = client.post("/forgot-password", data={"email": "owner@example.com"})

    assert login_page.status_code == 200
    assert b"Email me a sign-in link" in login_page.data
    # Passkeys are offered right on the sign-in page.
    assert b"Sign in with a passkey" in login_page.data
    assert b'data-passkey-start-url="/login/passkey/start"' in login_page.data
    assert response.status_code == 200
    assert b"If an account uses that address" in response.data
    assert len(app.EMAIL_OUTBOX) == 1
    assert "/customer/reset-password?token=" in app.EMAIL_OUTBOX[0]["text_body"]


def test_customer_auth_link_request_rate_limit_is_persistent(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    app.EMAIL_OUTBOX.clear()
    client = app.web_app.test_client()

    responses = [
        client.post("/customer/forgot-password", data={"email": "owner@example.com"})
        for _ in range(app.AUTH_RATE_LIMIT_MAX_ATTEMPTS + 1)
    ]

    assert all(response.status_code == 200 for response in responses[:-1])
    assert responses[-1].status_code == 429
    with app.get_db_connection() as conn:
        saved_limit = conn.execute(
            "SELECT identity_hash, attempt_count FROM auth_rate_limits WHERE scope = ?",
            ("customer_password_reset",),
        ).fetchone()
    assert int(saved_limit["attempt_count"]) == app.AUTH_RATE_LIMIT_MAX_ATTEMPTS
    assert "owner@example.com" not in saved_limit["identity_hash"]


def test_staff_invites_are_hashed_and_single_use(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )

    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    with app.get_db_connection() as conn:
        saved = conn.execute(
            "SELECT invite_token, invite_token_hash FROM staff_users WHERE email = ?",
            ("analyst@example.gov",),
        ).fetchone()

    assert saved["invite_token"] is None
    assert saved["invite_token_hash"] != invite["token"]
    assert invite["token"] not in saved["invite_token_hash"]
    assert app.load_invited_staff_user(invite["token"])["email"] == "analyst@example.gov"

    accepted = app.accept_staff_invite(invite["token"], "analyst-password-123")
    assert accepted["invite_pending"] is False
    with pytest.raises(ValueError, match="no longer available"):
        app.accept_staff_invite(invite["token"], "another-password-456")


def test_staff_invitation_is_emailed_without_browser_token(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    app.EMAIL_OUTBOX.clear()
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    sign_in(client)

    response = client.post(
        "/staff/invite",
        data={
            "full_name": "Analyst Two",
            "email": "analyst@example.gov",
            "role": "Analyst",
        },
        follow_redirects=True,
    )
    with client.session_transaction() as browser_session:
        session_invite = browser_session.get("latest_invite_token")
    with app.get_db_connection() as conn:
        saved = conn.execute(
            "SELECT invite_token, invite_token_hash FROM staff_users WHERE email = ?",
            ("analyst@example.gov",),
        ).fetchone()
        audit_event = conn.execute(
            "SELECT metadata_json FROM audit_events WHERE action = 'staff.invited' ORDER BY id DESC LIMIT 1"
        ).fetchone()

    assert response.status_code == 200
    assert b"An invitation was sent" in response.data
    assert b"Latest setup link" not in response.data
    assert session_invite is None
    assert len(app.EMAIL_OUTBOX) == 1
    assert "https://app.homeenergywatch.com/staff/setup/" in app.EMAIL_OUTBOX[0]["text_body"]
    assert saved["invite_token"] is None
    assert saved["invite_token_hash"]
    assert json.loads(audit_event["metadata_json"])["delivery"] == "email"


def test_staff_password_reset_is_private_single_use_and_revokes_sessions(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    monkeypatch.setenv("POWER_EMAIL_BACKEND", "memory")
    monkeypatch.setenv("POWER_PUBLIC_BASE_URL", "https://app.homeenergywatch.com")
    app.EMAIL_OUTBOX.clear()

    existing_session = app.web_app.test_client()
    sign_in(existing_session)
    reset_client = app.web_app.test_client()
    known = reset_client.post("/staff/forgot-password", data={"email": "commission@example.gov"})
    token = token_from_latest_email()
    with app.get_db_connection() as conn:
        saved_token = conn.execute(
            "SELECT token_hash FROM staff_auth_tokens WHERE purpose = 'password_reset'"
        ).fetchone()["token_hash"]
    unknown = app.web_app.test_client().post(
        "/staff/forgot-password",
        data={"email": "nobody@example.gov"},
    )

    assert known.status_code == 200
    assert unknown.status_code == 200
    assert b"If commission access uses that address" in known.data
    assert b"If commission access uses that address" in unknown.data
    assert b"commission@example.gov" not in known.data
    assert b"nobody@example.gov" not in unknown.data
    assert saved_token != token
    assert token not in saved_token

    reset = reset_client.post(
        "/staff/reset-password",
        data={
            "token": token,
            "password": "new-commission-password-456",
            "password_confirm": "new-commission-password-456",
        },
    )
    replay = reset_client.post(
        "/staff/reset-password",
        data={
            "token": token,
            "password": "another-password-789",
            "password_confirm": "another-password-789",
        },
    )

    assert reset.status_code == 302
    assert reset.headers["Location"].endswith("/login")
    assert replay.status_code == 400
    assert b"This link is no longer available" in replay.data
    with pytest.raises(ValueError):
        app.authenticate_staff_user("commission@example.gov", "test-password-123")
    assert app.authenticate_staff_user(
        "commission@example.gov", "new-commission-password-456"
    )["email"] == "commission@example.gov"
    stale_session = existing_session.get("/")
    assert stale_session.status_code == 302
    assert "/login" in stale_session.headers["Location"]


def test_staff_mfa_encrypts_secret_hashes_recovery_codes_and_rejects_replay(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    staff_user = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )

    enrollment, result = enroll_staff_mfa(int(staff_user["id"]))
    recovery_codes = result["recovery_codes"]
    with app.get_db_connection() as conn:
        saved_user = conn.execute(
            """
            SELECT mfa_secret_token, mfa_pending_secret_token, mfa_enabled_at, mfa_last_counter
            FROM staff_users WHERE id = ?
            """,
            (int(staff_user["id"]),),
        ).fetchone()
        saved_codes = conn.execute(
            "SELECT code_hash, consumed_at FROM staff_mfa_recovery_codes WHERE staff_user_id = ?",
            (int(staff_user["id"]),),
        ).fetchall()

    assert enrollment["qr_data_uri"].startswith("data:image/png;base64,")
    assert result["staff_user"]["mfa_enabled"] is True
    assert saved_user["mfa_secret_token"].startswith("fernet:v1:")
    assert enrollment["secret"] not in saved_user["mfa_secret_token"]
    assert saved_user["mfa_pending_secret_token"] is None
    assert saved_user["mfa_enabled_at"]
    assert saved_user["mfa_last_counter"] is not None
    assert len(recovery_codes) == app.MFA_RECOVERY_CODE_COUNT
    assert len(saved_codes) == app.MFA_RECOVERY_CODE_COUNT
    assert all(code not in {row["code_hash"] for row in saved_codes} for code in recovery_codes)

    current_code = pyotp.TOTP(enrollment["secret"]).now()
    assert app.verify_staff_mfa_code(int(staff_user["id"]), current_code) is None
    assert app.verify_staff_mfa_code(int(staff_user["id"]), recovery_codes[0]) == "recovery_code"
    assert app.verify_staff_mfa_code(int(staff_user["id"]), recovery_codes[0]) is None
    assert app.count_staff_mfa_recovery_codes(int(staff_user["id"])) == app.MFA_RECOVERY_CODE_COUNT - 1


def test_staff_login_requires_mfa_challenge_before_session(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    staff_user = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    enrollment, _ = enroll_staff_mfa(int(staff_user["id"]))
    base_epoch = int(app.time.time())
    next_counter = (base_epoch // 30) + 1
    monkeypatch.setattr(app.time, "time", lambda: float(base_epoch + 30))
    next_code = pyotp.TOTP(enrollment["secret"]).generate_otp(next_counter)
    client = app.web_app.test_client()

    password_step = email_token_sign_in(client, "commission@example.gov")
    with client.session_transaction() as browser_session:
        pending_id = browser_session.get("pending_staff_user_id")
        signed_in_id = browser_session.get("staff_user_id")
    blocked_workspace = client.get("/", follow_redirects=False)
    challenge_page = client.get("/staff/mfa/challenge")
    verified = client.post(
        "/staff/mfa/challenge",
        data={"code": next_code},
        follow_redirects=False,
    )
    with client.session_transaction() as browser_session:
        final_staff_id = browser_session.get("staff_user_id")
        final_pending_id = browser_session.get("pending_staff_user_id")
    with app.get_db_connection() as conn:
        event = conn.execute(
            "SELECT metadata_json FROM audit_events WHERE action = 'staff.login_succeeded' ORDER BY id DESC LIMIT 1"
        ).fetchone()

    assert password_step.status_code == 302
    assert password_step.headers["Location"].endswith("/staff/mfa/challenge")
    assert pending_id == staff_user["id"]
    assert signed_in_id is None
    assert blocked_workspace.status_code == 302
    assert "/login" in blocked_workspace.headers["Location"]
    assert challenge_page.status_code == 200
    assert b"Verify your sign-in" in challenge_page.data
    assert verified.status_code == 302
    assert verified.headers["Location"].endswith("/")
    assert final_staff_id == staff_user["id"]
    assert final_pending_id is None
    assert json.loads(event["metadata_json"])["mfa"] == "authenticator"


def test_staff_mfa_recovery_code_completes_login_once(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    staff_user = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    _, result = enroll_staff_mfa(int(staff_user["id"]))
    recovery_code = result["recovery_codes"][0]
    client = app.web_app.test_client()

    email_token_sign_in(client, "commission@example.gov")
    first_use = client.post("/staff/mfa/challenge", data={"code": recovery_code})
    client.post("/logout")
    email_token_sign_in(client, "commission@example.gov")
    replay = client.post("/staff/mfa/challenge", data={"code": recovery_code})

    assert first_use.status_code == 302
    assert first_use.headers["Location"].endswith("/")
    assert replay.status_code == 400
    assert b"did not work" in replay.data


def test_required_staff_mfa_limits_unenrolled_sessions_to_security(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_STAFF_MFA_REQUIRED", "true")
    app.web_app.config["TESTING"] = True
    app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    client = app.web_app.test_client()

    login_response = email_token_sign_in(client, "commission@example.gov")
    workspace = client.get("/", follow_redirects=False)
    api = client.get("/api/not-a-real-route")
    security = client.get("/staff/security")

    assert login_response.status_code == 302
    assert workspace.status_code == 302
    assert workspace.headers["Location"].endswith("/staff/security")
    assert api.status_code == 403
    assert api.get_json()["error"] == "Set up authenticator protection to continue."
    assert security.status_code == 200
    assert b"Set up an authenticator before opening" in security.data


def test_staff_mfa_change_revokes_other_sessions(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    staff_user = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    existing_session = app.web_app.test_client()
    sign_in(existing_session)
    enrollment = app.begin_staff_mfa_enrollment(int(staff_user["id"]))
    result = app.confirm_staff_mfa_enrollment(
        int(staff_user["id"]),
        pyotp.TOTP(enrollment["secret"]).now(),
    )

    stale = existing_session.get("/", follow_redirects=False)

    assert result["staff_user"]["mfa_enabled"] is True
    assert stale.status_code == 302
    assert "/login" in stale.headers["Location"]


def test_audit_record_is_commissioner_only_and_hides_remote_address(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    app.accept_staff_invite(invite["token"], "analyst-password-123")
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    client = app.web_app.test_client()
    client.post(
        "/login",
        data={"email": "owner@example.com", "password": "wrong-password"},
        environ_base={"REMOTE_ADDR": "203.0.113.42"},
    )
    with app.get_db_connection() as conn:
        event = conn.execute(
            "SELECT remote_hash FROM audit_events WHERE action = 'auth.login_link_requested'"
        ).fetchone()

    commissioner_client = app.web_app.test_client()
    sign_in(commissioner_client)
    commissioner_page = commissioner_client.get("/audit")
    analyst_client = app.web_app.test_client()
    email_token_sign_in(analyst_client, "analyst@example.gov")
    analyst_page = analyst_client.get("/audit")

    assert event["remote_hash"]
    assert event["remote_hash"] != "203.0.113.42"
    assert commissioner_page.status_code == 200
    assert b"auth.login_link_requested" in commissioner_page.data
    assert analyst_page.status_code == 302
    assert analyst_page.headers["Location"].endswith("/")


def test_account_changes_create_account_scoped_audit_events(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    sign_in(client)

    account_response = client.post(
        "/account",
        data={
            "account_number": "audit-account",
            "address": "123 Main Street Charlotte NC",
            "zip_code": "28205",
            "baseline_date": "2026-07-01",
        },
    )
    inventory_response = client.post(
        "/load-items",
        data={
            "account_number": "audit-account",
            "label": "Kitchen refrigerator",
            "quantity": "1",
            "watts_each": "150",
            "include_when_off": "on",
        },
    )
    app.save_account_profile("other-account", display_name="Other account")
    app.record_audit_event(
        "account.profile_updated",
        actor_type="system",
        account_number="other-account",
    )
    audit_page = app.list_audit_events(account_number="audit-account")
    actions = {event["action"] for event in audit_page["events"]}

    assert account_response.status_code == 302
    assert inventory_response.status_code == 302
    assert "account.profile_updated" in actions
    assert "inventory.item_saved" in actions
    assert all(event["account_number"] == "audit-account" for event in audit_page["events"])


def test_audit_chain_detects_record_changes(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.save_account_profile("audit-account", display_name="Audit account")
    first_id = app.record_audit_event(
        "account.profile_updated",
        account_number="audit-account",
        metadata={"field": "address"},
    )
    second_id = app.record_audit_event(
        "history.imported",
        account_number="audit-account",
        metadata={"rows": 48},
    )

    status = app.verify_audit_chain()
    with app.get_db_connection() as conn:
        rows = conn.execute(
            "SELECT id, previous_hash, event_hash FROM audit_events ORDER BY id"
        ).fetchall()

    assert status["valid"] is True
    assert status["checked_events"] == 2
    assert rows[0]["id"] == first_id
    assert rows[0]["previous_hash"] is None
    assert rows[1]["id"] == second_id
    assert rows[1]["previous_hash"] == rows[0]["event_hash"]

    with app.get_db_connection() as conn:
        conn.execute(
            "UPDATE audit_events SET metadata_json = ? WHERE id = ?",
            ('{"rows":999}', first_id),
        )
        conn.commit()

    tampered = app.verify_audit_chain()
    assert tampered["valid"] is False
    assert tampered["failure_event_id"] == first_id


def test_audit_export_is_filtered_safe_and_commissioner_only(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    app.accept_staff_invite(invite["token"], "analyst-password-123")
    app.save_account_profile("account-a", display_name="Account A")
    app.save_account_profile("account-b", display_name="Account B")
    app.record_audit_event(
        "history.imported",
        account_number="account-a",
        target_type="file",
        target_id="=unsafe.csv",
    )
    app.record_audit_event("history.imported", account_number="account-b", target_type="file")

    commissioner_client = app.web_app.test_client()
    sign_in(commissioner_client)
    response = commissioner_client.get(
        "/audit/export.csv",
        query_string={"account_number": "account-a", "action": "history.imported"},
    )
    rows = list(csv.DictReader(StringIO(response.get_data(as_text=True))))

    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert "home-energy-watch-audit-" in response.headers["Content-Disposition"]
    assert len(rows) == 1
    assert rows[0]["account_number"] == "account-a"
    assert rows[0]["target_id"] == "'=unsafe.csv"
    assert rows[0]["event_hash"]
    assert "account-b" not in response.get_data(as_text=True)

    analyst_client = app.web_app.test_client()
    email_token_sign_in(analyst_client, "analyst@example.gov")
    denied = analyst_client.get("/audit/export.csv")
    assert denied.status_code == 302
    assert denied.headers["Location"].endswith("/")


def test_audit_export_stops_when_integrity_fails(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    app.record_audit_event("system.checked", metadata={"result": "ok"})
    client = app.web_app.test_client()
    sign_in(client)
    with app.get_db_connection() as conn:
        conn.execute(
            "UPDATE audit_events SET action = ? WHERE action = ?",
            ("system.changed", "system.checked"),
        )
        conn.commit()

    page = client.get("/audit")
    export = client.get("/audit/export.csv")

    assert page.status_code == 200
    assert b"Integrity check failed" in page.data
    assert export.status_code == 409
    assert b"did not pass its integrity check" in export.data


def test_utility_access_secrets_use_authenticated_encryption(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    first = app.seal_secret_value("customer-approved-secret")
    second = app.seal_secret_value("customer-approved-secret")

    assert first.startswith("fernet:v1:")
    assert second.startswith("fernet:v1:")
    assert first != second
    assert app.unseal_secret_value(first) == "customer-approved-secret"

    monkeypatch.setenv(
        "POWER_DATA_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(b"different-test-encryption-key-01").decode("ascii"),
    )
    with pytest.raises(ValueError, match="could not be read"):
        app.unseal_secret_value(first)


def test_legacy_utility_access_secret_remains_readable(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    plaintext = b"legacy-customer-secret"
    key_stream = app.build_legacy_secret_key_stream(len(plaintext))
    legacy_token = base64.urlsafe_b64encode(
        bytes(byte ^ key_stream[index] for index, byte in enumerate(plaintext))
    ).decode("ascii")

    assert app.unseal_secret_value(legacy_token) == plaintext.decode("utf-8")


def test_csrf_rejects_forged_form_and_accepts_rendered_token(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "CSRF_ENFORCE_TESTS", True)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    page = client.get("/first-run")
    with client.session_transaction() as browser_session:
        csrf_token = browser_session["_csrf_token"]

    forged = client.post(
        "/first-run",
        data={
            "email": "commission@example.gov",
            "full_name": "Commissioner One",
            "password": "test-password-123",
        },
    )
    accepted = client.post(
        "/first-run",
        data={
            "_csrf_token": csrf_token,
            "email": "commission@example.gov",
            "full_name": "Commissioner One",
            "password": "test-password-123",
        },
    )

    assert page.status_code == 200
    assert forged.status_code == 400
    assert b"form has expired" in forged.data
    assert accepted.status_code == 302
    assert app.count_staff_users() == 1


def test_csrf_exempts_signed_stripe_webhook(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "CSRF_ENFORCE_TESTS", True)
    app.web_app.config["TESTING"] = True
    install_fake_stripe(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_home_energy_watch")
    FakeStripeWebhook.event = {"type": "unhandled.test", "data": {"object": {}}}

    response = app.web_app.test_client().post(
        "/stripe/webhook",
        data=b'{"id":"evt_test"}',
        headers={"Stripe-Signature": "t=123,v1=test"},
    )

    assert response.status_code == 200


def test_login_rate_limit_is_persistent_and_does_not_store_identity(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("limited@example.com", "Rate Limited", "customer-password-123")
    client = app.web_app.test_client()

    responses = [
        client.post(
            "/login",
            data={"email": "limited@example.com", "password": "wrong-password"},
        )
        for _ in range(app.AUTH_RATE_LIMIT_MAX_ATTEMPTS)
    ]
    correct_while_blocked = client.post(
        "/login",
        data={"email": "limited@example.com", "password": "customer-password-123"},
    )
    with app.get_db_connection() as conn:
        saved_limit = conn.execute(
            "SELECT identity_hash, attempt_count FROM auth_rate_limits WHERE scope = ?",
            ("sign_in",),
        ).fetchone()

    assert all(response.status_code == 200 for response in responses[:-1])
    assert responses[-1].status_code == 200
    assert correct_while_blocked.status_code == 429
    assert int(saved_limit["attempt_count"]) == app.AUTH_RATE_LIMIT_MAX_ATTEMPTS
    assert "limited@example.com" not in str(saved_limit["identity_hash"])


def test_successful_login_rotates_session_state(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    client = app.web_app.test_client()
    with client.session_transaction() as browser_session:
        browser_session["attacker_marker"] = "must-not-survive"

    response = customer_sign_in(client)
    with client.session_transaction() as browser_session:
        saved_session = dict(browser_session)

    assert response.status_code == 302
    assert saved_session["customer_user_id"] == int(customer["id"])
    assert saved_session["_permanent"] is True
    assert "attacker_marker" not in saved_session


@pytest.mark.parametrize("actor,path", [("customer", "/customer"), ("staff", "/")])
def test_signed_in_session_ends_24_hours_after_login(tmp_path, monkeypatch, actor, path):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    if actor == "customer":
        app.create_customer_user("owner@example.com", "Owner")
        customer_sign_in(client)
    else:
        sign_in(client)
    # Anchor to the clock at the moment of each request, with a minute of slack, so
    # a second ticking over mid-test cannot push the "still valid" case past 24 hours.
    almost_expired = int(time.time()) - (24 * 60 * 60 - 60)
    with client.session_transaction() as browser_session:
        browser_session["authenticated_at"] = almost_expired
    assert client.get(path).status_code == 200
    with client.session_transaction() as browser_session:
        assert browser_session["authenticated_at"] == almost_expired
        browser_session["authenticated_at"] = int(time.time()) - 24 * 60 * 60
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]
    with client.session_transaction() as browser_session:
        assert "customer_user_id" not in browser_session
        assert "staff_user_id" not in browser_session


def test_login_rejects_protocol_relative_next_redirect(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    client = app.web_app.test_client()

    response = email_token_sign_in(client, "owner@example.com")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/customer")
    assert "malicious.example.test" not in response.headers["Location"]


def test_login_pages_offer_passkeys(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    bootstrap_staff()
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    client = app.web_app.test_client()

    staff_login = client.get("/login")

    assert b"Email me a sign-in link" in staff_login.data
    assert b"Open Home Energy Watch." in staff_login.data


def test_staff_passkey_enrollment_and_login_flow(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    staff_user = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    server = install_fake_passkeys(monkeypatch)
    client = app.web_app.test_client()

    sign_in(client)
    start_response = client.post("/staff/security/passkeys/start", data={"nickname": "Work laptop"})
    with client.session_transaction() as browser_session:
        pending_enrollment = browser_session.get("pending_passkey_staff_enrollment")
    finish_response = client.post("/staff/security/passkeys/finish", json={"id": "ignored"})

    with app.get_db_connection() as conn:
        credential = conn.execute(
            """
            SELECT credential_id, nickname, sign_count, is_active
            FROM passkey_credentials
            WHERE actor_kind = 'staff' AND actor_id = ?
            """,
            (int(staff_user["id"]),),
        ).fetchone()
    with client.session_transaction() as browser_session:
        saved_auth_version = browser_session.get("staff_auth_version")

    client.post("/logout")
    login_start = client.post(
        "/login/passkey/start",
        data={"email": "commission@example.gov", "next": "/staff"},
    )
    login_finish = client.post("/login/passkey/finish", json={"id": "ignored"})
    with client.session_transaction() as browser_session:
        signed_in_id = browser_session.get("staff_user_id")
        signed_in_auth_version = browser_session.get("staff_auth_version")

    assert start_response.status_code == 200
    assert start_response.get_json()["publicKey"]["challenge"] == "register-challenge"
    assert pending_enrollment["state"]["challenge"] == "register-challenge"
    assert finish_response.status_code == 200
    assert credential["nickname"] == "Work laptop"
    assert credential["sign_count"] == 7
    assert credential["is_active"] == 1
    assert saved_auth_version == app.get_staff_user_by_id(int(staff_user["id"]))["auth_version"]
    assert login_start.status_code == 200
    assert login_start.get_json()["publicKey"]["challenge"] == "login-challenge"
    assert login_finish.status_code == 200
    assert login_finish.get_json()["redirect"] == "/staff"
    assert signed_in_id == int(staff_user["id"])
    assert signed_in_auth_version == app.get_staff_user_by_id(int(staff_user["id"]))["auth_version"]
    assert server.begin_calls[0]["mode"] == "register"
    assert server.begin_calls[1]["mode"] == "authenticate"


def passkey_sign_in(client, email):
    start = client.post("/login/passkey/start", data={"email": email})
    finish = client.post("/login/passkey/finish", json={"id": "ignored"})
    with client.session_transaction() as browser_session:
        return start, finish, browser_session.get("staff_user_id"), browser_session.get("customer_user_id")


def add_passkey(server, kind, user_id, nickname="Phone"):
    data = server.credential_data
    return app.create_passkey_credential(kind, int(user_id), data.credential_id, data.public_key, nickname=nickname)


def test_sign_in_page_passkey_button_reaches_the_unified_handler(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    page = client.get("/login").data
    assert b'data-passkey-start-url="/login/passkey/start"' in page
    assert b'data-passkey-finish-url="/login/passkey/finish"' in page

    # Check what actually answers those addresses, not just what the page links to.
    adapter = app.web_app.url_map.bind("localhost")
    assert adapter.match("/login/passkey/start", method="POST")[0] == "sign_in_passkey_start"
    assert adapter.match("/login/passkey/finish", method="POST")[0] == "sign_in_passkey_finish"
    for old, new in (("start", "/login/passkey/start"), ("finish", "/login/passkey/finish")):
        response = client.post(f"/customer/login/passkey/{old}", data={"email": "x@example.com"})
        assert response.status_code == 308
        assert response.headers["Location"].endswith(new)


def test_passkey_for_team_login_opens_admin_when_email_also_has_a_homeowner_login(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    staff_user = app.create_first_staff_user("both@example.com", "Both Roles", "test-password-123")
    app.create_customer_user("both@example.com", "Both Roles")
    server = install_fake_passkeys(monkeypatch)
    add_passkey(server, "staff", staff_user["id"], "Work laptop")
    client = app.web_app.test_client()

    start, finish, staff_id, customer_id = passkey_sign_in(client, "both@example.com")

    assert start.status_code == 200 and finish.status_code == 200
    assert staff_id == int(staff_user["id"])
    assert customer_id is None


def test_homeowner_passkey_never_opens_admin_even_when_emails_match(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_first_staff_user("both@example.com", "Both Roles", "test-password-123")
    customer = app.create_customer_user("both@example.com", "Both Roles")
    server = install_fake_passkeys(monkeypatch)
    add_passkey(server, "customer", customer["id"])
    client = app.web_app.test_client()

    _, finish, staff_id, customer_id = passkey_sign_in(client, "both@example.com")

    assert finish.status_code == 200
    assert finish.get_json()["redirect"] == "/customer"
    assert staff_id is None
    assert customer_id == int(customer["id"])


def test_homeowner_only_passkey_and_pending_team_invite(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    customer = app.create_customer_user("owner@example.com", "Home Owner")
    server = install_fake_passkeys(monkeypatch)
    add_passkey(server, "customer", customer["id"])
    client = app.web_app.test_client()

    _, finish, staff_id, customer_id = passkey_sign_in(client, "owner@example.com")
    assert finish.status_code == 200
    assert (staff_id, customer_id) == (None, int(customer["id"]))

    # A team invite that was never accepted does not take over the homeowner passkey.
    monkeypatch.setattr(
        app,
        "get_staff_user_by_email",
        lambda email: {"id": 999, "email": email, "is_active": True, "invite_pending": True},
    )
    assert app.resolve_passkey_login("owner@example.com")[0] == "customer"


def test_removed_passkey_disappears_from_the_list_and_cannot_sign_in(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    customer = app.create_customer_user("owner@example.com", "Home Owner")
    authorize_account("acct-1001", email="owner@example.com")
    server = install_fake_passkeys(monkeypatch)
    passkey = add_passkey(server, "customer", customer["id"], "Old phone")
    client = app.web_app.test_client()
    customer_sign_in(client)
    assert b"Old phone" in client.get("/customer/security").data

    removed = client.post(f"/customer/passkeys/{passkey['id']}/delete", follow_redirects=True)

    assert b"Passkey removed." in removed.data
    assert b"Old phone" not in removed.data
    assert b"No passkeys are saved for this account yet." in removed.data
    client.post("/logout")
    _, finish, _, customer_id = passkey_sign_in(client, "owner@example.com")
    assert finish.status_code == 400
    assert customer_id is None


def test_removed_team_passkey_disappears_from_security_page(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    server = install_fake_passkeys(monkeypatch)
    client = app.web_app.test_client()
    bootstrap_staff()
    staff_user = app.get_staff_user_by_email("commission@example.gov")
    passkey = add_passkey(server, "staff", staff_user["id"], "Office desktop")
    email_token_sign_in(client, "commission@example.gov")
    assert b"Office desktop" in client.get("/staff/security").data

    removed = client.post(f"/staff/security/passkeys/{passkey['id']}/delete", follow_redirects=True)

    assert b"Passkey removed." in removed.data
    assert b"Office desktop" not in removed.data


def test_customer_passkey_enrollment_login_and_account_ui(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    customer = app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    authorize_account("acct-1001", email="owner@example.com")
    app.save_account_profile("acct-1001", display_name="Main House")
    server = install_fake_passkeys(monkeypatch)
    client = app.web_app.test_client()

    assert customer_sign_in(client).status_code == 302
    account_page = client.get("/customer/security")
    start_response = client.post("/customer/passkeys/start", data={"nickname": "Phone"})
    finish_response = client.post("/customer/passkeys/finish", json={"id": "ignored"})

    with app.get_db_connection() as conn:
        credential = conn.execute(
            """
            SELECT credential_id, nickname, sign_count, is_active
            FROM passkey_credentials
            WHERE actor_kind = 'customer' AND actor_id = ?
            """,
            (int(customer["id"]),),
        ).fetchone()
    with client.session_transaction() as browser_session:
        saved_auth_version = browser_session.get("customer_auth_version")

    client.post("/logout")
    login_start = client.post(
        "/login/passkey/start",
        data={"email": "owner@example.com", "next": "/customer/account"},
    )
    login_finish = client.post("/login/passkey/finish", json={"id": "ignored"})
    with client.session_transaction() as browser_session:
        signed_in_id = browser_session.get("customer_user_id")
        signed_in_auth_version = browser_session.get("customer_auth_version")

    assert b"Passkeys" in account_page.data
    assert start_response.status_code == 200
    assert start_response.get_json()["publicKey"]["challenge"] == "register-challenge"
    assert finish_response.status_code == 200
    assert credential["nickname"] == "Phone"
    assert credential["sign_count"] == 7
    assert credential["is_active"] == 1
    assert saved_auth_version == app.get_customer_user_by_id(int(customer["id"]))["auth_version"]
    assert login_start.status_code == 200
    assert login_start.get_json()["publicKey"]["challenge"] == "login-challenge"
    assert login_finish.status_code == 200
    assert login_finish.get_json()["redirect"] == "/customer/account"
    assert signed_in_id == int(customer["id"])
    assert signed_in_auth_version == app.get_customer_user_by_id(int(customer["id"]))["auth_version"]
    assert server.begin_calls[0]["mode"] == "register"
    assert server.begin_calls[1]["mode"] == "authenticate"


def test_security_headers_and_cookie_flags_are_set(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    response = app.web_app.test_client().get("/first-run")

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert "https://login.duke-energy.com" not in response.headers["Content-Security-Policy"]
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert "SameSite=Lax" in response.headers["Set-Cookie"]


def test_customer_report_downloads_are_bound_to_account_access(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("account-a", display_name="Household A")
    app.save_account_profile("account-b", display_name="Household B")
    app.create_customer_user("a@example.com", "Customer A", "customer-password-123")
    app.create_customer_user("b@example.com", "Customer B", "customer-password-123")
    app.add_account_access_email("account-a", "a@example.com", access_level="Manager")
    app.add_account_access_email("account-b", "b@example.com", access_level="Manager")
    report_path = tmp_path / "output" / "account-a-report.csv"
    report_path.write_text("date,total_kwh\n2026-01-01,12.3\n", encoding="utf-8")
    unregistered_path = tmp_path / "output" / "old-unregistered-report.csv"
    unregistered_path.write_text("private\n", encoding="utf-8")
    app.register_report_artifacts("account-a", [report_path])

    customer_a = app.web_app.test_client()
    customer_b = app.web_app.test_client()
    assert customer_sign_in(customer_a, "a@example.com").status_code == 302
    assert customer_sign_in(customer_b, "b@example.com").status_code == 302

    allowed = customer_a.get(f"/reports/{report_path.name}")
    denied = customer_b.get(f"/reports/{report_path.name}")
    unregistered = customer_a.get(f"/reports/{unregistered_path.name}")

    assert allowed.status_code == 200
    assert b"2026-01-01,12.3" in allowed.data
    assert denied.status_code == 404
    assert unregistered.status_code == 404


def test_generated_report_names_do_not_collide_within_the_same_second(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)

    first = app.build_output_path(Path("combined-history.xml"))
    second = app.build_output_path(Path("combined-history.xml"))
    first_comparison = app.build_compare_output_path(Path("earlier.xml"), Path("later.xml"))
    second_comparison = app.build_compare_output_path(Path("earlier.xml"), Path("later.xml"))

    assert first != second
    assert first_comparison != second_comparison


def test_supported_feeds_endpoint_returns_registry(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    response = client.get("/api/supported-feeds")
    payload = response.get_json()

    assert response.status_code == 200
    assert {item["adapter_id"] for item in payload["supported_feeds"]} == {
        "green_button_espi",
        "duke_style_interval_xml",
        "utility_interval_csv",
    }


def test_utility_access_guides_cover_manual_connect_and_ncuc_paths():
    guides = app.list_utility_access_guides()

    assert {guide["id"] for guide in guides} == {
        "duke_download",
        "green_button_connect",
        "ncuc_data_access",
        "xcel_download",
    }
    assert not any("helper" in str(guide).lower() for guide in guides)
    duke_guide = next(guide for guide in guides if guide["id"] == "duke_download")
    assert duke_guide["action_label"] == "Open Duke Usage Details"
    assert duke_guide["action_url"] == "https://www.duke-energy.com/my-account/usage?tab=day"
    assert "Usage Details" in duke_guide["summary"]
    assert any("Green Button" in guide["name"] for guide in guides)
    assert any("NCUC" in guide["action_label"] for guide in guides)


def test_build_weather_context_classifies_heat_storm_and_mild_days():
    hot = app.build_weather_context(
        {
            "available": True,
            "location_name": "Charlotte, North Carolina, United States",
            "summary": {
                "high_temp_f": 95.0,
                "low_temp_f": 76.0,
                "high_apparent_f": 101.2,
                "precipitation_in": 0.0,
                "max_wind_mph": 9.0,
                "conditions": "Clear",
            },
        }
    )
    storm = app.build_weather_context(
        {
            "available": True,
            "location_name": "Charlotte, North Carolina, United States",
            "summary": {
                "high_temp_f": 67.0,
                "low_temp_f": 54.0,
                "high_apparent_f": 67.0,
                "precipitation_in": 0.8,
                "max_wind_mph": 31.0,
                "conditions": "Thunderstorm",
            },
        }
    )
    mild = app.build_weather_context(
        {
            "available": True,
            "location_name": "Charlotte, North Carolina, United States",
            "summary": {
                "high_temp_f": 72.0,
                "low_temp_f": 55.0,
                "high_apparent_f": 72.0,
                "precipitation_in": 0.0,
                "max_wind_mph": 7.0,
                "conditions": "Mostly clear",
            },
        }
    )

    assert hot["signals"] == ["unusual_heat"]
    assert hot["effect"] == "plausible_explanation"
    assert "hot weather" in hot["summary"].lower()
    assert storm["signals"] == ["storm_conditions"]
    assert storm["effect"] == "plausible_explanation"
    assert "storm" in storm["summary"].lower()
    assert mild["signals"] == []
    assert mild["effect"] == "makes_spike_stand_out"
    assert "stand out" in mild["summary"].lower()


def test_ensure_schema_ready_uses_postgres_advisory_lock(monkeypatch):
    executed = []
    migrated = {"count": 0}

    class FakeConn:
        kind = "postgres"
        target_label = "postgresql://home-energy-watch@db.example/homeenergywatch"

        def execute(self, query, params=None):
            executed.append((query, params))
            return None

        def commit(self):
            migrated["committed"] = migrated.get("committed", 0) + 1

        def rollback(self):
            migrated["rolled_back"] = migrated.get("rolled_back", 0) + 1

    def fake_migrate(conn):
        assert conn.kind == "postgres"
        migrated["count"] += 1

    app.SCHEMA_READY_TARGETS.clear()
    monkeypatch.setattr(app, "migrate_database", fake_migrate)

    app.ensure_schema_ready(FakeConn())

    assert executed == [("SELECT pg_advisory_xact_lock(?)", (app.POSTGRES_SCHEMA_LOCK_KEY,))]
    assert migrated["count"] == 1
    assert migrated["committed"] == 1
    assert "postgresql://home-energy-watch@db.example/homeenergywatch" in app.SCHEMA_READY_TARGETS


def test_day_detail_api_returns_series_and_inventory(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    history = tmp_path / "input" / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="Test Home")
    app.save_account_profile("acct-1", display_name="Test Home", baseline_date="2024-01-02")
    app.add_load_item("acct-1", label="Water heater", quantity=1, watts_each=4500, include_when_off=False)
    app.add_load_item("acct-1", label="Router", quantity=1, watts_each=15, include_when_off=True)

    client = app.web_app.test_client()
    sign_in(client)
    response = client.get(
        "/api/day-detail",
        query_string={
            "account_number": "acct-1",
            "date": "2024-01-01",
            "tz": "America/New_York",
            "night_start": "02:00",
            "night_end": "04:00",
            "min_night_kw": "1.0",
            "night_multiplier": "2.0",
        },
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["date"] == "2024-01-01"
    assert payload["series"]["current"]
    assert payload["previous_day"] is None
    assert payload["baseline_day"]["date"] == "2024-01-02"
    assert payload["load_summary"]["all_on_kw"] == 4.515


def test_day_detail_api_loads_weather_for_selected_date(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    history = tmp_path / "input" / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="Test Home")
    app.save_account_profile("acct-1", display_name="Test Home")

    calls = []

    def fake_load_day_weather(account_number, weather_date, tz_name):
        calls.append((account_number, weather_date, tz_name))
        return {
            "available": True,
            "date": weather_date,
            "location_name": "Charlotte, North Carolina, United States",
            "summary": {
                "high_temp_f": 47.8,
                "low_temp_f": 27.7,
                "high_apparent_f": 42.2,
                "precipitation_in": 0.0,
                "max_wind_mph": 8.7,
                "conditions": "Clear",
            },
            "hourly": [{"hour": "02:00", "temperature_f": 33.3, "weather_label": "Clear"}],
        }

    monkeypatch.setattr(app, "load_day_weather", fake_load_day_weather)

    client = app.web_app.test_client()
    sign_in(client)
    response = client.get(
        "/api/day-detail",
        query_string={
            "account_number": "acct-1",
            "date": "2024-01-02",
            "tz": "America/New_York",
            "night_start": "02:00",
            "night_end": "04:00",
            "min_night_kw": "1.0",
            "night_multiplier": "2.0",
        },
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert calls == [("acct-1", "2024-01-02", "America/New_York")]
    assert payload["date"] == "2024-01-02"
    assert payload["weather"]["date"] == "2024-01-02"
    assert payload["weather"]["summary"]["low_temp_f"] == 27.7


def test_day_detail_api_includes_notes_for_selected_day(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    history = tmp_path / "input" / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="Test Home")
    app.save_account_profile("acct-1", display_name="Test Home")
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    owner = app.get_customer_user_by_email("owner@example.com")
    app.add_account_access_email("acct-1", "owner@example.com", full_name="Home Owner", access_level="Manager")
    app.add_customer_account_note(
        "acct-1",
        owner,
        "2024-01-01",
        "Turned off the garage breaker and the overnight load stayed high.",
    )

    client = app.web_app.test_client()
    sign_in(client)
    response = client.get(
        "/api/day-detail",
        query_string={
            "account_number": "acct-1",
            "date": "2024-01-01",
            "tz": "America/New_York",
            "night_start": "02:00",
            "night_end": "04:00",
            "min_night_kw": "1.0",
            "night_multiplier": "2.0",
        },
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["note_count"] == 1
    assert payload["notes"][0]["note_date"] == "2024-01-01"
    assert "garage breaker" in payload["notes"][0]["body"]


def test_review_dashboard_renders_note_markers_and_modal_shell(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    history = tmp_path / "input" / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="Test Home")
    app.save_account_profile("acct-1", display_name="Test Home")
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    owner = app.get_customer_user_by_email("owner@example.com")
    app.add_account_access_email("acct-1", "owner@example.com", full_name="Home Owner", access_level="Manager")
    app.add_customer_account_note(
        "acct-1",
        owner,
        "2024-01-01",
        "Breaker test: turned off one garage breaker and checked the next overnight reading.",
    )

    client = app.web_app.test_client()
    sign_in(client)
    response = client.get("/days", query_string={"account_number": "acct-1"})

    assert response.status_code == 200
    # The day table marks the day; its notes open on a click, not out in the open.
    assert b'data-note-date="2024-01-01"' in response.data
    assert b'id="note-modal"' in response.data
    assert b'id="detail-note-button"' not in response.data and b"notes-block" not in response.data
    assert b"Highest typical use:" in client.get("/hourly", query_string={"account_number": "acct-1"}).data
    assert b"Highest typical use:" not in client.get("/", query_string={"account_number": "acct-1"}).data


def test_history_page_offers_saved_history_date_comparison(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    client = app.web_app.test_client()
    sign_in(client)
    app.save_account_profile("acct-1", display_name="Maple Street")

    response = client.get("/history")

    assert response.status_code == 200
    assert b"Upload the export." in response.data
    assert b'name="xml_file"' in response.data
    assert b"Compare two periods from your saved history." not in response.data
    response = client.get("/compare")
    assert response.status_code == 200
    assert b"Compare two periods from your saved history." in response.data
    assert b"data-range-picker" in response.data
    assert b'action="/compare"' in response.data
    assert b'name="left_start"' in response.data
    assert b'name="right_start"' in response.data
    assert b"Build comparison packet" in response.data
    assert b"Customer data permission must be active" in response.data


def test_customer_owner_can_upload_and_compare_without_active_data_permission(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    stub_utility_lookup(monkeypatch, company="Duke Energy Progress, LLC")
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.save_account_profile("acct-1", display_name="Main house", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-1", {"address": "1 Main Street", "zip_code": "27601"})
    app.add_account_access_email("acct-1", "owner@example.com", full_name="Home Owner", access_level="Manager")
    client = app.web_app.test_client()
    customer_sign_in(client)

    history_page = client.get("/customer/history", query_string={"account_number": "acct-1"})
    upload = client.post(
        "/analyze",
        data={
            "account_number": "acct-1",
            "xml_file": (BytesIO(FIXTURE.read_bytes()), "history.xml"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    upload = finish_import(client, upload)
    comparison = client.post(
        "/compare",
        data={
            "account_number": "acct-1",
            "left_file": (BytesIO(comparison_csv([("2024-01-01T02:00:00-05:00", "2024-01-01T03:00:00-05:00", 0.5)])), "earlier.csv"),
            "right_file": (BytesIO(comparison_csv([("2024-01-01T02:00:00-05:00", "2024-01-01T03:00:00-05:00", 0.8)])), "later.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )

    assert history_page.status_code == 200
    assert b"You can upload your own utility export right away." in history_page.data
    assert b"Customer data permission must be active before new history can be added." not in history_page.data
    assert b"Customer data permission must be active before exports can be compared." not in history_page.data
    assert upload.status_code == 200
    assert comparison.status_code == 200
    assert app.count_imported_files("acct-1") == 1


def test_staff_cannot_upload_or_compare_history_without_customer_permission(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("acct-1", display_name="Main house")
    client = app.web_app.test_client()
    sign_in(client)

    upload = client.post(
        "/analyze",
        data={
            "account_number": "acct-1",
            "xml_file": (BytesIO(FIXTURE.read_bytes()), "history.xml"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    comparison = client.post(
        "/compare",
        data={
            "account_number": "acct-1",
            "left_file": (BytesIO(comparison_csv([])), "earlier.csv"),
            "right_file": (BytesIO(comparison_csv([])), "later.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )

    assert upload.status_code == 200
    assert b"Customer data permission is required before new history can be added" in upload.data
    assert comparison.status_code == 200
    assert b"Customer data permission is required before exports can be compared" in comparison.data
    assert app.count_imported_files("acct-1") == 0
    assert list((tmp_path / "input").iterdir()) == []


def test_history_notes_are_account_scoped_newest_first_and_owner_deletable(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("acct-1", display_name="Main house")
    app.save_account_profile("acct-2", display_name="Other house")
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    app.create_customer_user("reviewer@example.com", "Account Reviewer", "customer-password-456")
    app.add_account_access_email("acct-1", "owner@example.com", full_name="Home Owner", access_level="Manager")
    app.add_account_access_email(
        "acct-1",
        "reviewer@example.com",
        full_name="Account Reviewer",
        access_level="Manager",
    )
    client = app.web_app.test_client()
    customer_sign_in(client)

    first = client.post(
        "/account/notes",
        data={
            "account_number": "acct-1",
            "note_date": "2024-01-02",
            "body": "First note",
        },
        follow_redirects=False,
    )
    second = client.post(
        "/account/notes",
        data={
            "account_number": "acct-1",
            "note_date": "2024-01-10",
            "body": "Second note",
        },
        follow_redirects=False,
    )

    # Distinct timestamps expose accidental assertions against the deleted note.
    with app.get_db_connection() as conn:
        conn.execute("UPDATE account_notes SET created_at = ? WHERE body = ?", ("2024-01-02T10:00:00", "First note"))
        conn.execute("UPDATE account_notes SET created_at = ? WHERE body = ?", ("2024-01-10T11:00:00", "Second note"))
        conn.commit()

    owner = app.get_customer_user_by_email("owner@example.com")
    notes = app.list_account_notes("acct-1", {"kind": "customer", "user": owner})

    assert first.status_code == 302
    assert second.status_code == 302
    assert [note["body"] for note in notes] == ["Second note", "First note"]
    assert notes[0]["note_date"] == "2024-01-10"
    assert notes[0]["can_delete"] is True
    assert app.list_account_notes("acct-2") == []

    history_page = client.get("/customer/notes", query_string={"account_number": "acct-1"})
    assert history_page.status_code == 200
    assert b"Notes" in history_page.data
    assert b"Add a note" in history_page.data
    assert b"Read note" in history_page.data
    assert b"Created " in history_page.data
    assert b"Delete" not in history_page.data
    assert history_page.data.index(b"Second note") < history_page.data.index(b"First note")

    customer_sign_in(client, email="reviewer@example.com", password="customer-password-456")
    blocked_delete = client.post(
        f"/account/notes/{notes[0]['id']}/delete",
        data={
            "account_number": "acct-1",
        },
        follow_redirects=True,
    )
    assert blocked_delete.status_code == 200
    assert b"You can only delete notes you created." in blocked_delete.data
    assert [note["body"] for note in app.list_account_notes("acct-1", {"kind": "customer", "user": owner})] == [
        "Second note",
        "First note",
    ]

    customer_sign_in(client)
    deleted = client.post(
        f"/account/notes/{notes[0]['id']}/delete",
        data={
            "account_number": "acct-1",
        },
        follow_redirects=False,
    )
    assert deleted.status_code == 302
    assert [note["body"] for note in app.list_account_notes("acct-1", {"kind": "customer", "user": owner})] == [
        "First note",
    ]

    sign_in(client)
    staff_history = client.get("/notes", query_string={"account_number": "acct-1"})
    assert staff_history.status_code == 200
    assert b"First note" in staff_history.data
    assert app.long_datetime(notes[1]["created_at"]).encode() in staff_history.data
    assert app.long_datetime(notes[0]["created_at"]).encode() not in staff_history.data
    assert b"name=\"body\"" not in staff_history.data


def test_web_comparison_upload_creates_downloadable_packet(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-1")

    client = app.web_app.test_client()
    sign_in(client)

    left_csv = comparison_csv(
        [
            ("2024-01-01T02:00:00-05:00", "2024-01-01T03:00:00-05:00", 0.5),
            ("2024-01-01T03:00:00-05:00", "2024-01-01T04:00:00-05:00", 0.5),
            ("2024-01-02T02:00:00-05:00", "2024-01-02T03:00:00-05:00", 0.6),
            ("2024-01-02T03:00:00-05:00", "2024-01-02T04:00:00-05:00", 0.6),
        ]
    )
    right_csv = comparison_csv(
        [
            ("2024-01-01T02:00:00-05:00", "2024-01-01T03:00:00-05:00", 1.2),
            ("2024-01-01T03:00:00-05:00", "2024-01-01T04:00:00-05:00", 1.2),
            ("2024-01-02T02:00:00-05:00", "2024-01-02T03:00:00-05:00", 1.4),
            ("2024-01-02T03:00:00-05:00", "2024-01-02T04:00:00-05:00", 1.4),
        ]
    )

    response = client.post(
        "/compare",
        data={
            "account_number": "acct-1",
            "display_name": "Main house",
            "baseline_date": "",
            "left_file": (BytesIO(left_csv), "earlier.csv"),
            "right_file": (BytesIO(right_csv), "later.csv"),
            "tz": "America/New_York",
            "night_start": "02:00",
            "night_end": "04:00",
            "min_night_kw": "1.0",
            "night_multiplier": "2.0",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert b"Comparison packet" in response.data
    assert b"Matched months" in response.data
    assert b"Total kWh change" in response.data
    assert b"Download Markdown" in response.data
    assert b"Download CSV" in response.data

    packets = list((tmp_path / "output").glob("*.md"))
    csv_artifacts = list((tmp_path / "output").glob("*.csv"))
    assert len(packets) == 1
    assert len(csv_artifacts) == 1
    packet_text = packets[0].read_text()
    csv_text = csv_artifacts[0].read_text()
    assert "# Duke interval comparison" in packet_text
    assert "- Matched months: 1" in packet_text
    assert "- Total kWh: 2.2 -> 5.2 (+3.0 / +136.4%)" in packet_text
    assert "- Overnight baseline: 0.55 kW -> 1.30 kW (+0.75 kW / +136.4%)" in packet_text
    assert "- Flagged nights: 0 -> 2 (+2)" in packet_text
    assert "Biggest follow-up points:" in packet_text
    assert "comparison_label" in csv_text
    assert "January 2024 vs January 2024" in csv_text

    download = client.get(f"/reports/{packets[0].name}")
    assert download.status_code == 200
    assert b"# Duke interval comparison" in download.data
    assert "attachment" in download.headers["Content-Disposition"]

    csv_download = client.get(f"/reports/{csv_artifacts[0].name}")
    assert csv_download.status_code == 200
    assert b"comparison_label" in csv_download.data
    assert "attachment" in csv_download.headers["Content-Disposition"]


def test_database_settings_redact_postgres_password(monkeypatch):
    monkeypatch.setenv("POWER_DATABASE_URL", "postgresql://meter_user:super-secret@db.example.com:5432/power_watch")

    settings = app.get_database_settings()
    status = app.build_database_status()

    assert settings["kind"] == "postgres"
    assert settings["target_label"] == "postgresql://meter_user@db.example.com:5432/power_watch"
    assert status["database_backend"] == "postgres"
    assert "super-secret" not in status["database_target"]


def test_web_routes_render_and_analyze(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True

    client = app.web_app.test_client()

    home = client.get("/")
    assert home.status_code == 302
    assert home.headers["Location"].endswith("/first-run")

    sign_in(client)
    authorize_account("acct-1")
    app.save_household_profile("acct-1", {"address": "1 Main Street, Raleigh, NC", "zip_code": "27601"})
    home = client.get("/")
    assert home.status_code == 200
    assert b"Review" in home.data
    assert b"Bring the utility export into the record." in home.data
    assert b"Commission access" not in home.data
    assert b"House load list" not in home.data

    assert b"Invite staff member" in client.get("/staff", follow_redirects=True).data
    assert b"People with account access" in client.get("/people").data
    assert b"Keep the data source clear." in client.get("/utility").data
    assert b"All in use at once" in client.get("/inventory").data
    assert b"Files that work today" in client.get("/history").data
    assert b"Utility interval history" in client.get("/history").data
    assert b"Interval spreadsheet" in client.get("/history").data

    with FIXTURE.open("rb") as handle:
        response = client.post(
            "/analyze",
            data={
                "account_number": "acct-1",
                "display_name": "Main house",
                "baseline_date": "2024-01-02",
                "xml_file": (handle, "sample_interval.xml"),
                "tz": "America/New_York",
                "night_start": "02:00",
                "night_end": "04:00",
                "min_night_kw": "1.0",
                "night_multiplier": "2.0",
            },
            content_type="multipart/form-data",
        )

    response = finish_import(client, response)
    assert response.status_code == 200
    # The upload answers with what was added, and nothing else: the figures are on the pages that show them.
    assert b"Your file was added." in response.data and b"Added 6 new readings." in response.data
    assert b"Last import" not in response.data
    days = client.get("/days", query_string={"account_number": "acct-1"}).data
    # The daily report is the list of days; each day opens its own report.
    assert b"Day inspector" not in days and b"All-on check" not in days
    assert b"Open a day to see its full report" in days
    day_page = client.get("/day-report", query_string={"account_number": "acct-1", "date": "2024-01-01"}).data
    assert b"Compare appliance use" in day_page and b"Notes for this day" in day_page
    assert b"Spike intervals" in client.get("/alerts", query_string={"account_number": "acct-1"}).data
    # Adding the file wrote no report. The report is asked for afterwards, as its own step.
    assert b"New readings added" in response.data and b"Already saved" in response.data
    assert not list((tmp_path / "output").glob("*.csv")) and not list((tmp_path / "output").glob("*.json"))
    assert b"Build a report of all days" in response.data
    response = client.post("/history-report", data={"account_number": "acct-1"})
    assert response.status_code == 200
    assert b"Download CSV" in response.data
    assert b"Download JSON" in response.data
    assert b"Last import" not in response.data
    assert list((tmp_path / "output").glob("*.csv"))
    assert list((tmp_path / "output").glob("*.json"))


def test_web_analyze_does_not_fetch_weather_during_upload(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-1")
    app.save_household_profile(
        "acct-1",
        {"address": "1 Main Street, Raleigh, NC", "zip_code": "27601"},
    )

    def fail_weather(*args, **kwargs):
        raise AssertionError("weather must not block an upload")

    monkeypatch.setattr(app, "load_weather_contexts_for_suspicious_days", fail_weather)
    monkeypatch.setattr(app, "load_day_weather", fail_weather)

    client = app.web_app.test_client()
    sign_in(client)
    with FIXTURE.open("rb") as handle:
        response = client.post(
            "/analyze",
            data={
                "account_number": "acct-1",
                "xml_file": (handle, "sample_interval.xml"),
                "tz": "America/New_York",
                "night_start": "02:00",
                "night_end": "04:00",
                "min_night_kw": "1.0",
                "night_multiplier": "2.0",
            },
            content_type="multipart/form-data",
        )

    response = finish_import(client, response)
    assert response.status_code == 200
    assert b"Weather loads when you open a day." not in response.data


def test_spike_table_renders_from_and_to_readings(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    stub_utility_lookup(monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-1")
    app.save_household_profile("acct-1", {"address": "1 Main Street, Raleigh, NC", "zip_code": "27601"})

    client = app.web_app.test_client()
    sign_in(client)
    with DUKE_FIXTURE.open("rb") as handle:
        response = client.post(
            "/analyze",
            data={
                "account_number": "acct-1",
                "xml_file": (handle, "duke_interval_block.xml"),
                "tz": "America/New_York",
                "night_start": "02:00",
                "night_end": "04:00",
                "min_night_kw": "1.0",
                "night_multiplier": "2.0",
            },
            content_type="multipart/form-data",
        )

    response = finish_import(client, response)
    assert response.status_code == 200
    response = client.get("/alerts", query_string={"account_number": "acct-1"})
    assert response.status_code == 200
    assert b"From kW" in response.data
    assert b"To kW" in response.data
    assert b"Above normal" in response.data
    # Sorting is by clicking the column headings, which replaced the Sort list.
    assert b'data-spike-sort="delta_kw" href="/alerts?account_number=acct-1&amp;sort=delta_kw&amp;dir=desc#spike-intervals">Change</a>' in response.data
    assert b'data-spike-sort="kw" href="/alerts?account_number=acct-1&amp;sort=kw&amp;dir=desc#spike-intervals">To kW</a>' in response.data
    assert b'data-spike-sort="excess_kw" href="/alerts?account_number=acct-1&amp;sort=excess_kw&amp;dir=desc#spike-intervals">Above normal</a>' in response.data
    # Paging is by links from the server, and the page no longer carries every jump as data.
    assert b'<span class="button-secondary button-small is-disabled" aria-disabled="true">Next</span>' in response.data
    assert b"spike-interval-data" not in response.data
    assert b"12:15 a.m." in response.data
    assert b"12:30 a.m." in response.data
    assert b"1.32 kW" in response.data
    assert b"3.28 kW" in response.data
    assert b"Normal overnight level:" not in response.data


def test_index_shows_latest_analysis_for_the_account_with_readings(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    history = tmp_path / "input" / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1")

    client = app.web_app.test_client()
    sign_in(client)
    home = client.get("/")

    assert home.status_code == 200
    assert b"Commission Review" in home.data
    # The overview is statistics and the rule read-out; the rest have their own pages.
    assert b"What the current rules picked out" in home.data and b"dashboard-links" in home.data
    assert b"Median kilowatts by hour" not in home.data and b"Upload more history" not in home.data
    assert b"What the current rules picked out" not in client.get("/alerts").data
    assert b"Interval-level jumps" in client.get("/alerts").data
    assert b"Reading this chart" in client.get("/hourly").data
    assert b"data-day-table-body" in client.get("/days").data


def test_commissioner_can_invite_staff(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True

    client = app.web_app.test_client()
    sign_in(client)
    response = client.post(
        "/staff/invite",
        data={
            "full_name": "Analyst Two",
            "email": "analyst@example.gov",
            "role": "Analyst",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b"Latest setup link" in response.data
    assert b"Analyst Two" in response.data


def test_commissioner_can_suspend_staff_and_revoke_their_session(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    analyst = app.accept_staff_invite(invite["token"], "analyst-password-123")
    analyst_client = app.web_app.test_client()
    email_token_sign_in(analyst_client, "analyst@example.gov")
    commissioner_client = app.web_app.test_client()
    sign_in(commissioner_client)

    response = commissioner_client.post(
        f"/staff/{analyst['id']}/access",
        data={"role": "Analyst", "status": "inactive"},
        follow_redirects=True,
    )
    updated = app.get_staff_user_by_id(int(analyst["id"]))
    stale_session = analyst_client.get("/")
    with app.get_db_connection() as conn:
        event = conn.execute(
            "SELECT metadata_json FROM audit_events WHERE action = 'staff.access_updated' ORDER BY id DESC LIMIT 1"
        ).fetchone()

    assert response.status_code == 200
    assert b"Access for Analyst One was updated" in response.data
    assert updated["is_active"] is False
    assert updated["auth_version"] > analyst["auth_version"]
    assert stale_session.status_code == 302
    assert "/login" in stale_session.headers["Location"]
    metadata = json.loads(event["metadata_json"])
    assert metadata["previous_status"] == "active"
    assert metadata["status"] == "inactive"


def test_staff_access_management_requires_commissioner_and_protects_self(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    analyst = app.accept_staff_invite(invite["token"], "analyst-password-123")
    commissioner_client = app.web_app.test_client()
    sign_in(commissioner_client)

    self_change = commissioner_client.post(
        f"/staff/{commissioner['id']}/access",
        data={"role": "Analyst", "status": "inactive"},
        follow_redirects=True,
    )
    analyst_client = app.web_app.test_client()
    email_token_sign_in(analyst_client, "analyst@example.gov")
    forbidden = analyst_client.post(
        f"/staff/{commissioner['id']}/access",
        data={"role": "Analyst", "status": "inactive"},
        follow_redirects=False,
    )

    unchanged = app.get_staff_user_by_id(int(commissioner["id"]))
    assert self_change.status_code == 200
    assert b"Ask another admin to change your access" in self_change.data
    assert unchanged["role"] == "Owner"
    assert unchanged["is_active"] is True
    assert forbidden.status_code == 302
    assert forbidden.headers["Location"].endswith("/")


def test_commissioner_can_reset_other_staff_mfa_and_revoke_their_session(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    analyst = app.accept_staff_invite(invite["token"], "analyst-password-123")
    _, enrollment = enroll_staff_mfa(int(analyst["id"]))
    analyst_session = app.web_app.test_client()
    email_token_sign_in(analyst_session, "analyst@example.gov")
    analyst_session.post(
        "/staff/mfa/challenge",
        data={"code": enrollment["recovery_codes"][0]},
    )
    assert analyst_session.get("/").status_code == 200

    commissioner_session = app.web_app.test_client()
    sign_in(commissioner_session)
    confirmation = commissioner_session.get(f"/staff/{analyst['id']}/mfa/reset")
    response = commissioner_session.post(
        f"/staff/{analyst['id']}/mfa/reset",
        follow_redirects=True,
    )
    updated = app.get_staff_user_by_id(int(analyst["id"]))
    stale_session = analyst_session.get("/", follow_redirects=False)
    with app.get_db_connection() as conn:
        event = conn.execute(
            """
            SELECT actor_id, target_id, metadata_json
            FROM audit_events
            WHERE action = 'staff.mfa_reset_by_commissioner'
            ORDER BY id DESC LIMIT 1
            """
        ).fetchone()

    assert confirmation.status_code == 200
    assert b"Reset Analyst One's authenticator?" in confirmation.data
    assert response.status_code == 200
    assert b"Authenticator protection for Analyst One was reset" in response.data
    assert updated["mfa_enabled"] is False
    assert app.count_staff_mfa_recovery_codes(int(analyst["id"])) == 0
    assert updated["role"] == "Analyst"
    assert updated["is_active"] is True
    assert app.authenticate_staff_user("analyst@example.gov", "analyst-password-123")["id"] == analyst["id"]
    assert stale_session.status_code == 302
    assert "/login" in stale_session.headers["Location"]
    assert int(event["actor_id"]) == int(commissioner["id"])
    assert str(event["target_id"]) == str(analyst["id"])
    assert json.loads(event["metadata_json"])["target_role"] == "Analyst"

    monkeypatch.setenv("POWER_STAFF_MFA_REQUIRED", "true")
    fresh_session = app.web_app.test_client()
    email_token_sign_in(fresh_session, "analyst@example.gov")
    required_setup = fresh_session.get("/", follow_redirects=False)
    assert required_setup.status_code == 302
    assert required_setup.headers["Location"].endswith("/staff/security")


def test_commissioner_cannot_reset_their_own_mfa(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    _, enrollment = enroll_staff_mfa(int(commissioner["id"]))
    client = app.web_app.test_client()
    email_token_sign_in(client, "commission@example.gov")
    client.post(
        "/staff/mfa/challenge",
        data={"code": enrollment["recovery_codes"][0]},
    )

    confirmation = client.get(
        f"/staff/{commissioner['id']}/mfa/reset",
        follow_redirects=True,
    )
    response = client.post(
        f"/staff/{commissioner['id']}/mfa/reset",
        follow_redirects=True,
    )

    assert confirmation.status_code == 200
    assert response.status_code == 200
    assert b"Another commissioner must reset your authenticator" in confirmation.data
    assert b"Another commissioner must reset your authenticator" in response.data
    assert app.get_staff_user_by_id(int(commissioner["id"]))["mfa_enabled"] is True
    assert app.count_staff_mfa_recovery_codes(int(commissioner["id"])) == app.MFA_RECOVERY_CODE_COUNT - 1


def test_analyst_cannot_reset_another_staff_members_mfa(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    commissioner = app.create_first_staff_user(
        "commission@example.gov",
        "Commissioner One",
        "test-password-123",
    )
    enroll_staff_mfa(int(commissioner["id"]))
    invite = app.invite_staff_user(
        "analyst@example.gov",
        "Analyst One",
        "Analyst",
        invited_by_id=int(commissioner["id"]),
    )
    analyst = app.accept_staff_invite(invite["token"], "analyst-password-123")
    client = app.web_app.test_client()
    email_token_sign_in(client, "analyst@example.gov")

    confirmation = client.get(
        f"/staff/{commissioner['id']}/mfa/reset",
        follow_redirects=False,
    )
    response = client.post(
        f"/staff/{commissioner['id']}/mfa/reset",
        follow_redirects=False,
    )

    assert confirmation.status_code == 302
    assert confirmation.headers["Location"].endswith("/")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")
    assert app.get_staff_user_by_id(int(commissioner["id"]))["mfa_enabled"] is True
    assert app.get_staff_user_by_id(int(analyst["id"]))["role"] == "Analyst"


def test_equipment_history_preserves_replacements_and_estimates_active_load(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.add_equipment_history(
        "timeline-account",
        category="water_heating",
        label="80-gallon electric water heater",
        active_from="2020-01-01",
        active_until="2024-01-15",
        watts_each=4500,
        annual_hours=8760,
        duty_cycle=0.12,
    )
    app.add_equipment_history(
        "timeline-account",
        category="water_heating",
        label="Gas tankless water heater",
        active_from="2024-01-16",
        fuel_type="gas",
        watts_each=100,
        annual_hours=8760,
        duty_cycle=0.2,
    )
    app.add_equipment_history(
        "timeline-account",
        category="water_heating",
        label="Small summer electric tankless heater",
        active_from="2024-06-01",
        fuel_type="electric",
        watts_each=3000,
        annual_hours=2200,
        duty_cycle=0.1,
        season_start="04-01",
        season_end="10-31",
    )

    history = app.list_equipment_history("timeline-account")
    winter = app.estimate_equipment_loads(history, "2023-12-01")
    post_replacement_winter = app.estimate_equipment_loads(history, "2024-12-01")
    current = app.estimate_equipment_loads(history, "2024-07-01")

    assert len(history) == 3
    assert winter["theoretical_max_kw"] == 4.5
    assert post_replacement_winter["theoretical_max_kw"] == 0.0
    assert current["theoretical_max_kw"] == 3.0
    assert current["active_equipment"][0]["fuel_type"] == "gas"


def test_equipment_proposal_requires_confirmation_and_saves_confirmed_dates(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    account = authorize_account("onboarding-account", email="onboarding@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client, "onboarding@example.com")
    proposal_response = client.post(
        "/api/equipment-proposal",
        json={
            "account_number": account["account_number"],
            "statement": "I had an 80-gallon electric water heater, then replaced it with a gas tankless water heater.",
        },
    )
    assert proposal_response.status_code == 200
    proposal = proposal_response.get_json()["proposal"]
    assert proposal_response.get_json()["requires_confirmation"] is True
    assert len(proposal) == 2
    for index, item in enumerate(proposal):
        item["active_from"] = f"202{index}-01-01"
    confirmed = client.post(
        "/api/equipment-proposal/confirm",
        json={"account_number": account["account_number"], "proposal": proposal},
    )
    assert confirmed.status_code == 200
    assert len(confirmed.get_json()["equipment"]) == 2

    question = {"account_number": account["account_number"], "question": "What is my modeled annual use?"}
    # The Guide is switched off unless the site turns it back on.
    assert client.post("/api/household-assistant", json=question).status_code == 404
    assert client.get("/api/household-assistant/history", query_string={"account_number": account["account_number"]}).status_code == 404
    monkeypatch.setenv("POWER_HOUSEHOLD_GUIDE", "1")
    answer = client.post("/api/household-assistant", json=question)
    assert answer.status_code == 200
    assert answer.get_json()["interaction"]["id"] > 0
    history = client.get(
        "/api/household-assistant/history",
        query_string={"account_number": account["account_number"]},
    )
    assert history.status_code == 200
    assert history.get_json()["interactions"][0]["question"] == "What is my modeled annual use?"


def test_provider_must_come_from_the_list(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.save_account_profile("acct-pick", display_name="Main house", energy_company="Duke Energy Progress, LLC")
    app.save_household_profile("acct-pick", {"address": "1 Main Street", "zip_code": "27601"})
    authorize_account("acct-pick", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)
    response = client.post("/account", data={
        "original_account_number": "acct-pick", "account_number": "acct-pick",
        "energy_company": "Made Up Power Co", "address": "1 Main Street", "zip_code": "27601",
    }, follow_redirects=True)
    assert b"Choose your electric company from the list" in response.data
    assert app.find_account("acct-pick")["energy_company"] == "Duke Energy Progress, LLC"
    # Keeping the saved company is always allowed, even when it came from a ZIP match.
    assert app.clean_selected_energy_company("duke energy progress, llc", allowed_current="Duke Energy Progress, LLC") == "Duke Energy Progress, LLC"
    assert app.clean_selected_energy_company("") is None


@pytest.mark.parametrize("field,value,message", [
    ("min_night_kw", "nan", "Enter a number for the minimum night kW"),
    ("min_night_kw", "inf", "Enter a number for the minimum night kW"),
    ("min_night_kw", "-1", "must be at least 0"),
    ("night_multiplier", "abc", "Enter a number for the night multiplier"),
    ("night_multiplier", "0.5", "must be at least 1"),
    ("night_start", "25:00", "Enter the night start as a time"),
    ("night_end", "noon", "Enter the night end as a time"),
    ("tz", "Mars/Olympus_Mons", "Choose a time zone from the list"),
])
def test_alert_rule_settings_reject_wrong_types(field, value, message):
    with pytest.raises(ValueError, match=message):
        app.parse_settings({field: value})


def test_alert_rule_settings_accept_valid_values():
    settings = app.parse_settings({"tz": "America/Denver", "night_start": "1:30", "night_end": "04:00",
                                   "min_night_kw": "0.5", "night_multiplier": "2"})
    assert settings == {"tz": "America/Denver", "night_start": "01:30", "night_end": "04:00",
                        "min_night_kw": 0.5, "night_multiplier": 2.0}
    assert app.parse_settings({})["tz"] == app.DEFAULT_TZ


def test_number_fields_reject_non_numbers_on_the_server(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-num", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)
    for quantity, watts, message in (("two", "100", b"Enter a number for the quantity"),
                                     ("1.5", "100", b"Enter a whole number for the quantity"),
                                     ("1", "nan", b"Enter a number for the wattage"),
                                     ("1", "1e9", b"wattage must be no more than")):
        client.post("/load-items", data={"account_number": "acct-num", "label": "Heater",
                                         "quantity": quantity, "watts_each": watts})
        with client.session_transaction() as flask_session:
            flashed = " ".join(text for _, text in flask_session.pop("_flashes", []))
        assert message.decode() in flashed, (quantity, watts, flashed)
    assert app.list_load_items("acct-num") == []
    bad_rules = client.post("/compare", data={"account_number": "acct-num", "min_night_kw": "lots",
                                              "left_start": "2024-01-01", "left_end": "2024-01-02",
                                              "right_start": "2024-01-03", "right_end": "2024-01-04"})
    assert bad_rules.status_code == 302
    with client.session_transaction() as flask_session:
        flashed = " ".join(text for _, text in flask_session.pop("_flashes", []))
    assert "Enter a number for the minimum night kW" in flashed
    detail = client.get("/api/day-detail", query_string={"account_number": "acct-num", "tz": "Nowhere/Here"})
    assert detail.status_code == 400


def test_equipment_and_affiliate_values_are_type_checked(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="share of time running"):
        app.add_equipment_history("acct-eq", category="heating", label="Heat strip", active_from="2024-01-01", duty_cycle="2")
    with pytest.raises(ValueError, match="season start"):
        app.add_equipment_history("acct-eq", category="heating", label="Heat strip", active_from="2024-01-01", season_start="13-40")
    with pytest.raises(ValueError, match="fuel type"):
        app.add_equipment_history("acct-eq", category="heating", label="Heat strip", active_from="2024-01-01", fuel_type="plutonium")
    with pytest.raises(ValueError, match="active date"):
        app.add_equipment_history("acct-eq", category="heating", label="Heat strip", active_from="last week")
    with pytest.raises(ValueError, match="referral percentage"):
        app.create_affiliate_account("Partner", "p@example.com", "partner", "ten")
    with pytest.raises(ValueError, match="payout method"):
        app.create_affiliate_account("Partner", "p@example.com", "partner", "10", "cash app", "x")


def test_history_page_is_not_tied_to_one_utility(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-x", email="owner@example.com")
    app.save_account_profile("acct-x", energy_company="Xcel Energy")
    client = app.web_app.test_client()
    customer_sign_in(client)
    page = client.get("/customer/history", query_string={"account_number": "acct-x"})
    document = lxml_html.fromstring(page.data)
    upload_text = " ".join(document.xpath('//section[@id="history-import"]//p[contains(@class, "plain-note")]//text()'))
    assert "Duke" not in upload_text
    assert document.xpath('//a[contains(@href, "/customer/get-history?account_number=acct-x")]')
    guide = lxml_html.fromstring(client.get("/customer/get-history", query_string={"account_number": "acct-x"}).data)
    assert guide.xpath('//*[@data-selected-utility]/@data-selected-utility') == ["xcel"]
    # The upload page is for the file. The time zone and the other rules have their own page.
    assert not document.xpath('//select[@name="tz"]') and not document.xpath('//input[@name="tz"]')
    assert b"Alert rules" not in lxml_html.tostring(document.xpath('//section[@id="history-import"]')[0])
    rules = lxml_html.fromstring(client.get("/alert-rules", query_string={"account_number": "acct-x"}).data)
    assert rules.xpath('//select[@name="tz"]/option[@value="America/Denver"]')


def test_each_section_has_its_own_page_and_menu_entry(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    history = tmp_path / "input" / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="Test Home")
    authorize_account("acct-1", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)
    pages = {
        "/customer": b"home-cards",
        "/customer/alerts": b"Interval-level jumps",
        "/customer/days": b"data-day-table-body",
        "/customer/hourly": b"Reading this chart",
        "/customer/home-setup": b"Tell us what is in the house",
        "/customer/compare": b"data-range-picker",
        "/customer/history": b'name="xml_file"',
        "/customer/get-history": b"guide-index",
        "/customer/notes": b"Add a note",
    }
    for path, marker in pages.items():
        response = client.get(path, query_string={"account_number": "acct-1"})
        assert response.status_code == 200, path
        assert marker in response.data, path
        document = lxml_html.fromstring(response.data)
        assert len(document.xpath('//nav[@aria-label="Main menu"]//a[@aria-current]')) == 1, path
        if document.xpath('//nav[contains(@class, "section-tabs")]'):
            # One tab is lit. It is the page itself, except for a page that sits under another's tab.
            lit = document.xpath('//nav[contains(@class, "section-tabs")]//a[@aria-current="page"]/@href')
            assert len(lit) == 1, path
            assert lit[0].startswith(f"{path}?") or path == "/customer/home-setup", path
    alerts = client.get("/customer/alerts", query_string={"account_number": "acct-1"}).data
    assert b"Day inspector" not in alerts and b"Ask what happened" not in alerts
    days = client.get("/customer/days", query_string={"account_number": "acct-1"}).data
    assert b"Interval-level jumps" not in days
    owner = app.get_customer_user_by_email("owner@example.com")
    app.add_customer_account_note("acct-1", owner, "2024-01-01", "Space heater in the garage overnight")
    # A day's notes are on that day's own page, behind a click; every note is on the Notes page.
    days_page = lxml_html.fromstring(client.get("/customer/days", query_string={"account_number": "acct-1"}).data)
    assert not days_page.xpath('//*[@id="day-notes"]') and not days_page.xpath('//*[contains(@class, "notes-block")]')
    day_page = lxml_html.fromstring(client.get("/day-report", query_string={"account_number": "acct-1", "date": "2024-01-01"}).data)
    assert "Space heater in the garage overnight" in day_page.xpath('string(//*[@id="day-notes"]//details)')
    assert not day_page.xpath('//*[@id="day-notes"]//details[@open]')
    assert b"Space heater in the garage overnight" in client.get("/customer/notes", query_string={"account_number": "acct-1"}).data
    # A note added from a day's page comes back to that day.
    assert day_page.xpath('//*[@id="day-notes"]//form[contains(@class, "notes-form")]//input[@name="return_to" and starts-with(@value, "/day-report")]')
    assert day_page.xpath('//*[@id="day-notes"]//form//input[@name="note_date" and @value="2024-01-01"]')
    compare = lxml_html.fromstring(client.get("/customer/compare", query_string={"account_number": "acct-1"}).data)
    picker = compare.xpath('//*[@data-range-picker]')[0]
    assert picker.get("data-min") and picker.get("data-max") and picker.get("data-min") <= picker.get("data-max")

    sign_in(client)
    for path in ("/", "/alerts", "/days", "/compare", "/history", "/get-history", "/notes"):
        assert client.get(path, query_string={"account_number": "acct-1"}).status_code == 200, path


def test_press_page_social_tags_and_favicon(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()

    press = client.get("/press", base_url="https://homeenergywatch.com")
    assert press.status_code == 200
    assert b"style=" not in press.data
    for image in app.PRESS_IMAGES:
        assert f"/static/press/{image['slug']}.jpg".encode() in press.data
        assert (app.STATIC_DIR / "press" / f"{image['slug']}.jpg").is_file()
        assert (app.STATIC_DIR / "press" / f"{image['slug']}-720.jpg").is_file()
    assert b'<meta property="og:title" content="Press \xc2\xb7 Home Energy Watch">' in press.data

    home = client.get("/", base_url="https://homeenergywatch.com")
    for tag in (b'property="og:image" content="https://homeenergywatch.com/static/social/home-energy-watch-share.jpg"',
                b'name="twitter:card" content="summary_large_image"',
                b'property="og:url" content="https://homeenergywatch.com/"',
                b'rel="icon" href="/static/favicon.svg"',
                b'rel="apple-touch-icon"',
                b'href="https://homeenergywatch.com/press"'):
        assert tag in home.data, tag

    icon = client.get("/favicon.ico", base_url="https://homeenergywatch.com")
    assert icon.status_code == 200 and icon.mimetype == "image/vnd.microsoft.icon"
    sitemap = client.get("/sitemap.xml", base_url="https://homeenergywatch.com")
    assert b"https://homeenergywatch.com/press" in sitemap.data
    login = client.get("/login", base_url="https://app.homeenergywatch.com")
    assert b"/static/favicon.svg" in login.data


def test_affiliate_application_submits_on_the_marketing_site_with_csrf(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setitem(app.web_app.config, "CSRF_ENFORCE_TESTS", True)
    monkeypatch.setattr(app, "AFFILIATE_FORM_MIN_SECONDS", 0)  # A person takes longer than a test to fill it in.
    visitor = app.web_app.test_client()

    page = visitor.get("/affiliate", base_url="https://homeenergywatch.com")
    form = lxml_html.fromstring(page.data).xpath('//form[contains(@action, "/affiliate/apply")]')[0]
    token = form.xpath('.//input[@name="_csrf_token"]/@value')[0]
    stamp = form.xpath('.//input[@name="form_stamp"]/@value')[0]
    applied = visitor.post(
        form.get("action"),
        base_url="https://homeenergywatch.com",
        data={"_csrf_token": token, "form_stamp": stamp, "website": "", "agree_terms": "yes", "name": "Robin Referrer", "email": "robin@example.com", "note": "Neighborhood group"},
    )

    assert applied.status_code == 302
    assert applied.headers["Location"] == "/affiliate"
    robin = next(item for item in app.list_affiliate_accounts() if item["email"] == "robin@example.com")
    assert robin["status"] == "pending"
    thanks = visitor.get("/affiliate", base_url="https://homeenergywatch.com")
    assert b"Thanks for applying." in thanks.data


def test_referral_share_kit_wraps_approved_art_in_the_partners_link(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    affiliate = app.create_affiliate_account("Pat Partner", "pat@example.com", "pat-abc123", "10", "paypal", "pat@example.com")
    marketing = app.web_app.test_client()

    stamp = app.affiliate_form_serializer().dumps({"shown": int(time.time()) - 30})
    applied = marketing.post("/affiliate/apply", base_url="https://app.homeenergywatch.com", data={
        "name": "Sam Sharer", "email": "sam@example.com", "note": "My blog", "form_stamp": stamp, "agree_terms": "yes"})
    assert applied.status_code == 302 and applied.headers["Location"].endswith("/affiliate")
    sam = next(item for item in app.list_affiliate_accounts() if item["email"] == "sam@example.com")
    assert sam["status"] == "pending" and sam["application_note"] == "My blog"
    assert app.get_affiliate_by_slug(sam["slug"]) is None  # no link or credit until approved

    kit = marketing.get("/affiliate/kit/pat-abc123", base_url="https://homeenergywatch.com")
    assert kit.status_code == 200
    assert "noindex" in kit.get_data(as_text=True) and kit.headers["Cache-Control"] == "no-store"
    document = lxml_html.fromstring(kit.data)
    items = document.xpath('//article[contains(@class, "hew-kit-item")]')
    assert len(items) == len(app.REFERRAL_ART) == len(app.PRESS_IMAGES) + 1
    for art, item in zip(app.REFERRAL_ART, items):
        share_url = f"https://app.homeenergywatch.com/r/pat-abc123/{art['slug']}"
        text = lxml_html.tostring(item, encoding="unicode")
        for link in item.xpath('.//div[contains(@class, "hew-kit-share")]/a/@href'):
            assert "pat-abc123" in unquote(link), link
        assert share_url in item.xpath('string(.//p[contains(@class, "hew-kit-post")])')
        assert "Referral link" in item.xpath('string(.//p[contains(@class, "hew-kit-post")])')
        embed = item.xpath('string(.//textarea)')
        assert embed.startswith(f'<a href="{share_url}"') and f"/static/{art['image']}" in embed
        assert (app.STATIC_DIR / art["image"]).is_file() and (app.STATIC_DIR / art["preview"]).is_file()
        assert "facebook.com/sharer" in text and "twitter.com/intent/tweet" in text
    assert marketing.get("/affiliate/kit/nobody-000000", base_url="https://homeenergywatch.com").status_code == 404

    visitor = app.web_app.test_client()
    landing = visitor.get("/r/pat-abc123/electric-bill-birthday", base_url="https://app.homeenergywatch.com")
    assert landing.status_code == 200
    page = lxml_html.fromstring(landing.data)
    assert page.xpath('//meta[@property="og:image"]/@content') == ["https://homeenergywatch.com/static/press/ad-electric-bill-birthday.jpg"]
    assert page.xpath('//meta[@name="twitter:card"]/@content') == ["summary_large_image"]
    assert page.xpath('//a[@href="/signup"]')
    with visitor.session_transaction(base_url="https://app.homeenergywatch.com") as flask_session:
        assert flask_session["affiliate_slug"] == "pat-abc123"  # the partner still gets the referral credit
    assert visitor.get("/r/pat-abc123/not-approved", base_url="https://app.homeenergywatch.com").status_code == 302
    stranger = app.web_app.test_client()
    stranger.get("/r/unknown-partner/electric-bill-birthday", base_url="https://app.homeenergywatch.com")
    with stranger.session_transaction(base_url="https://app.homeenergywatch.com") as flask_session:
        assert "affiliate_slug" not in flask_session
    assert affiliate["slug"] == "pat-abc123"


def test_plain_referral_link_sets_credit_and_reaches_signup(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    app.create_affiliate_account("Pat Partner", "pat@example.com", "pat-abc123", "10")
    client = app.web_app.test_client()
    response = client.get("/r/pat-abc123", base_url="https://app.homeenergywatch.com")
    assert response.status_code == 302 and response.headers["Location"] == "https://homeenergywatch.com/"
    assert client.get("/r/pat-abc123?to=signup", base_url="https://app.homeenergywatch.com").headers["Location"].endswith("/signup")
    with client.session_transaction(base_url="https://app.homeenergywatch.com") as flask_session:
        assert flask_session["affiliate_slug"] == "pat-abc123"


def test_sign_in_opens_the_account_with_data_and_then_the_last_one_chosen(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    # An account with no readings sorts first by name; the other account has the readings.
    app.save_account_profile("000-empty", display_name="A new meter")
    authorize_account("000-empty", email="owner@example.com")
    history = tmp_path / "input" / "history.xml"
    history.write_bytes(FIXTURE.read_bytes())
    app.import_interval_file_to_db(history, account_number="910-555-0101", display_name="Winterberry Lane")
    authorize_account("910-555-0101", email="owner@example.com")
    app.save_account_profile("third-home", display_name="A cabin")
    authorize_account("third-home", email="owner@example.com")
    before = {number: app.find_account(number)["id"] for number in ("000-empty", "910-555-0101", "third-home")}

    assert app.choose_customer_account_number("owner@example.com") == "910-555-0101"

    client = app.web_app.test_client()
    customer_sign_in(client)
    dashboard = client.get("/customer")
    assert b"Winterberry Lane" in dashboard.data

    # Choosing another account is remembered for the next sign-in.
    assert client.get("/customer/account", query_string={"account_number": "third-home"}).status_code == 200
    assert app.remembered_customer_account_number("owner@example.com") == "third-home"
    fresh = app.web_app.test_client()
    customer_sign_in(fresh)
    page = fresh.get("/customer/house").get_data(as_text=True)
    assert 'name="account_number" value="third-home"' in page, re.findall(r'name="account_number" value="[^"]*"', page)[:3]
    assert app.choose_customer_account_number("owner@example.com") == "third-home"

    # An account the customer can't open is never remembered or opened.
    app.save_account_profile("someone-else", display_name="Not yours")
    assert app.choose_customer_account_number("owner@example.com", "someone-else") == "third-home"
    assert app.remembered_customer_account_number("owner@example.com") == "third-home"

    # If the remembered account is disabled, sign-in falls back to the account with data.
    app.set_account_disabled("third-home", True)
    assert app.choose_customer_account_number("owner@example.com") == "910-555-0101"

    # Nothing was deleted or merged.
    after = {number: (app.find_account(number) or {}).get("id") for number in before}
    assert after == before


def test_hero_photo_has_small_modern_formats_and_static_images_cache(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    sizes = {name: (app.STATIC_DIR / "img" / name).stat().st_size for name in (
        "hero-home.jpg", "hero-home.webp", "hero-home.avif", "hero-home-800.jpg", "hero-home-800.webp", "hero-home-800.avif")}
    assert sizes["hero-home.jpg"] < 250_000 and sizes["hero-home.avif"] < 120_000 and sizes["hero-home-800.avif"] < 80_000
    css = (app.STATIC_DIR / "hew-design.css").read_text()
    assert 'image-set(url("img/hero-home.avif") type("image/avif")' in css and "@supports (background-image: image-set(" in css
    client = app.web_app.test_client()
    image = client.get("/static/img/hero-home.avif")
    assert image.status_code == 200 and image.headers["Cache-Control"] == "public, max-age=604800"
    assert "max-age=604800" not in (client.get("/static/hew-design.css").headers.get("Cache-Control") or "")
