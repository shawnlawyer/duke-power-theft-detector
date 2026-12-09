"""The two halves of what used to be one long account form.

**My House** is the building: who lives there, when it was built, how big it is, and anything
lasting worth knowing about it.

**Utility account details** is the electric service: where it is delivered, which company
delivers it, the account number and the meter. One account has one meter.

Each half saves only its own fields and leaves the other half, and everything else on the
profile, exactly as it was.
"""
from __future__ import annotations

import re
from datetime import datetime

import commission_review

ABOUT_LIMIT = 500
MAX_PEOPLE = 30
_KEPT = ("address", "zip_code", "occupant_count", "year_built", "square_footage",
         "heating_system", "cooling_system", "water_heater", "notes")


def ensure_columns(api, conn) -> None:
    """The address in its parts. `address` stays as the one-line form every other page already reads."""
    columns = api.table_columns(conn, "household_profiles")
    for column in ("street_address", "city", "state"):
        if columns and column not in columns:
            conn.execute(f"ALTER TABLE household_profiles ADD COLUMN {column} TEXT")


def _existing(api, number: str) -> dict[str, str]:
    profile = api.load_household_profile(number)
    return {name: ("" if profile.get(name) is None else str(profile.get(name))) for name in _KEPT}


# --- My House ----------------------------------------------------------------------------------


def people_choices() -> list[tuple[str, str]]:
    choices = [("", "Not given"), ("0", "No one lives here")]
    choices += [(str(count), str(count)) for count in range(1, MAX_PEOPLE + 1)]
    return choices


def house(api, account: dict) -> dict[str, object]:
    profile = api.load_household_profile(str(account["account_number"]))
    return {
        "occupant_count": profile.get("occupant_count"),
        "year_built": profile.get("year_built"),
        "square_footage": profile.get("square_footage"),
        "about": profile.get("notes") or "",
    }


def clean_house(form_like) -> dict[str, str]:
    """Check what was typed, exactly as typed. Nothing is rounded, capped or filled in."""
    people = str(form_like.get("occupant_count") or "").strip()
    if people and (not people.isdigit() or int(people) > MAX_PEOPLE):
        raise ValueError(f"Choose how many people live here, from the list (up to {MAX_PEOPLE}).")
    year = str(form_like.get("year_built") or "").strip()
    if year:
        if not re.fullmatch(r"\d{1,4}", year) or int(year) < 1:
            raise ValueError("Enter the year the house was built as a year, such as 1987.")
        if int(year) > datetime.now().year:
            raise ValueError("The year built cannot be in the future.")
    area = str(form_like.get("square_footage") or "").replace(",", "").strip()
    if area and (not area.isdigit() or int(area) < 1):
        raise ValueError("Enter the square feet as a whole number, such as 1850.")
    about = str(form_like.get("about") or "").replace("\r\n", "\n").strip()
    if len(about) > ABOUT_LIMIT:
        raise ValueError(f"Keep the note about the house to {ABOUT_LIMIT} characters. It is {len(about)} now.")
    return {"occupant_count": people, "year_built": year, "square_footage": area, "notes": about}


def save_house(api, account: dict, form_like) -> None:
    number = str(account["account_number"])
    merged = _existing(api, number)
    merged.update(clean_house(form_like))
    api.save_household_profile(number, merged)


# --- Utility account details -------------------------------------------------------------------


def split_address(address: str | None) -> dict[str, str]:
    """Read "12 Oak Ln, Portland, OR 97201" into its parts, for homes saved as one line."""
    text = " ".join(str(address or "").split())
    parts = [part.strip() for part in text.split(",") if part.strip()]
    state = commission_review.state_from_address(text) or ""
    if state and len(parts) >= 3:
        return {"street_address": ", ".join(parts[:-2]), "city": parts[-2], "state": state}
    if state and len(parts) == 2:
        return {"street_address": parts[0], "city": "", "state": state}
    return {"street_address": text, "city": "", "state": ""}


def utility_account(api, account: dict) -> dict[str, object]:
    number = str(account["account_number"])
    profile = api.load_household_profile(number)
    with api.get_db_connection() as conn:
        row = conn.execute(
            "SELECT street_address, city, state FROM household_profiles WHERE account_id = ?", (int(account["id"]),)
        ).fetchone()
    saved = {name: (row[name] or "") for name in ("street_address", "city", "state")} if row is not None else {}
    parts = saved if any(saved.values()) else split_address(profile.get("address"))
    return {
        **parts,
        "zip_code": profile.get("zip_code") or "",
        "energy_company": account.get("energy_company") or "",
        "account_number": number,
        "meter_id": account.get("meter_value") or "",
    }


def match_company(api, zip_code: str, address: str) -> tuple[str | None, str | None]:
    """The one electric company that serves an address, or None with the reason it could not be told."""
    try:
        found = api.lookup_energy_company_by_zip(zip_code, address)
    except ValueError as exc:
        return None, str(exc)
    except Exception as exc:
        api.log_handled_exception("utility_account.lookup_failed", exc)
        return None, "The electric company lookup is not answering right now."
    company = str(found.get("energy_company") or "").strip()
    return (company or None), (None if company else "No electric company was found for that address.")


def save_utility_account(api, account: dict, form_like) -> dict[str, object]:
    """Save the service address, the electric company and the meter ID.

    The company is worked out from the address. Only when exactly one cannot be found does the
    person choose it, from the companies this site supports. Returns {"needs_choice": True, ...}
    without saving when that choice is still to be made.
    """
    number = str(account["account_number"])
    street = api.clean_form_text(form_like.get("street_address"), "street address", max_length=200)
    city = api.clean_form_text(form_like.get("city"), "city", max_length=100)
    state = str(form_like.get("state") or "").strip().upper()
    if not street:
        raise ValueError("Enter the street address where this account receives electricity.")
    if not city:
        raise ValueError("Enter the city.")
    if state not in commission_review.STATES:
        raise ValueError("Choose the state.")
    zip_code = api.clean_zip_code(form_like.get("zip_code"), required=True)
    meter_id = api.clean_form_text(form_like.get("meter_id"), "meter ID", max_length=100)
    address = f"{street}, {city}, {state}"

    chosen = api.clean_energy_company(form_like.get("energy_company")) if form_like.get("energy_company") else ""
    company, reason = match_company(api, zip_code, address)
    if company is None:
        supported = set(api.list_energy_companies())
        if chosen and chosen in supported:
            company = chosen
        else:
            return {"needs_choice": True, "reason": reason,
                    "values": {"street_address": street, "city": city, "state": state, "zip_code": zip_code, "meter_id": meter_id}}

    merged = _existing(api, number)
    merged.update({"address": address, "zip_code": zip_code})
    api.save_household_profile(number, merged)
    api.save_account_profile(number, energy_company=company, meter_value=meter_id)
    with api.get_db_connection() as conn:
        conn.execute(
            "UPDATE household_profiles SET street_address = ?, city = ?, state = ?, jurisdiction_code = ? WHERE account_id = ?",
            (street, city, state, state, int(account["id"])),
        )
        conn.commit()
    return {"needs_choice": False, "energy_company": company}


# --- Heating, cooling and water heating belong on the equipment list ----------------------------


def profile_equipment(api, account: dict, load_items: list[dict]) -> list[dict[str, object]]:
    """Heating, cooling and water-heater notes typed on the old account form, not yet on the equipment list.

    They were free text with no wattage, so nothing is added for anyone: each is offered once, to be
    added with its real wattage. A heat pump named for both heating and cooling is offered once.
    """
    profile = api.load_household_profile(str(account["account_number"]))
    listed = " | ".join(str(item.get("label") or "").lower() for item in load_items)
    offered: dict[str, dict[str, object]] = {}
    for field, role in (("heating_system", "Heating"), ("cooling_system", "Cooling"), ("water_heater", "Water heater")):
        text = " ".join(str(profile.get(field) or "").split())
        if not text:
            continue
        key = text.lower()
        if key in offered:
            offered[key]["roles"].append(role)
            continue
        words = [word for word in re.findall(r"[a-z]+", key) if len(word) > 3]
        already = key in listed or (bool(words) and all(word in listed for word in words))
        if not already:
            offered[key] = {"label": text, "roles": [role]}
    return list(offered.values())
