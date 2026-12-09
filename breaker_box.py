"""A home's electrical panel, kept as a virtual breaker box.

The main breaker sets the most the home can physically draw. Each breaker below it has a size,
takes one slot or two, and can be given a name and the inventory items it feeds. With that, a day's
usage can be set against a hard ceiling, and a measured draw against the circuits able to carry it.

Slots are numbered the way a real panel is: odd numbers down the left, even numbers down the right.
A double breaker takes two slots on the same side, one above the other (for example 1 and 3).

Capacity is arithmetic on what is entered: amps x 120 volts for a single breaker, amps x 240 volts
for a double breaker and for the main. Nothing here is a statement about what was running.
"""
from __future__ import annotations

MAIN_SIZES = (60, 100, 125, 150, 200, 225, 320, 400)
BREAKER_SIZES = (15, 20, 25, 30, 35, 40, 45, 50, 60, 70, 80, 90, 100, 125)
MAX_SLOTS = 84
DEFAULT_SLOTS = 20


def ensure_tables(api, conn) -> None:
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    number = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS electrical_panels (
            account_id {number} PRIMARY KEY, main_amps INTEGER NOT NULL, updated_at TEXT NOT NULL
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS panel_breakers (
            id {id_type}, account_id {number} NOT NULL, slot INTEGER NOT NULL, amps INTEGER NOT NULL,
            poles INTEGER NOT NULL, label TEXT NOT NULL, created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_panel_breakers_slot ON panel_breakers (account_id, slot)")
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS panel_breaker_loads (
            load_item_id {number} PRIMARY KEY, breaker_id {number} NOT NULL, account_id {number} NOT NULL
        )
    """)


def breaker_kw(amps: int, poles: int) -> float:
    return int(amps) * (240 if int(poles) == 2 else 120) / 1000


def slots_of(slot: int, poles: int) -> tuple[int, ...]:
    return (int(slot), int(slot) + 2) if int(poles) == 2 else (int(slot),)


def save_main(api, account: dict, main_amps) -> int:
    try:
        amps = int(str(main_amps).strip())
    except (TypeError, ValueError):
        raise ValueError("Choose the main breaker size.") from None
    if amps not in MAIN_SIZES:
        raise ValueError("Choose the main breaker size from the list. It is the number on the large breaker at the top of the panel.")
    with api.get_db_connection() as conn:
        conn.execute(
            "INSERT INTO electrical_panels (account_id, main_amps, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT (account_id) DO UPDATE SET main_amps = excluded.main_amps, updated_at = excluded.updated_at",
            (int(account["id"]), amps, api.timestamp_now()),
        )
        conn.commit()
    return amps


def add_breaker(api, account: dict, slot, amps, poles, label) -> dict:
    try:
        slot_number, amp_size, pole_count = int(str(slot).strip()), int(str(amps).strip()), int(str(poles).strip())
    except (TypeError, ValueError):
        raise ValueError("Choose the slot, the size and single or double.") from None
    if pole_count not in (1, 2):
        raise ValueError("A breaker is single or double.")
    if amp_size not in BREAKER_SIZES:
        raise ValueError("Choose the breaker size from the list. It is the number on the breaker's handle.")
    wanted = slots_of(slot_number, pole_count)
    if wanted[0] < 1 or wanted[-1] > MAX_SLOTS:
        raise ValueError(f"Slots run from 1 to {MAX_SLOTS}.")
    name = api.clean_form_text(label, "circuit label", max_length=80) or ""      # A label is optional.
    with api.get_db_connection() as conn:
        taken = set()
        for row in conn.execute("SELECT slot, poles FROM panel_breakers WHERE account_id = ?", (int(account["id"]),)).fetchall():
            taken.update(slots_of(row["slot"], row["poles"]))
        clash = sorted(taken.intersection(wanted))
        if clash:
            raise ValueError(f"Slot {clash[0]} already has a breaker. A double breaker also needs the slot below it on the same side.")
        conn.execute(
            "INSERT INTO panel_breakers (account_id, slot, amps, poles, label, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (int(account["id"]), slot_number, amp_size, pole_count, name, api.timestamp_now()),
        )
        conn.commit()
    return {"slot": slot_number, "amps": amp_size, "poles": pole_count, "label": name}


def remove_breaker(api, account: dict, breaker_id: int) -> bool:
    with api.get_db_connection() as conn:
        conn.execute("DELETE FROM panel_breaker_loads WHERE breaker_id = ? AND account_id = ?", (int(breaker_id), int(account["id"])))
        changed = conn.execute("DELETE FROM panel_breakers WHERE id = ? AND account_id = ?", (int(breaker_id), int(account["id"]))).rowcount
        conn.commit()
    return bool(changed)


def set_loads(api, account: dict, breaker_id: int, load_item_ids) -> int:
    """Say which inventory items a breaker feeds. An item sits on one breaker at a time."""
    account_id = int(account["id"])
    wanted = {int(item) for item in load_item_ids if str(item).strip().isdigit()}
    with api.get_db_connection() as conn:
        if conn.execute("SELECT 1 FROM panel_breakers WHERE id = ? AND account_id = ?", (int(breaker_id), account_id)).fetchone() is None:
            raise ValueError("That breaker is no longer on the panel.")
        owned = {int(row["id"]) for row in conn.execute("SELECT id FROM account_load_items WHERE account_id = ?", (account_id,)).fetchall()}
        wanted &= owned                                                  # Only this home's own items.
        conn.execute("DELETE FROM panel_breaker_loads WHERE breaker_id = ? AND account_id = ?", (int(breaker_id), account_id))
        for item_id in sorted(wanted):
            conn.execute("DELETE FROM panel_breaker_loads WHERE load_item_id = ?", (item_id,))
            conn.execute("INSERT INTO panel_breaker_loads (load_item_id, breaker_id, account_id) VALUES (?, ?, ?)", (item_id, int(breaker_id), account_id))
        conn.commit()
    return len(wanted)


def load(api, account: dict, load_items: list[dict] | None = None) -> dict:
    """The panel as entered, laid out for drawing, with what each circuit and the whole panel can carry."""
    account_id = int(account["id"])
    with api.get_db_connection() as conn:
        main = conn.execute("SELECT main_amps FROM electrical_panels WHERE account_id = ?", (account_id,)).fetchone()
        breakers = [dict(row) for row in conn.execute(
            "SELECT id, slot, amps, poles, label FROM panel_breakers WHERE account_id = ? ORDER BY slot", (account_id,)).fetchall()]
        links = conn.execute("SELECT load_item_id, breaker_id FROM panel_breaker_loads WHERE account_id = ?", (account_id,)).fetchall()
    items = {int(item["id"]): item for item in (load_items if load_items is not None else api.list_load_items(str(account["account_number"])))}
    fed: dict[int, list[dict]] = {}
    for link in links:
        item = items.get(int(link["load_item_id"]))
        if item is not None:
            fed.setdefault(int(link["breaker_id"]), []).append(item)
    placed = {int(link["load_item_id"]) for link in links if int(link["load_item_id"]) in items}
    by_slot: dict[int, dict] = {}
    for breaker in breakers:
        breaker["capacity_kw"] = round(breaker_kw(breaker["amps"], breaker["poles"]), 2)
        breaker["kind"] = "Double" if int(breaker["poles"]) == 2 else "Single"
        breaker["slots"] = slots_of(breaker["slot"], breaker["poles"])
        breaker["slot_label"] = " and ".join(str(slot) for slot in breaker["slots"])
        # A circuit with no label is known by where it sits. "Not labelled" is what older rows stored for a blank.
        stored = str(breaker.get("label") or "").strip()
        breaker["labelled"] = bool(stored) and stored != "Not labelled"
        if not breaker["labelled"]:
            breaker["label"] = ("Slots " if len(breaker["slots"]) > 1 else "Slot ") + breaker["slot_label"]
        breaker["loads"] = fed.get(int(breaker["id"]), [])
        breaker["load_ids"] = {int(item["id"]) for item in breaker["loads"]}
        breaker["listed_kw"] = round(sum(float(item["watts_each"]) * int(item["quantity"]) for item in breaker["loads"]) / 1000, 2)
        breaker["over"] = breaker["listed_kw"] > breaker["capacity_kw"]
        for position, slot in enumerate(breaker["slots"]):
            by_slot[slot] = {"breaker": breaker, "first": position == 0}
    highest = max(by_slot, default=0)
    slot_count = max(DEFAULT_SLOTS, highest + (highest % 2))
    rows = [{"left": {"slot": left, **by_slot.get(left, {"breaker": None, "first": True})},
             "right": {"slot": left + 1, **by_slot.get(left + 1, {"breaker": None, "first": True})}} for left in range(1, slot_count + 1, 2)]
    main_amps = None if main is None else int(main["main_amps"])
    main_kw = None if main_amps is None else main_amps * 240 / 1000
    return {
        "main_amps": main_amps, "main_kw": None if main_kw is None else round(main_kw, 1),
        "ceiling_kwh": None if main_kw is None else round(main_kw * 24, 1),
        "breakers": breakers, "rows": rows, "free_slots": [slot for slot in range(1, slot_count + 3) if slot not in by_slot and slot <= MAX_SLOTS],
        "breaker_amps": sum(int(breaker["amps"]) for breaker in breakers),
        "unplaced": [item for item_id, item in items.items() if item_id not in placed],
        "main_sizes": MAIN_SIZES, "breaker_sizes": BREAKER_SIZES,
    }


def against_day(panel: dict, total_kwh: float, peak_kw: float) -> dict | None:
    """A day set against what the main breaker could deliver."""
    if not panel.get("main_amps"):
        return None
    return {
        "main_amps": panel["main_amps"], "main_kw": panel["main_kw"], "ceiling_kwh": panel["ceiling_kwh"],
        "share_pct": round(float(total_kwh) / panel["ceiling_kwh"] * 100, 1), "over": float(total_kwh) > panel["ceiling_kwh"],
        "peak_share_pct": round(float(peak_kw) / panel["main_kw"] * 100, 1), "peak_over": float(peak_kw) > panel["main_kw"],
    }


def circuits_for(panel: dict, added_kw: float) -> str:
    """Which entered circuits could carry a measured draw, as one plain sentence. Empty when no breakers are entered."""
    breakers = panel.get("breakers") or []
    if not breakers:
        return ""
    able = [breaker for breaker in breakers if breaker["capacity_kw"] >= float(added_kw)]
    if not able:
        return (f"No single circuit on the panel can carry {float(added_kw):.1f} kW (the largest carries"
                f" {max(breaker['capacity_kw'] for breaker in breakers):.1f} kW), so more than one circuit was in use.")
    able.sort(key=lambda breaker: (breaker["capacity_kw"], breaker["slot"]))
    names = [f"{breaker['label']} ({breaker['amps']} A {breaker['kind'].lower()})" for breaker in able[:6]]
    more = "" if len(able) <= 6 else f", and {len(able) - 6} more"
    return f"Circuits on the panel large enough to carry {float(added_kw):.1f} kW: " + ", ".join(names) + more + "."
