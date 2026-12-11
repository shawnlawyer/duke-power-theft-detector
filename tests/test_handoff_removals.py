"""December 9th handoff: things taken off the pages, and the breaker form's new wording."""
import pytest
from lxml import html as lxml_html

import app
import breaker_box
from test_app import authorize_account, configure_tmp_paths, customer_sign_in, sign_in


@pytest.fixture
def customer(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    authorize_account("acct-1", email="owner@example.com")
    app.add_load_item("acct-1", "Electric water heater", 1, 4500, False)
    client = app.web_app.test_client()
    customer_sign_in(client)
    return client


def test_the_customer_area_offers_no_full_data_download(customer):
    for path in ("/customer/account", "/customer/data-requests", "/customer", "/customer/billing"):
        page = customer.get(path, query_string={"account_number": "acct-1"})
        assert page.status_code == 200, path
        assert b"Download my data" not in page.data and b"data-export" not in page.data, path
    requests_page = customer.get("/customer/data-requests").data
    assert b"Ask for your account data to be deleted" in requests_page and b"Download a copy" not in requests_page


def test_equipment_has_no_notes_box_inner_heading_or_introduction(customer):
    document = lxml_html.fromstring(customer.get("/customer/inventory", query_string={"account_number": "acct-1"}).data)
    form = document.xpath('//form[contains(@class, "inventory-form")]')[0]
    assert [field.get("name") for field in form.xpath('.//input[not(@type="hidden")]')] == [
        "label", "quantity", "watts_each", "cycle_hours", "use_hours", "loads_per_week", "minutes_per_load",
    ]
    assert form.xpath('.//select/@name') == ["usage_kind"]                  # How it runs replaced the tick box.
    text = document.text_content()
    assert "What should your meter be able to draw" not in text and "Household load record" not in text
    assert "Add appliances, lights, fans" not in text
    assert "Electric water heater" in text and "All in use at once" in text          # The list and its totals are untouched.


def test_the_breaker_form_asks_for_a_starting_slot_a_number_of_slots_and_an_optional_label(customer):
    query = {"account_number": "acct-1"}
    customer.post("/breaker-box/main", data={**query, "main_amps": "200"})
    document = lxml_html.fromstring(customer.get("/breaker-box", query_string=query).data)
    labels = [label.strip() for label in document.xpath('//form[contains(@action, "/breaker-box/breakers")]//label/span/text()')]
    assert labels[:4] == ["Starting slot", "Size, in amps", "Number of slots", "Circuit label (optional)"]
    assert not document.xpath('//input[@name="label"]/@required')
    assert "What it feeds" not in document.text_content()

    # No label is fine. A two-slot breaker takes its slot and the one below it on the same side.
    assert customer.post("/breaker-box/breakers", data={**query, "slot": "1", "amps": "60", "poles": "2", "label": ""}).status_code == 302
    assert customer.post("/breaker-box/breakers", data={**query, "slot": "2", "amps": "20", "poles": "1", "label": "Kitchen outlets"}).status_code == 302
    panel = breaker_box.load(app, app.find_account("acct-1"))
    double, single = panel["breakers"]
    assert (double["slots"], double["labelled"], double["label"]) == ((1, 3), False, "Slots 1 and 3")
    assert (single["slots"], single["labelled"], single["label"]) == ((2,), True, "Kitchen outlets")
    assert 1 not in panel["free_slots"] and 3 not in panel["free_slots"] and 2 not in panel["free_slots"]

    page = customer.get("/breaker-box", query_string=query).data.decode()
    assert "Circuit label" in page and "No label" in page and "1 and 3" in page
    # Slot 3 belongs to the double breaker: it cannot be given to another, and a pair cannot start where it would overlap.
    for slot, poles in (("3", "1"), ("3", "2"), ("1", "1")):
        customer.post("/breaker-box/breakers", data={**query, "slot": slot, "amps": "20", "poles": poles, "label": "Other"})
    assert len(breaker_box.load(app, app.find_account("acct-1"))["breakers"]) == 2
    # A pair cannot hang off the end of the panel.
    with pytest.raises(ValueError):
        breaker_box.add_breaker(app, app.find_account("acct-1"), breaker_box.MAX_SLOTS, 30, 2, "")


def test_an_older_blank_label_reads_the_same_as_a_new_one(customer):
    account = app.find_account("acct-1")
    breaker_box.save_main(app, account, 200)
    with app.get_db_connection() as conn:
        conn.execute("INSERT INTO panel_breakers (account_id, slot, amps, poles, label, created_at) VALUES (?, 5, 20, 1, 'Not labelled', '2026-12-07T00:00:00')", (int(account["id"]),))
        conn.commit()
    breaker = breaker_box.load(app, account)["breakers"][0]
    assert (breaker["labelled"], breaker["label"]) == (False, "Slot 5")


def test_public_pages_drop_the_professionals_link_and_the_zip_promise(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    seen = 0
    for path in ("/", "/features", "/pricing", "/how-it-works"):
        page = client.get(path, base_url="https://homeenergywatch.com")
        assert page.status_code == 200, path
        seen += 1
        text = page.get_data(as_text=True)
        assert "For Professionals" not in text, path
        assert "ZIP download" not in text and "everything on file" not in text.lower(), path
    assert seen == 4
    # The page itself still exists for anyone who has its address; only the links to it are gone.
    assert client.get("/for-professionals", base_url="https://homeenergywatch.com").status_code == 200
