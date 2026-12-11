"""Each thing on a home's equipment list says how it actually runs. Nothing is assumed to be on for 24 hours."""
import json
from pathlib import Path

import pytest
from lxml import html as lxml_html

import app
import equipment_use
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in

Q = {"account_number": "acct-1"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-1", email="owner@example.com")
    client = app.web_app.test_client()
    customer_sign_in(client)
    return client


def add(client, label, watts, quantity=1, **usage):
    return client.post("/load-items", data={**Q, "label": label, "quantity": str(quantity), "watts_each": str(watts), **usage}, follow_redirects=True)


def listed():
    return {item["label"]: item for item in app.list_load_items("acct-1")}


def page(client):
    response = client.get("/customer/inventory", query_string=Q)
    assert response.status_code == 200
    return lxml_html.fromstring(response.data), " ".join(lxml_html.fromstring(response.data).text_content().split())


def strip(document):
    return {
        cell.xpath("string(span)").strip(): " ".join(cell.xpath("string(strong)").split())
        for cell in document.xpath('//div[contains(@class, "inventory-strip")]/div')
    }


# ---- The arithmetic ---------------------------------------------------------------------------

def item(watts, quantity=1, **usage):
    return equipment_use.enrich({"label": "x", "quantity": quantity, "watts_each": watts, "total_watts": watts * quantity, **usage})


def test_hours_run_come_from_how_the_item_runs_and_from_nothing_else():
    assert item(15, usage_kind="steady")["run_hours"] == 24                              # A router really is on all day.
    assert item(150, usage_kind="cycles", hours_per_day=8)["typical_day_kwh"] == 1.2     # A refrigerator, a third of the day. Not 3.6.
    assert item(1500, usage_kind="cycles", hours_per_day=3)["typical_day_kwh"] == 4.5    # A space heater that stops when the room is warm. Not 36.
    assert item(10, quantity=20, usage_kind="use", hours_per_day=5)["typical_day_kwh"] == 1.0
    assert item(1200, usage_kind="loads", loads_per_week=4, hours_per_load=1.5)["typical_day_kwh"] == 1.03   # 4 loads x 1.5 h / 7 days.
    assert item(3000, usage_kind="unused")["typical_day_kwh"] == 0.0 and item(3000, usage_kind="unused")["in_use"] is False
    # Not said, not counted. No figure is supplied for it.
    for unknown in (item(4500), item(4500, usage_kind="cycles"), item(100, usage_kind="use"), item(1200, usage_kind="loads", loads_per_week=4)):
        assert unknown["run_hours"] is None and unknown["typical_day_kwh"] is None and unknown["usage_question"]
    assert item(5000, usage_kind="loads", loads_per_week=200, hours_per_load=24)["run_hours"] == 24      # Never more hours than a day has.


def test_what_each_kind_says_and_asks():
    assert item(15, usage_kind="steady")["usage_text"] == "Draws power all the time"
    assert item(150, usage_kind="cycles", hours_per_day=8)["usage_text"] == "Switches itself on and off: runs about 8 hours of the 24"
    assert item(100, usage_kind="use", hours_per_day=0.25)["usage_text"] == "Only when used: about 15 minutes a day"
    assert item(100, usage_kind="use", hours_per_day=1)["usage_text"] == "Only when used: about 1 hour a day"
    assert item(1200, usage_kind="loads", loads_per_week=4, hours_per_load=1.5)["usage_text"] == "4 loads a week, about 90 minutes each"
    assert item(3000, usage_kind="unused")["usage_text"] == "Not in use"
    assert item(1, usage_kind=None)["usage_text"] == "Not described yet" and item(1)["usage_question"] == "How does it run?"
    assert item(1500, usage_kind="cycles")["usage_question"] == "About how many of the 24 hours does it actually run?"
    assert item(100, usage_kind="use")["usage_question"] == "About how many hours a day is it used?"
    assert item(1200, usage_kind="loads")["usage_question"] == "How many loads a week, and how long does a load take?"
    assert item(15, usage_kind="steady")["usage_question"] is None


def test_the_totals_keep_a_day_and_a_moment_apart():
    items = [
        item(150, usage_kind="cycles", hours_per_day=8), item(15, usage_kind="steady"), item(10, quantity=20, usage_kind="use", hours_per_day=5),
        item(3000, usage_kind="unused"), item(1500, usage_kind="cycles"),
    ]
    totals = equipment_use.summary(items)
    assert totals["typical_day_kwh"] == 2.6                                  # 1.2 + 0.36 + 1.0; the heater is not guessed.
    assert (totals["described_count"], totals["undescribed_count"], totals["unused_count"]) == (4, 1, 1)
    assert totals["unattended_watts"] == 65.0                                # 150 W for a third of the time, plus the router. Not 165.
    assert totals["at_once_watts"] == 1865.0                                 # Everything used, at one moment. The unused range is not in it.
    assert "Department of Energy" in totals["source"] and totals["source_url"].startswith("https://www.energy.gov/")
    assert equipment_use.summary([])["typical_day_kwh"] == 0.0


@pytest.mark.parametrize("form, message", [
    ({"usage_kind": "sometimes"}, "Choose how this item runs from the list."),
    ({"usage_kind": "cycles", "cycle_hours": "25"}, "must be between 0 and 24"),
    ({"usage_kind": "use", "use_hours": "-1"}, "must be between 0 and 24"),
    ({"usage_kind": "use", "use_hours": "a lot"}, "as a number"),
    ({"usage_kind": "loads", "loads_per_week": "4", "minutes_per_load": "0"}, "must be between 1 and 1440"),
    ({"usage_kind": "loads", "loads_per_week": "nan", "minutes_per_load": "60"}, "must be between 0 and 200"),
])
def test_what_is_typed_is_checked(form, message):
    with pytest.raises(ValueError, match=message):
        equipment_use.clean(form)


def test_only_the_answers_that_belong_to_the_choice_are_kept():
    everything = {"cycle_hours": "8", "use_hours": "2", "loads_per_week": "4", "minutes_per_load": "90"}
    assert equipment_use.clean({**everything, "usage_kind": "steady"}) == {"usage_kind": "steady", "hours_per_day": None, "loads_per_week": None, "hours_per_load": None}
    assert equipment_use.clean({**everything, "usage_kind": "cycles"})["hours_per_day"] == 8.0
    assert equipment_use.clean({**everything, "usage_kind": "use"})["hours_per_day"] == 2.0
    assert equipment_use.clean({**everything, "usage_kind": "loads"}) == {"usage_kind": "loads", "hours_per_day": None, "loads_per_week": 4.0, "hours_per_load": 1.5}
    assert equipment_use.clean({**everything, "usage_kind": "unused"})["hours_per_day"] is None
    assert equipment_use.clean({})["usage_kind"] is None and equipment_use.clean({"usage_kind": "use"})["hours_per_day"] is None


# ---- The catalog: a kind for each appliance, hours only where published ---------------------------

def test_the_appliance_list_says_how_each_kind_runs_and_assumes_hours_only_for_refrigerators():
    catalog = json.loads((Path(app.__file__).parent / "static" / "appliances.json").read_text())
    runs = {entry["label"]: entry.get("runs") for entry in catalog["items"]}
    assert set(runs.values()) <= {"steady", "cycles", "use", "loads", None}
    with_hours = {entry["label"]: entry["hours_per_day"] for entry in catalog["items"] if "hours_per_day" in entry}
    assert with_hours == {"Refrigerator": 8, "Small refrigerator": 8}                    # A third of the day, from the Energy Saver guide.
    assert (runs["Refrigerator"], runs["Space heater"], runs["Electric water heater"], runs["Hot tub"]) == ("cycles",) * 4
    assert (runs["Dishwasher"], runs["Washer-dryer combo"], runs["Electric dryer"], runs["Washing machine"]) == ("loads",) * 4
    assert (runs["LED light bulb"], runs["Desktop computer"], runs["Electric stove or range"], runs["Television"]) == ("use",) * 4
    assert (runs["Router"], runs["Modem"]) == ("steady", "steady") and runs["Medical equipment"] is None
    # Nothing that heats or cools is treated as drawing its full power all day.
    assert not [label for label, kind in runs.items() if kind == "steady" and any(word in label.lower() for word in ("heat", "tub", "air", "pump", "fridge", "refrigerator", "freezer"))]
    assert equipment_use.for_label(app, "my old fridge") == {"usage_kind": "cycles", "hours_per_day": 8.0, "loads_per_week": None, "hours_per_load": None}
    assert equipment_use.for_label(app, "Mystery box")["usage_kind"] is None


# ---- The equipment list page -------------------------------------------------------------------------

def test_a_home_like_the_one_described_adds_up_to_what_it_uses_not_to_everything_left_on(home):
    add(home, "Refrigerator", 150)                                                       # Starts at a third of the day.
    add(home, "Dishwasher", 1200, usage_kind="loads", loads_per_week="4", minutes_per_load="90")
    add(home, "Washer-dryer combo", 1200, usage_kind="loads", loads_per_week="3", minutes_per_load="180")
    add(home, "LED light bulb", 10, quantity=20, usage_kind="use", use_hours="5")
    add(home, "Desktop computer", 150, quantity=2, usage_kind="use", use_hours="8")
    add(home, "Electric stove or range", 3000, usage_kind="unused")
    add(home, "Space heater", 1500, usage_kind="cycles", cycle_hours="3")
    add(home, "Router", 15)

    items = listed()
    assert items["Refrigerator"]["typical_day_kwh"] == 1.2 and items["Refrigerator"]["usage_kind"] == "cycles"
    assert items["Dishwasher"]["typical_day_kwh"] == 1.03 and items["Washer-dryer combo"]["typical_day_kwh"] == 1.54
    assert items["Electric stove or range"]["typical_day_kwh"] == 0.0 and items["Space heater"]["typical_day_kwh"] == 4.5
    assert items["Router"]["usage_kind"] == "steady" and items["Router"]["typical_day_kwh"] == 0.36

    document, text = page(home)
    totals = strip(document)
    # 1.2 + 1.03 + 1.54 + 1.0 + 2.4 + 0 + 4.5 + 0.36 = 12.0 kWh. Everything left on for 24 hours would have said 185.
    assert totals["A typical day"] == "12.0 kWh"
    assert totals["Running by themselves"] == "252 W"                                    # 50 + 187.5 + 15, averaged over the day.
    assert totals["All in use at once"] == "4565 W" and totals["Items listed"] == "8"     # The range nobody uses is not in it.
    for gone in ("Everything on", "Mostly off", "Loads tracked", "Count this when the house should be mostly off", "left on for all 24 hours"):
        assert gone not in text, gone
    assert "nothing here assumes anything is left on all day" in text
    assert "not counted in the typical day yet" not in text
    assert "U.S. Department of Energy" in text and "real use is often lower" in text

    rows = {row.xpath("string(td[1]/strong)"): row for row in document.xpath('//table[.//th[text()="How it runs"]]/tbody/tr')}
    assert " ".join(rows["Refrigerator"].xpath("string(td[4])").split()).startswith("Switches itself on and off: runs about 8 hours of the 24")
    assert " ".join(rows["Dishwasher"].xpath("string(td[4])").split()).startswith("4 loads a week, about 90 minutes each")
    assert " ".join(rows["Electric stove or range"].xpath("string(td[4])").split()).startswith("Not in use")
    assert rows["Refrigerator"].xpath("string(td[5])").strip() == "1.2 kWh" and rows["Electric stove or range"].xpath("string(td[5])").strip() == "0.0 kWh"
    assert [header.text for header in document.xpath('//table[.//th[text()="How it runs"]]/thead//th')] == ["Item", "Qty", "Watts each", "How it runs", "Typical day", None]


def test_an_item_nobody_has_described_is_named_and_left_out(home):
    add(home, "Refrigerator", 150)
    add(home, "Space heater", 1500)                                                      # A heater: cycles, and no hours are assumed for it.
    add(home, "Mystery box", 900)                                                    # Not on the appliance list at all.
    add(home, "Dishwasher", 1200)

    items = listed()
    assert (items["Space heater"]["usage_kind"], items["Space heater"]["typical_day_kwh"]) == ("cycles", None)
    assert (items["Mystery box"]["usage_kind"], items["Dishwasher"]["usage_kind"]) == (None, "loads")
    document, text = page(home)
    assert strip(document)["A typical day"] == "1.2 kWh"                                  # Only the refrigerator can be counted.
    assert "3 items are not counted in the typical day yet because the list does not say how they run: Space heater, Mystery box, Dishwasher." in text
    rows = {row.xpath("string(td[1]/strong)"): row for row in document.xpath('//table[.//th[text()="How it runs"]]/tbody/tr')}
    assert "Not counted yet. About how many of the 24 hours does it actually run?" in " ".join(rows["Space heater"].xpath("string(td[4])").split())
    assert "Not counted yet. How does it run?" in " ".join(rows["Mystery box"].xpath("string(td[4])").split())
    assert "Not counted yet. How many loads a week, and how long does a load take?" in " ".join(rows["Dishwasher"].xpath("string(td[4])").split())
    assert rows["Space heater"].xpath("string(td[5])").strip() == "—"
    # The question is open on the page, with the answer form under it.
    assert rows["Space heater"].xpath('.//details[@open]//form[contains(@action, "/usage")]')
    assert not rows["Refrigerator"].xpath(".//details[@open]")

    add(home, "Electric water heater", 4500)
    add(home, "Hot tub", 6000)
    assert listed()["Electric water heater"]["typical_day_kwh"] is None and listed()["Hot tub"]["typical_day_kwh"] is None
    assert strip(page(home)[0])["A typical day"] == "1.2 kWh"                             # Not 253 kWh for a water heater and a hot tub "on all day".


def test_the_form_asks_how_it_runs_and_starts_at_the_kind_of_appliance(home):
    document, _text = page(home)
    form = document.xpath('//form[@id="add-equipment"]')[0]
    assert [(option.get("value"), option.text) for option in form.xpath('.//select[@name="usage_kind"]/option')] == [
        ("", "Choose…"), ("steady", "Draws power all the time"), ("cycles", "Plugged in all the time, switches itself on and off"),
        ("use", "Runs only when someone uses it"), ("loads", "Runs a load at a time"), ("unused", "Not in use"),
    ]
    assert [(label.get("data-usage-for"), label.xpath("string(span)")) for label in form.xpath('.//label[@data-usage-for]')] == [
        ("cycles", "Hours it actually runs, out of 24"), ("use", "Hours used in a typical day"),
        ("loads", "Loads in a week"), ("loads", "Minutes a load takes"),
    ]
    assert not form.xpath('.//input[@type="checkbox"]')
    options = {option.get("value"): option for option in form.xpath(".//datalist/option")}
    assert (options["Refrigerator"].get("data-runs"), options["Refrigerator"].get("data-hours")) == ("cycles", "8")
    assert (options["Space heater"].get("data-runs"), options["Space heater"].get("data-hours")) == ("cycles", "")
    assert (options["Dishwasher"].get("data-runs"), options["Electric stove or range"].get("data-runs")) == ("loads", "use")
    script = (Path(app.__file__).parent / "static" / "app.js").read_text()
    assert "data-usage-fields" in script and "field.hidden = field.dataset.usageFor !== select.value" in script

    refused = add(home, "Space heater", 1500, usage_kind="cycles", cycle_hours="30")
    assert b"must be between 0 and 24" in refused.data and listed() == {}                # A bad answer adds nothing.


def test_how_an_item_runs_can_be_changed_and_only_by_someone_who_manages_the_home(home):
    add(home, "Space heater", 1500)
    add(home, "Electric stove or range", 3000, usage_kind="use", use_hours="1")
    heater, stove = listed()["Space heater"], listed()["Electric stove or range"]

    saved = home.post(f"/load-items/{heater['id']}/usage", data={**Q, "usage_kind": "cycles", "cycle_hours": "2.5"}, follow_redirects=True)
    assert b"Saved how the Space heater runs." in saved.data
    assert listed()["Space heater"]["typical_day_kwh"] == 3.75 and listed()["Space heater"]["watts_each"] == 1500.0     # The wattage is not touched.
    home.post(f"/load-items/{stove['id']}/usage", data={**Q, "usage_kind": "unused", "use_hours": "1"})
    unused = listed()["Electric stove or range"]
    assert (unused["usage_kind"], unused["hours_per_day"], unused["typical_day_kwh"], unused["in_use"]) == ("unused", None, 0.0, False)
    # Back to "not described" is allowed: it is simply left out again.
    home.post(f"/load-items/{heater['id']}/usage", data={**Q, "usage_kind": ""})
    assert listed()["Space heater"]["typical_day_kwh"] is None

    refused = home.post(f"/load-items/{heater['id']}/usage", data={**Q, "usage_kind": "use", "use_hours": "40"}, follow_redirects=True)
    assert b"must be between 0 and 24" in refused.data and listed()["Space heater"]["usage_kind"] is None
    assert b"not on this home" in home.post("/load-items/999999/usage", data={**Q, "usage_kind": "steady"}, follow_redirects=True).data

    app.create_customer_user("viewer@example.com", "A Viewer", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, "viewer@example.com")
    assert viewer.post(f"/load-items/{heater['id']}/usage", data={**Q, "usage_kind": "steady"}).status_code == 403
    assert "/usage" not in viewer.get("/customer/inventory", query_string=Q).get_data(as_text=True)      # No answer form for a viewer.
    # Someone on another home cannot reach this home's item through their own.
    authorize_account("acct-9", email="stranger@example.com")
    stranger = app.web_app.test_client()
    customer_sign_in(stranger, "stranger@example.com")
    stranger.post(f"/load-items/{heater['id']}/usage", data={"account_number": "acct-9", "usage_kind": "steady"})
    assert stranger.post(f"/load-items/{heater['id']}/usage", data={**Q, "usage_kind": "steady"}).status_code in (302, 403)
    assert listed()["Space heater"]["usage_kind"] is None
    assert app.web_app.test_client().post(f"/load-items/{heater['id']}/usage", data={**Q, "usage_kind": "steady"}).status_code == 302


def test_staff_see_the_same_list_and_can_answer_for_a_home(home):
    add(home, "Refrigerator", 150)
    add(home, "Space heater", 1500)
    staff = app.web_app.test_client()
    sign_in(staff)
    text = " ".join(lxml_html.fromstring(staff.get("/inventory", query_string=Q).data).text_content().split())
    assert "A typical day" in text and "Not counted yet." in text and "All in use at once" in text
    heater = listed()["Space heater"]
    staff.post(f"/load-items/{heater['id']}/usage", data={**Q, "usage_kind": "cycles", "cycle_hours": "4"})
    assert listed()["Space heater"]["typical_day_kwh"] == 6.0
    actions = [event["action"] for event in app.list_audit_events(account_number="acct-1")["events"]]
    assert "inventory.item_usage_saved" in actions


# ---- Lists that existed before items could say how they run ------------------------------------------

def test_an_existing_list_gets_kinds_from_its_names_and_no_made_up_hours(home):
    with app.get_db_connection() as conn:
        account_id = conn.execute("SELECT id FROM accounts WHERE account_number = 'acct-1'").fetchone()["id"]
        for label, watts, flagged in (("Refrigerator", 150, 1), ("Router", 15, 1), ("Dishwasher", 1200, 0), ("Space heater", 1500, 0),
                                      ("Hot tub", 6000, 1), ("Mystery box", 900, 1), ("LED light bulb", 10, 0)):
            conn.execute(
                "INSERT INTO account_load_items (account_id, label, quantity, watts_each, include_when_off, created_at, updated_at) VALUES (?, ?, 1, ?, ?, ?, ?)",
                (account_id, label, watts, flagged, "2026-01-01", "2026-01-01"),
            )
        # As the table was before: no columns for how an item runs.
        for name, _kind in equipment_use.COLUMNS:
            conn.execute(f"ALTER TABLE account_load_items DROP COLUMN {name}")
        conn.commit()
        equipment_use.ensure_columns(app, conn)
        conn.commit()

    items = listed()
    assert (items["Refrigerator"]["usage_kind"], items["Refrigerator"]["hours_per_day"], items["Refrigerator"]["typical_day_kwh"]) == ("cycles", 8.0, 1.2)
    assert (items["Router"]["usage_kind"], items["Router"]["typical_day_kwh"]) == ("steady", 0.36)
    # Kinds come from the names. Hours do not come from anywhere.
    for label, kind in (("Dishwasher", "loads"), ("Space heater", "cycles"), ("Hot tub", "cycles"), ("LED light bulb", "use")):
        assert (items[label]["usage_kind"], items[label]["typical_day_kwh"]) == (kind, None), label
    # The old tick box on the hot tub no longer makes it 144 kWh a day.
    assert items["Hot tub"]["unattended_watts"] == 0.0
    assert (items["Mystery box"]["usage_kind"], items["Mystery box"]["include_when_off"]) == (None, True)   # Unknown stays unknown.
    assert app.build_load_inventory_summary(list(items.values()))["typical_day_kwh"] == 1.6

    # Run again later: a customer's own answer is not replaced.
    app.set_load_item_usage("acct-1", items["Refrigerator"]["id"], {"usage_kind": "cycles", "hours_per_day": 6.0})
    with app.get_db_connection() as conn:
        equipment_use.ensure_columns(app, conn)
        conn.commit()
    assert listed()["Refrigerator"]["hours_per_day"] == 6.0


def test_items_saved_from_a_spoken_list_get_their_kind_too(home):
    saved = home.post("/api/load-items/confirm", json={**Q, "items": [
        {"label": "Refrigerator", "quantity": 1, "watts_each": 150, "always_on": True},
        {"label": "Hot tub", "quantity": 1, "watts_each": 6000, "always_on": True},
        {"label": "Television", "quantity": 2, "watts_each": 100, "always_on": False},
    ]})
    assert saved.status_code == 200, saved.get_data(as_text=True)
    items = listed()
    assert (items["Refrigerator"]["usage_kind"], items["Refrigerator"]["typical_day_kwh"]) == ("cycles", 1.2)
    assert (items["Hot tub"]["usage_kind"], items["Hot tub"]["typical_day_kwh"]) == ("cycles", None)       # "Always on" no longer means 24 hours at full power.
    assert (items["Television"]["usage_kind"], items["Television"]["typical_day_kwh"]) == ("use", None)
    assert "Runs all the time" not in (Path(app.__file__).parent / "static" / "voice-inventory.js").read_text()


def test_the_highest_reading_is_shown_beside_everything_in_use_at_once(home, tmp_path):
    add(home, "Refrigerator", 150)
    assert strip(page(home)[0])["Peak on meter"] == "n/a"                    # No readings yet: nothing to show, and nothing invented.
    usage = tmp_path / "input" / "usage.xml"
    usage.write_text(
        "<UsagePoint><IntervalBlock>"
        "<IntervalReading><timePeriod><start>1711944000</start><duration>900</duration></timePeriod><value>250</value></IntervalReading>"
        "<IntervalReading><timePeriod><start>1711944900</start><duration>900</duration></timePeriod><value>1900</value></IntervalReading>"
        "</IntervalBlock></UsagePoint>"
    )
    app.import_interval_file_to_db(usage, account_number="acct-1")
    assert app.highest_reading_kw("acct-1") == 7.6                           # 1,900 Wh in a quarter of an hour.
    assert strip(page(home)[0])["Peak on meter"] == "7.6 kW"
    assert app.highest_reading_kw("no-such-home") is None


def test_a_small_tankless_water_heater_heats_only_while_hot_water_runs(home):
    """No tank to keep hot, so it is not something that switches itself on and off all day."""
    small = app.match_appliance("very small tankless water heater")
    assert (small["label"], small["runs"], small["watts_each"]) == ("Small tankless water heater", "use", 3000)
    for said in ("my mini tankless", "point-of-use water heater under the sink", "small tankless"):
        assert app.match_appliance(said)["label"] == "Small tankless water heater", said
    # The whole-house kind and the tank kind are still their own entries.
    assert (app.match_appliance("tankless water heater")["label"], app.match_appliance("tankless water heater")["runs"]) == ("Electric tankless water heater", "use")
    assert (app.match_appliance("electric water heater")["label"], app.match_appliance("electric water heater")["runs"]) == ("Electric water heater", "cycles")

    add(home, "Small tankless water heater", 3000)
    waiting = listed()["Small tankless water heater"]
    assert (waiting["usage_kind"], waiting["usage_question"]) == ("use", "About how many hours a day is it used?")
    home.post(f"/load-items/{waiting['id']}/usage", data={**Q, "usage_kind": "use", "use_hours": "0.5"})
    heater = listed()["Small tankless water heater"]
    assert heater["typical_day_kwh"] == 1.5 and heater["usage_text"] == "Only when used: about 30 minutes a day"
    assert heater["unattended_watts"] == 0.0                                 # Nothing drawn with nobody running hot water.
    totals = strip(page(home)[0])
    assert totals["A typical day"] == "1.5 kWh" and totals["Running by themselves"] == "0 W"
    options = {option.get("value"): option for option in page(home)[0].xpath('//form[@id="add-equipment"]//datalist/option')}
    assert (options["Small tankless water heater"].get("data-runs"), options["Small tankless water heater"].get("data-watts")) == ("use", "3000")
