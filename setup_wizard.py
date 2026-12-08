"""First-time setup, one step per page.

Each step saves into the home's ordinary record (the same one the Account, Alert rules, Breaker box,
Inventory and Upload pages edit), so there is nothing to keep in step and nothing is entered twice.
Which steps are done is read from that record every time, which is what lets someone stop part-way
and pick up later, on any device, at the first step still open.
"""
from __future__ import annotations

import alert_rules
import breaker_box

STEPS = (
    ("home", "Where the home is", "The service address and how many people live there."),
    ("rules", "Time zone and night hours", "So a day starts at the right midnight and the quiet hours are the home's own."),
    ("panel", "Main breaker", "The size of the main breaker sets the most the home can draw."),
    ("house", "What is in the house", "The equipment that uses electricity, so usage can be set against it."),
    ("history", "Meter readings", "Bring in the readings from the electric company."),
)
KEYS = tuple(key for key, _title, _why in STEPS)


def status(api, account: dict) -> dict:
    """Which steps the home's record already answers."""
    number = str(account["account_number"])
    profile = api.load_household_profile(number)
    with api.get_db_connection() as conn:
        readings = conn.execute("SELECT 1 FROM interval_readings WHERE account_id = ? LIMIT 1", (int(account["id"]),)).fetchone() is not None
    done = {
        "home": bool(profile.get("address") and profile.get("zip_code") and profile.get("occupant_count")),
        "rules": bool(alert_rules.saved(api, number)),
        "panel": bool(breaker_box.load(api, account, [])["main_amps"]),
        "house": bool(api.list_load_items(number)),
        "history": readings,
    }
    steps = [{"key": key, "title": title, "why": why, "done": done[key], "number": index + 1} for index, (key, title, why) in enumerate(STEPS)]
    first_open = next((step["key"] for step in steps if not step["done"]), None)
    return {"steps": steps, "done_count": sum(done.values()), "total": len(STEPS), "first_open": first_open, "complete": first_open is None}


def step_view(api, account: dict, requested: str | None) -> dict:
    """The step to show: the one asked for, or the first one still open."""
    state = status(api, account)
    key = requested if requested in KEYS else (state["first_open"] or "done")
    if key == "done":
        return {**state, "current": None, "previous": KEYS[-1], "next": None}
    index = KEYS.index(key)
    return {
        **state, "current": state["steps"][index],
        "previous": KEYS[index - 1] if index > 0 else None,
        "next": KEYS[index + 1] if index + 1 < len(KEYS) else "done",
    }


def save_home(api, account: dict, form_like) -> None:
    """Save the address, ZIP code and number of people without disturbing the rest of the home's profile."""
    number = str(account["account_number"])
    existing = api.load_household_profile(number)
    address = api.clean_form_text(form_like.get("address"), "service address", max_length=300)
    if not address:
        raise ValueError("Enter the service address.")
    zip_code = api.clean_zip_code(form_like.get("zip_code"), required=True)
    people = api.clean_optional_int(form_like.get("occupant_count"), "number of people")
    if people is None or people < 1 or people > 30:
        raise ValueError("Enter how many people live in the home, from 1 to 30.")
    merged = {name: ("" if existing.get(name) is None else str(existing.get(name)))
              for name in ("year_built", "square_footage", "heating_system", "cooling_system", "water_heater", "notes")}
    merged.update({"address": address, "zip_code": zip_code, "occupant_count": str(people)})
    api.save_household_profile(number, merged)
