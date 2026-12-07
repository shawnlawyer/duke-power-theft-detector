"""One honest answer, for any electric company, to "how does my data get here, and is it up to date?"

There are four places that know something about a utility:

- the download guides (utility_guides.py): step-by-step instructions for getting a file;
- the automatic connectors (Duke helper, National Grid, Xcel, Con Edison / Orange & Rockland) and
  whether each is actually switched on right now;
- the staff onboarding list (utility_onboarding.py): where approval and setup stand;
- the account's own records: its connections and its latest reading.

This module joins them for one account, so a customer of any company sees the same kind of answer.

Two rules keep it honest:

- What a customer is told about automatic updates comes from whether the connector is switched on
  right now, never from the onboarding list alone. The list records intentions and paperwork; a
  customer must not be told something works because a form says so.
- Nothing from the staff list is shown to customers except through the fixed sentences below. Its
  notes, blockers and evidence stay internal.

`mismatches` is the staff side of the same join: where the product and the list disagree.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from utility_guides import get_utility_download_guide, normalize_provider_name

# Guides whose slug differs from the onboarding list's id for the same utility.
REGISTER_ALIASES = {"lge": "lge_ku_odp", "kentucky-utilities": "lge_ku_odp", "old-dominion-power": "lge_ku_odp"}

HEADLINES = {
    "available": "Automatic updates are available for {provider}.",
    "optional": "Uploading a file works for {provider}. Automatic updates are optional.",
    "not_switched_on": "Automatic updates for {provider} are not switched on yet.",
    "file": "{provider} data comes in by file for now.",
    "unknown": "We do not have step-by-step instructions for {provider} yet.",
    "unset": "Choose your electric company to see how to bring in its data.",
}
DETAILS = {
    "available": "Connect your {provider} account below and new readings are brought in each day. You can still upload a file whenever you like.",
    "optional": "Download your history from {provider} and upload it here. If you want new readings brought in each day, you can also set up the sign-in helper below; it runs on your own computer.",
    "not_switched_on": "Until they are, download your history from {provider} and upload it here. Nothing is collected from {provider} for you automatically yet.",
    "file": "Download your usage history from {provider}, then upload it here. Automatic updates are not available for {provider} yet.",
    "unknown": "If {provider}'s website lets you download your usage as a Green Button XML or interval CSV file, you can upload that here.",
    "unset": "Set it on your Account page. Until then you can still upload any Green Button XML or interval CSV file.",
}


def register_index(host) -> dict:
    """The onboarding list, findable by id and by normalised name."""
    with host.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute("SELECT id, name, registration, connection, queue FROM utility_onboarding").fetchall()]
    index = {}
    for row in rows:
        index[str(row["id"])] = row
        index.setdefault("name:" + normalize_provider_name(str(row["name"])), row)
    return index


def register_entry(company: str | None, index: dict) -> dict | None:
    if not (company or "").strip():
        return None
    guide = get_utility_download_guide(company)
    if guide is not None:
        slug = guide.slug.replace("-", "_")
        entry = index.get(REGISTER_ALIASES.get(guide.slug, slug)) or index.get("name:" + normalize_provider_name(guide.provider))
        if entry is not None:
            return entry
    return index.get("name:" + normalize_provider_name(company))


def connector(host, company: str | None) -> dict | None:
    """The automatic connector for this company, if there is one, and whether it is switched on right now."""
    name = (company or "").strip()
    if not name:
        return None
    key = host.coned_oru.provider_key(name)
    if key:
        return {"name": "Con Edison / Orange & Rockland", "available": bool(host.coned_oru.available(key))}
    if host.xcel.provider_matches(name):
        return {"name": "Xcel Energy", "available": bool(host.xcel.available())}
    if host.national_grid.provider_matches(name):
        return {"name": "National Grid", "available": bool(host.national_grid.available())}
    if "duke" in name.lower():
        # The Duke helper runs on the customer's own computer; nothing has to be switched on here.
        return {"name": "Duke Energy sign-in helper", "available": True, "optional": True}
    return None


def automatic_state(host, company: str | None) -> str:
    name = (company or "").strip()
    if not name:
        return "unset"
    found = connector(host, name)
    if found is not None:
        if found.get("optional"):
            return "optional"
        return "available" if found["available"] else "not_switched_on"
    return "file" if get_utility_download_guide(name) is not None else "unknown"


def freshness(host, account_id: int) -> dict:
    """The latest reading we hold for an account and the last time a connection brought data in."""
    with host.get_db_connection() as conn:
        latest = conn.execute("SELECT MAX(start_epoch) AS latest FROM interval_readings WHERE account_id = ?", (int(account_id),)).fetchone()
        synced = conn.execute("SELECT MAX(last_sync_at) AS latest FROM utility_connections WHERE account_id = ?", (int(account_id),)).fetchone()
    last_reading = None
    if latest is not None and latest["latest"] is not None:
        last_reading = datetime.fromtimestamp(int(latest["latest"]), ZoneInfo(str(host.DEFAULT_TZ))).date()
    days = (datetime.now(ZoneInfo(str(host.DEFAULT_TZ))).date() - last_reading).days if last_reading else None
    limit = host.usage_alerts.stale_days(host)
    stale = days is not None and days >= limit
    return {
        "last_reading": last_reading,
        "last_reading_label": f"{last_reading.strftime('%B')} {last_reading.day}, {last_reading.year}" if last_reading else "",
        "days_since": days,
        "stale": stale,
        "stale_reason": host.usage_alerts.STALE_REASONS[host.usage_alerts.stale_reason(host, int(account_id))] if stale else "",
        "last_success": str(synced["latest"] or "")[:10] if synced is not None else "",
    }


def for_account(host, account: dict) -> dict:
    """Everything the Utility page says about this account's electric company. Customer-safe."""
    company = str(account.get("energy_company") or "").strip()
    state = automatic_state(host, company)
    guide = get_utility_download_guide(company) if company else None
    label = guide.provider if guide is not None else company
    account_id = account.get("id")
    if account_id is None:
        with host.get_db_connection() as conn:
            found = conn.execute("SELECT id FROM accounts WHERE account_number = ?", (str(account.get("account_number") or ""),)).fetchone()
        account_id = found["id"] if found is not None else 0
    return {
        "provider": company,
        "state": state,
        "headline": HEADLINES[state].format(provider=label or "your electric company"),
        "detail": DETAILS[state].format(provider=label or "your electric company"),
        "guide_slug": guide.slug if guide is not None else "",
        **freshness(host, int(account_id)),
    }


def mismatches(host) -> dict:
    """Where the product and the staff onboarding list disagree. For staff only."""
    index = register_index(host)
    offered = [str(company) for company in host.list_energy_companies()]
    rows, matched_ids, unlisted = [], set(), []
    for company in offered:
        entry = register_entry(company, index)
        found = connector(host, company)
        if entry is None:
            unlisted.append(company)
            continue
        matched_ids.add(str(entry["id"]))
        switched_on = bool(found and found["available"] and not found.get("optional"))
        claims_working = entry["connection"] in ("testing", "verified")
        problem = ""
        if switched_on and not claims_working:
            problem = "Customers are offered an automatic connection, but the list does not record it as tested or working."
        elif claims_working and not switched_on:
            problem = "The list records a working or tested connection, but customers are not offered one."
        if problem:
            rows.append({"company": company, "utility_id": str(entry["id"]), "utility_name": str(entry["name"]), "connection": str(entry["connection"]), "problem": problem})
    ids = {key for key in index if not key.startswith("name:")}
    return {
        "rows": sorted(rows, key=lambda row: row["company"].lower()),
        "offered": len(offered),
        "offered_not_listed": sorted(unlisted, key=str.lower),
        "listed_not_offered": sorted(str(index[key]["name"]) for key in ids - matched_ids),
    }
