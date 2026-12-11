"""How each thing on a home's equipment list actually runs.

The list used to hold a wattage and one tick box, and everything built on it assumed an item
drew its full wattage for as long as it was plugged in. Nothing does. A refrigerator is plugged
in all day and its compressor runs for part of it; a space heater stops when the room is warm;
a dishwasher runs for the loads that are put in it; a range nobody cooks on uses nothing.

Each item now says which of these it is:

  steady   draws its power all the time (a router)
  cycles   plugged in all the time, and switches itself on and off (a refrigerator, a space heater)
  use      runs only while someone uses it, for so many hours a day
  loads    runs a load at a time: so many loads a week, each taking so long
  unused   in the house and not used

From that comes the one figure everything else uses: the hours in a day the item really runs.
A typical day's energy is watts x those hours. This is the method in the U.S. Department of
Energy's Energy Saver guide, and it is an estimate: a nameplate wattage is the most an appliance
draws, and most draw less for part of the time they are running.

No hours are assumed. The one starting figure offered is the Department of Energy's rule of thumb
that a refrigerator runs about a third of the time it is plugged in. Everything else is the
customer's own answer, and an item nobody has described is left out of the totals and named as
left out.
"""

from __future__ import annotations

SOURCE = 'U.S. Department of Energy, Energy Saver, "Estimating Appliance and Home Electronic Energy Use"'
SOURCE_URL = "https://www.energy.gov/node/365749"
THIRD_OF_A_DAY = 8.0

KINDS = (
    ("steady", "Draws power all the time", "A router, a modem, a doorbell."),
    ("cycles", "Plugged in all the time, switches itself on and off", "A refrigerator, a space heater on a thermostat, a water heater."),
    ("use", "Runs only when someone uses it", "Lights, a television, a computer, a microwave."),
    ("loads", "Runs a load at a time", "A dishwasher, a washer, a dryer."),
    ("unused", "Not in use", "In the house, and not used."),
)
KIND_KEYS = tuple(key for key, _label, _example in KINDS)
COLUMNS = (("usage_kind", "TEXT"), ("hours_per_day", "REAL"), ("loads_per_week", "REAL"), ("hours_per_load", "REAL"))


def ensure_columns(api, conn) -> None:
    present = api.table_columns(conn, "account_load_items")
    if not present:
        return
    real = "DOUBLE PRECISION" if conn.kind == "postgres" else "REAL"
    added = False
    for name, kind in COLUMNS:
        if name not in present:
            conn.execute(f"ALTER TABLE account_load_items ADD COLUMN {name} {real if kind == 'REAL' else kind}")
            added = True
    if not added:
        return
    # Once, when the columns arrive: give existing items the kind their name implies, so the right
    # question is asked. Hours are filled in only where the catalog has a published figure.
    for row in conn.execute("SELECT id, label FROM account_load_items WHERE usage_kind IS NULL").fetchall():
        start = for_label(api, row["label"])
        if start["usage_kind"]:
            conn.execute(
                "UPDATE account_load_items SET usage_kind = ?, hours_per_day = ? WHERE id = ?",
                (start["usage_kind"], start["hours_per_day"], int(row["id"])),
            )


def for_label(api, label: object) -> dict:
    """Where an item of this name starts: the kind of appliance it is, and hours only if published."""
    match = api.match_appliance(label)
    kind = (match or {}).get("runs") or None
    hours = (match or {}).get("hours_per_day")
    if kind == "steady":
        hours = None
    return {"usage_kind": kind, "hours_per_day": None if hours is None else float(hours), "loads_per_week": None, "hours_per_load": None}


def _number(value: object, name: str, low: float, high: float) -> float | None:
    text = str(value if value is not None else "").strip().replace(",", "")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        raise ValueError(f"Enter {name} as a number.") from None
    if number != number or number < low or number > high:
        raise ValueError(f"{name[0].upper()}{name[1:]} must be between {low:g} and {high:g}.")
    return number


def clean(form) -> dict:
    """What a form says about how an item runs. Only the fields that belong to the chosen kind are kept."""
    kind = str(form.get("usage_kind") or "").strip()
    if kind and kind not in KIND_KEYS:
        raise ValueError("Choose how this item runs from the list.")
    usage = {"usage_kind": kind or None, "hours_per_day": None, "loads_per_week": None, "hours_per_load": None}
    if kind == "cycles":
        usage["hours_per_day"] = _number(form.get("cycle_hours"), "the hours it runs in a day", 0, 24)
    elif kind == "use":
        usage["hours_per_day"] = _number(form.get("use_hours"), "the hours it is used in a day", 0, 24)
    elif kind == "loads":
        usage["loads_per_week"] = _number(form.get("loads_per_week"), "the loads in a week", 0, 200)
        minutes = _number(form.get("minutes_per_load"), "the minutes a load takes", 1, 1440)
        usage["hours_per_load"] = None if minutes is None else minutes / 60.0
    return usage


def run_hours(item: dict) -> float | None:
    """Hours in a typical day the item is really running. None when that has not been said."""
    kind = item.get("usage_kind")
    if kind == "steady":
        return 24.0
    if kind == "unused":
        return 0.0
    if kind in ("cycles", "use"):
        hours = item.get("hours_per_day")
        return None if hours is None else float(hours)
    if kind == "loads":
        loads, each = item.get("loads_per_week"), item.get("hours_per_load")
        if loads is None or each is None:
            return None
        return min(24.0, float(loads) * float(each) / 7.0)
    return None


def _amount(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _hours(value: float) -> str:
    if 0 < value < 1:
        minutes = round(value * 60)
        return f"{minutes} minute{'' if minutes == 1 else 's'}"
    return f"{_amount(value)} hour{'' if value == 1 else 's'}"


def describe(item: dict) -> str:
    """One line a person would say about how the item runs."""
    kind = item.get("usage_kind")
    hours = item.get("hours_per_day")
    if kind == "steady":
        return "Draws power all the time"
    if kind == "unused":
        return "Not in use"
    if kind == "cycles":
        return "Switches itself on and off" + ("" if hours is None else f": runs about {_hours(float(hours))} of the 24")
    if kind == "use":
        return "Only when used" + ("" if hours is None else f": about {_hours(float(hours))} a day")
    if kind == "loads":
        loads, each = item.get("loads_per_week"), item.get("hours_per_load")
        if loads is None or each is None:
            return "A load at a time"
        return f"{_amount(float(loads))} load{'' if float(loads) == 1 else 's'} a week, about {round(float(each) * 60)} minutes each"
    return "Not described yet"


def question(item: dict) -> str | None:
    """What is still needed before the item can be counted, as a question. None when nothing is."""
    if run_hours(item) is not None:
        return None
    kind = item.get("usage_kind")
    if kind == "cycles":
        return "About how many of the 24 hours does it actually run?"
    if kind == "use":
        return "About how many hours a day is it used?"
    if kind == "loads":
        return "How many loads a week, and how long does a load take?"
    return "How does it run?"


def enrich(item: dict) -> dict:
    """Add the worked-out figures to a list item."""
    hours = run_hours(item)
    watts = float(item["total_watts"])
    kind = item.get("usage_kind")
    item["run_hours"] = None if hours is None else round(hours, 2)
    item["typical_day_kwh"] = None if hours is None else round(watts * hours / 1000.0, 2)
    # What it draws averaged over the day while nobody is using anything: only things that run by themselves.
    item["unattended_watts"] = round(watts * hours / 24.0, 1) if kind in ("steady", "cycles") and hours is not None else 0.0
    item["usage_text"] = describe(item)
    item["usage_question"] = question(item)
    item["in_use"] = kind != "unused"
    item["minutes_per_load"] = None if item.get("hours_per_load") is None else round(float(item["hours_per_load"]) * 60)
    return item


def summary(load_items: list[dict]) -> dict:
    described = [item for item in load_items if item.get("typical_day_kwh") is not None]
    waiting = [item for item in load_items if item.get("typical_day_kwh") is None]
    in_use = [item for item in load_items if item.get("in_use", True)]
    return {
        "typical_day_kwh": round(sum(float(item["typical_day_kwh"]) for item in described), 1),
        "described_count": len(described),
        "undescribed_count": len(waiting),
        "undescribed": [str(item["label"]) for item in waiting],
        "unattended_watts": round(sum(float(item.get("unattended_watts") or 0.0) for item in load_items), 1),
        # Everything that is used, switched on at the same moment. A range nobody uses is not in it.
        "at_once_watts": round(sum(float(item["total_watts"]) for item in in_use), 1),
        "unused_count": len(load_items) - len(in_use),
        "source": SOURCE,
        "source_url": SOURCE_URL,
    }
