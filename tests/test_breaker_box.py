"""The virtual breaker box: the panel as entered, what it can carry, and how a day is set against it."""
import re

import pytest

import app
import breaker_box
import day_insight
from test_app import configure_tmp_paths, customer_sign_in, sign_in
from test_day_report import CHARGE, QUIET, add_days, report, text_of


@pytest.fixture
def home(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    monkeypatch.setattr(app, "load_day_weather", lambda *args, **kwargs: {"available": False, "reason": "Weather is off in this test."})
    days = {f"2024-02-{day:02d}": QUIET for day in range(1, 11)}
    days["2024-02-11"] = CHARGE
    add_days(days)
    client = app.web_app.test_client()
    sign_in(client)
    return client


def account():
    return app.find_account("acct-1")


def post(client, path, **fields):
    return client.post(path, data={"account_number": "acct-1", **fields})


def panel():
    return breaker_box.load(app, account())


def test_capacity_is_amps_times_volts():
    assert breaker_box.breaker_kw(20, 1) == 2.4 and breaker_box.breaker_kw(50, 2) == 12.0 and breaker_box.breaker_kw(30, 2) == 7.2
    assert breaker_box.slots_of(5, 1) == (5,) and breaker_box.slots_of(5, 2) == (5, 7)       # Same side, one above the other.


def test_the_panel_is_built_like_the_one_on_the_wall(home):
    assert panel()["main_amps"] is None and panel()["ceiling_kwh"] is None

    post(home, "/breaker-box/main", main_amps="200")
    post(home, "/breaker-box/breakers", slot="1", amps="50", poles="2", label="Range")
    post(home, "/breaker-box/breakers", slot="2", amps="20", poles="1", label="Kitchen outlets")
    post(home, "/breaker-box/breakers", slot="4", amps="60", poles="2", label="Car charger")

    box = panel()
    assert (box["main_amps"], box["main_kw"], box["ceiling_kwh"]) == (200, 48.0, 1152.0)
    assert [(b["slot_label"], b["label"], b["kind"], b["capacity_kw"]) for b in box["breakers"]] == [
        ("1 and 3", "Range", "Double", 12.0), ("2", "Kitchen outlets", "Single", 2.4), ("4 and 6", "Car charger", "Double", 14.4)]
    assert box["breaker_amps"] == 130 and 3 not in box["free_slots"] and 6 not in box["free_slots"] and 5 in box["free_slots"]
    first, second = box["rows"][0], box["rows"][1]
    assert first["left"]["breaker"]["label"] == "Range" and first["left"]["first"] is True
    assert second["left"]["breaker"]["label"] == "Range" and second["left"]["first"] is False      # The lower half of the double.

    page = home.get("/breaker-box", query_string={"account_number": "acct-1"})
    text = text_of(page)
    assert page.status_code == 200 and "Main breaker 200 A 48.0 kW at most · 1152.0 kWh in 24 hours" in text
    assert "1 and 3 50 Range" in text and "3 breakers entered" in text and "Breaker box" in text
    assert page.get_data(as_text=True).count('class="breaker double') == 2


def test_a_slot_holds_one_breaker_and_sizes_come_from_the_list(home):
    post(home, "/breaker-box/breakers", slot="1", amps="50", poles="2", label="Range")
    for fields in (
        {"slot": "1", "amps": "20", "poles": "1"},          # Taken.
        {"slot": "3", "amps": "20", "poles": "1"},          # Lower half of the double.
        {"slot": "5", "amps": "20", "poles": "2", "label": "Blocked"},      # Would need 7: free, so this one is allowed.
        {"slot": "9", "amps": "17", "poles": "1"},          # Not a real size.
        {"slot": "0", "amps": "20", "poles": "1"}, {"slot": "84", "amps": "20", "poles": "2"}, {"slot": "x", "amps": "20", "poles": "1"},
        {"slot": "11", "amps": "20", "poles": "3"},
    ):
        post(home, "/breaker-box/breakers", **fields)
    assert [(b["slot"], b["label"]) for b in panel()["breakers"]] == [(1, "Range"), (5, "Blocked")]
    post(home, "/breaker-box/breakers", slot="7", amps="15", poles="1")            # Now the lower half of "Blocked".
    assert len(panel()["breakers"]) == 2

    for size in ("", "175", "abc"):
        post(home, "/breaker-box/main", main_amps=size)
    assert panel()["main_amps"] is None


def test_inventory_is_placed_on_breakers_one_breaker_each(home):
    charger = app.add_load_item("acct-1", "EV charger", 1, 7200, False)
    heater = app.add_load_item("acct-1", "Space heater", 2, 1500, False)
    post(home, "/breaker-box/breakers", slot="1", amps="60", poles="2", label="Garage")
    post(home, "/breaker-box/breakers", slot="2", amps="20", poles="1", label="Bedrooms")
    garage, bedrooms = (b["id"] for b in panel()["breakers"])

    home.post(f"/breaker-box/breakers/{garage}/loads", data={"account_number": "acct-1", "load_item_ids": [charger["id"], heater["id"], "999999"]})
    assert [item["label"] for item in panel()["breakers"][0]["loads"]] == ["EV charger", "Space heater"] and panel()["unplaced"] == []

    home.post(f"/breaker-box/breakers/{bedrooms}/loads", data={"account_number": "acct-1", "load_item_ids": [heater["id"]]})
    box = panel()
    assert [item["label"] for item in box["breakers"][0]["loads"]] == ["EV charger"]                  # Moved, not copied.
    assert box["breakers"][1]["listed_kw"] == 3.0 and box["breakers"][1]["capacity_kw"] == 2.4 and box["breakers"][1]["over"] is True

    post(home, f"/breaker-box/breakers/{bedrooms}/delete")
    assert len(panel()["breakers"]) == 1 and [item["label"] for item in panel()["unplaced"]] == ["Space heater"]


def test_a_day_is_set_against_what_the_main_breaker_could_deliver(home):
    post(home, "/breaker-box/main", main_amps="200")

    text, _html = report(home, date="2024-02-11")

    assert "The main breaker is 200 amps. At 240 volts it can deliver at most 48.0 kW, which is 1152.0 kWh in 24 hours." in text
    assert "38.4 kWh: 3.3% of what the panel could physically deliver" in text and "was 15.8% of the main breaker's 48.0 kW" in text

    over = breaker_box.against_day({"main_amps": 60, "main_kw": 14.4, "ceiling_kwh": 345.6}, 400.0, 16.0)
    assert over["over"] is True and over["peak_over"] is True and over["share_pct"] == 115.7
    assert breaker_box.against_day({"main_amps": None}, 10, 1) is None
    post(home, "/breaker-box/main", main_amps="60")
    with app.get_db_connection() as conn:
        conn.execute("UPDATE interval_readings SET wh = 5000 WHERE source_path LIKE '%duke%' AND wh > 1000")      # 20 kW readings.
        conn.commit()
    assert "More than the main breaker could deliver." in report(home, date="2024-02-11")[0]


def test_without_a_panel_the_report_says_how_to_add_one(home):
    text, _html = report(home, date="2024-02-11")
    assert "Enter the main breaker size in the breaker box" in text


def test_a_measured_draw_is_matched_to_the_circuits_able_to_carry_it(home):
    assert breaker_box.circuits_for({"breakers": []}, 7.2) == ""                    # Nothing entered, nothing said.
    post(home, "/breaker-box/breakers", slot="1", amps="50", poles="2", label="Range")
    post(home, "/breaker-box/breakers", slot="2", amps="20", poles="1", label="Kitchen outlets")
    post(home, "/breaker-box/breakers", slot="4", amps="30", poles="2", label="Water heater")
    box = panel()

    assert breaker_box.circuits_for(box, 7.2) == "Circuits on the panel large enough to carry 7.2 kW: Water heater (30 A double), Range (50 A double)."
    assert breaker_box.circuits_for(box, 18.0) == (
        "No single circuit on the panel can carry 18.0 kW (the largest carries 12.0 kW), so more than one circuit was in use.")
    text, _html = report(home, date="2024-02-11")
    assert "Circuits on the panel large enough to carry 7.2 kW: Water heater (30 A double), Range (50 A double)." in text
    assert day_insight.CAVEAT in text


def test_viewers_and_other_accounts_cannot_change_the_panel(home):
    app.create_customer_user("viewer@example.com", "View Only", "customer-password-123")
    app.add_account_access_email("acct-1", "viewer@example.com", access_level="Viewer")
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, "viewer@example.com")

    assert post(viewer, "/breaker-box/main", main_amps="200").status_code == 403
    assert post(viewer, "/breaker-box/breakers", slot="1", amps="20", poles="1").status_code == 403
    page = viewer.get("/breaker-box", query_string={"account_number": "acct-1"})
    assert page.status_code == 200 and b"Add a breaker" not in page.data and panel()["main_amps"] is None

    post(home, "/breaker-box/breakers", slot="1", amps="20", poles="1", label="Lights")
    breaker = panel()["breakers"][0]["id"]
    app.save_account_profile("acct-9", display_name="Elsewhere")
    home.post(f"/breaker-box/breakers/{breaker}/delete", data={"account_number": "acct-9"})
    assert len(panel()["breakers"]) == 1                                            # Another account's request does not reach it.


def test_removing_an_account_removes_its_panel(home):
    import account_cleanup
    post(home, "/breaker-box/main", main_amps="200")
    post(home, "/breaker-box/breakers", slot="1", amps="20", poles="1", label="Lights")
    home.post("/day-report/labels", data={"account_number": "acct-1", "label_date": "2024-02-11", "kind": "laundry"})

    account_cleanup.purge_accounts(app, ["acct-1"], confirm=True)

    with app.get_db_connection() as conn:
        for table in ("electrical_panels", "panel_breakers", "panel_breaker_loads", "day_labels"):
            assert conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 0, table
