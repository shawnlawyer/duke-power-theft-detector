"""The hourly chart's bars are drawn, under the site's security policy as it is.

The policy allows styles from the site's own stylesheets only. A bar sized with a style attribute
is discarded by the browser and nothing is drawn, so sizes are SVG geometry instead, and no
template may carry inline styles, style blocks or inline event handlers.
"""
import re
from pathlib import Path

import pytest
from lxml import html as lxml_html

import app
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in
from test_history_import import QUARTER, START, usage_file

ROOT = Path(app.__file__).parent
HOUR = 3600
# Watt-hours per 15 minutes, by hour of the day. 250 Wh in 15 minutes is 1.0 kW. Other hours have no readings.
READINGS = {2: 500, 9: 250, 12: 0, 13: 25}


@pytest.fixture
def chart(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    history = tmp_path / "input" / "history.xml"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_bytes(usage_file([(START + hour * HOUR + part * QUARTER, QUARTER, wh) for hour, wh in READINGS.items() for part in range(4)]))
    app.import_interval_file_to_db(history, account_number="acct-1", display_name="Test Home")
    authorize_account("acct-1", email="owner@example.com")
    staff, customer = app.web_app.test_client(), app.web_app.test_client()
    sign_in(staff)
    customer_sign_in(customer)

    def get(who):
        client, path = (staff, "/hourly") if who == "staff" else (customer, "/customer/hourly")
        response = client.get(path, query_string={"account_number": "acct-1"})
        assert response.status_code == 200
        return response, lxml_html.fromstring(response.data)
    return get


def columns(document):
    found = document.xpath('//ol[@class="hourly-columns"]/li')
    assert len(found) == 24
    return found


@pytest.mark.parametrize("who", ["staff", "customer"])
def test_every_hour_with_a_reading_has_a_bar_in_proportion(chart, who):
    _response, document = chart(who)
    for hour, column in enumerate(columns(document)):
        rects = column.xpath('.//svg[@class="hourly-column-bar"]/rect')
        if READINGS.get(hour):
            share = READINGS[hour] / max(READINGS.values()) * 100          # The tallest bar fills the track; the rest are in proportion.
            assert len(rects) == 1, hour
            top, height = float(rects[0].get("y")), float(rects[0].get("height"))
            assert top == pytest.approx(100 - share, abs=0.06), hour
            # The rectangle starts at the reading and runs just past the baseline, where it is cut off.
            assert top + height == pytest.approx(104, abs=0.06) and height > 0
            svg = rects[0].getparent()
            assert svg.get("viewbox") == "0 0 100 100" and svg.get("preserveaspectratio") == "none"
        else:
            assert rects == [], hour
    shares = [100 - float(column.xpath(".//rect/@y")[0]) for hour, column in enumerate(columns(document)) if READINGS.get(hour)]
    assert shares == [100.0, 50.0, 5.0]


@pytest.mark.parametrize("who", ["staff", "customer"])
def test_zero_and_no_readings_stay_different(chart, who):
    _response, document = chart(who)
    for hour, column in enumerate(columns(document)):
        classes = column.get("class").split()
        mark = column.xpath('.//*[@class="hourly-missing-mark"]')
        flat = column.xpath('.//span[@class="hourly-column-bar"]')
        if hour not in READINGS:
            assert "missing" in classes and "zero" not in classes and len(mark) == 1 and flat == [], hour
            assert "No readings" in column.get("title")
        elif READINGS[hour] == 0:
            assert "zero" in classes and "missing" not in classes and len(flat) == 1 and mark == [], hour
            assert "0.0 kW" in column.get("title")
        else:
            assert "zero" not in classes and "missing" not in classes and mark == [] and flat == [], hour
    css = (ROOT / "static/hew-design.css").read_text()
    assert ".hew-app .hourly-column.zero .hourly-column-bar { height: 2px;" in css


def test_night_hours_keep_their_colour_and_every_label_is_still_there(chart):
    _response, document = chart("staff")
    defaults = app.build_settings_defaults()
    start, end = int(str(defaults["night_start"])[:2]), int(str(defaults["night_end"])[:2])
    night = [hour for hour in range(24) if (start <= hour < end if start < end else hour >= start or hour < end)]
    found = columns(document)
    assert [hour for hour, column in enumerate(found) if "overnight" in column.get("class").split()] == night
    assert 2 in night and found[2].xpath(".//svg/rect")                     # A night hour with a reading: a bar, in the night colour.
    css = (ROOT / "static/hew-design.css").read_text()
    assert ".hew-app .hourly-column-bar rect { fill: var(--hew-teal-400); }" in css
    assert ".hew-app .hourly-column.overnight .hourly-column-bar rect { fill: var(--hew-amber-500); }" in css
    assert "svg.hourly-column-bar { height: 100%;" in css                   # The drawing is the height of the track.
    # What a screen reader and a pointer are told is unchanged.
    assert "2a: 2.0 kW" in found[2].get("title") and "Night window" in found[2].get("title")
    assert found[9].xpath('string(.//*[@class="visually-hidden"])').strip() == "9a: 1.0 kW."
    text = re.sub(r"\s+", " ", document.xpath("string(//main)"))
    assert "Highest typical use: 2 a.m., 2.0 kW." in text and "See all hourly values" in text
    values = {cell.xpath("string(span)"): cell.xpath("string(strong)") for cell in document.xpath('//*[@class="hourly-value-grid"]/div')}
    assert (values["2a"], values["12p"], values["3a"]) == ("2.0 kW", "0.0 kW", "n/a")


@pytest.mark.parametrize("who", ["staff", "customer"])
def test_the_page_has_no_inline_styles_and_the_policy_is_as_strict_as_before(chart, who):
    response, document = chart(who)
    assert document.xpath("//*[@style]") == [] and document.xpath("//style") == []
    policy = response.headers["Content-Security-Policy"]
    assert "style-src 'self';" in policy and "script-src 'self';" in policy and "default-src 'self';" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy


def test_no_template_carries_what_the_policy_would_discard():
    """Inline styles, style blocks and inline event handlers do nothing on this site. None may be written."""
    problems = []
    for path in sorted((ROOT / "templates").rglob("*.html")):
        text = path.read_text()
        for number, line in enumerate(text.splitlines(), 1):
            if re.search(r"<[a-zA-Z][^>]*\sstyle\s*=", line) or re.search(r"<style[\s>]", line, re.I):
                problems.append(f"{path.name}:{number} inline style")
            if re.search(r"<[a-zA-Z][^>]*\son[a-z]+\s*=\s*[\"']", line):
                problems.append(f"{path.name}:{number} inline event handler")
            for tag in re.findall(r"<script\b[^>]*>", line, re.I):
                if "src=" not in tag and 'type="application/json"' not in tag:
                    problems.append(f"{path.name}:{number} inline script")
    assert problems == []


def test_the_security_checklist_prints_and_keeps_line_breaks_without_inline_code():
    page = (ROOT / "templates/coned_security.html").read_text()
    assert 'data-print-page' in page and 'class="preserve-lines"' in page and "security-report" in page
    assert "[data-print-page]" in (ROOT / "static/app.js").read_text()
    css = (ROOT / "static/hew-design.css").read_text()
    assert ".hew-app .preserve-lines { white-space: pre-wrap; }" in css and ".hew-app .security-report .report-actions { display: none !important; }" in css
