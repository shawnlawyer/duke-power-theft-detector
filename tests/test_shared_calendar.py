"""One calendar for every date: the pages carry what the script needs, and still work without it."""
import shutil
import subprocess
from pathlib import Path

import pytest
from lxml import html as lxml_html

import app
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in

ROOT = Path(__file__).resolve().parent.parent
CALENDAR = (ROOT / "static" / "calendar.js").read_text()


@pytest.fixture
def client(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "off"})
    monkeypatch.setattr(app.weather_noaa, "locate", lambda *args, **kwargs: None)
    authorize_account("acct-1", email="owner@example.com")
    browser = app.web_app.test_client()
    customer_sign_in(browser)
    return browser


def page(client, path, **query):
    response = client.get(path, query_string={"account_number": "acct-1", **query})
    assert response.status_code == 200, path
    return lxml_html.fromstring(response.data)


def test_every_signed_in_page_loads_the_one_calendar_script(client):
    document = page(client, "/customer/compare")
    scripts = [script.get("src") for script in document.xpath("//script[@src]")]
    assert sum("calendar.js" in src for src in scripts) == 1
    assert all(script.get("defer") is not None for script in document.xpath("//script[@src]"))
    # The old picker is gone from the main script, so there is one calendar, not two.
    assert "data-range-picker" not in (ROOT / "static" / "app.js").read_text()


def test_the_script_is_valid_and_upgrades_every_date_field():
    node = shutil.which("node")
    if node:
        assert subprocess.run([node, "--check", str(ROOT / "static" / "calendar.js")], capture_output=True).returncode == 0
    assert '.hew-app input[type="date"]' in CALENDAR and "[data-range-picker]" in CALENDAR
    for needed in ("Earlier month", "Later month", "ArrowLeft", "PageUp", "Escape", 'pointerType !== "mouse"', "calendar:range"):
        assert needed in CALENDAR, needed
    assert "Earlier ›" not in CALENDAR and "‹ Earlier" not in CALENDAR and "Later ›" not in CALENDAR      # Arrows, not word buttons.


def test_compare_has_two_range_fields_limited_to_the_saved_readings_and_quick_choices(client):
    document = page(client, "/customer/compare")
    pickers = document.xpath("//*[@data-range-picker]")
    assert [picker.get("data-start-name") for picker in pickers] == ["left_start", "right_start"]
    for picker in pickers:
        assert picker.get("data-optional") is None                       # Both periods are needed.
        assert picker.xpath(".//*[@data-range-calendar][@hidden]")       # Closed until asked for.
        names = [field.get("name") for field in picker.xpath('.//*[@data-range-fallback]//input[@type="date"]')]
        assert names == [picker.get("data-start-name"), picker.get("data-end-name")]      # Plain date boxes if the script never runs.
    presets = document.xpath("//*[@data-range-presets]")[0]
    assert (presets.get("data-source-start"), presets.get("data-target-start")) == ("right_start", "left_start")
    assert presets.get("hidden") is not None                             # Shown by the script, which is what makes them work.
    for name in ("1 week earlier", "3 weeks earlier", "1 month earlier", "6 months earlier", "1 year earlier", "2 years earlier", "years earlier"):
        assert name in CALENDAR, name


def test_compare_homes_uses_the_same_range_field_and_may_be_left_empty(client):
    document = page(client, "/compare-homes")
    picker = document.xpath("//*[@data-range-picker]")[0]
    assert (picker.get("data-start-name"), picker.get("data-end-name")) == ("start", "end")
    assert picker.get("data-optional") is not None
    assert len(picker.xpath('.//input[@type="date"]')) == 2


def test_single_dates_stay_ordinary_date_inputs_underneath(client):
    surface = (ROOT / "templates" / "_analysis_surface.html").read_text()
    assert 'id="household-question-date" type="date"' in surface and 'value="{{ guide_date }}"' in surface
    staff = app.web_app.test_client()
    sign_in(staff)
    profile = lxml_html.fromstring(staff.get("/account", query_string={"account_number": "acct-1"}).data)
    assert profile.xpath('//input[@type="date"][@name="baseline_date"]')
    # Nothing asks for the browser's own picker instead.
    for template in (ROOT / "templates").glob("*.html"):
        assert "data-native-date" not in template.read_text(), template.name
