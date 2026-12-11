"""The customer menu: seven places plus Your account, each with its own short row of tabs.

One list drives the sidebar, the row of tabs under the page title, and which of them is lit, so a
page can never appear in the menu under one name and in the tabs under another.

A tab is (label, endpoint, fixed arguments). `ALSO` names pages that have no tab of their own and
says which tab they belong under: one day's report sits under Days, describing the house sits
under Equipment, and so on.
"""
from __future__ import annotations

SECTIONS = (
    {"key": "home", "label": "My Home", "icon": "bars", "tabs": (
        ("My Home", "customer_dashboard", {}),
    )},
    {"key": "usage", "label": "Usage", "icon": "calendar", "tabs": (
        ("Days", "customer_days_page", {}),
        ("Weeks", "period_report_page", {"period": "week"}),
        ("Months", "period_report_page", {"period": "month"}),
        ("Years", "period_report_page", {"period": "year"}),
        ("Typical day", "customer_hourly_page", {}),
    )},
    {"key": "changes", "label": "Changes", "icon": "alert", "tabs": (
        ("Flagged days", "customer_days_page", {"show": "flagged"}),
        ("Spike intervals", "customer_alerts_page", {}),
        ("Alert settings", "alert_rules_page", {}),
    )},
    {"key": "compare", "label": "Compare", "icon": "compare", "tabs": (
        ("Two periods", "customer_compare_page", {}),
        ("Homes", "compare_homes_page", {}),
        ("Typical homes", "whats_normal_page", {}),
    )},
    {"key": "notes", "label": "Notes", "icon": "document", "tabs": (
        ("Notes", "customer_notes_page", {}),
    )},
    {"key": "house", "label": "My House", "icon": "home", "tabs": (
        ("Home details", "customer_house_page", {}),
        ("Equipment", "customer_inventory_page", {}),
        ("Virtual breaker box", "breaker_box_page", {}),
        ("Set up this home", "setup_page", {}),
    )},
    {"key": "utility", "label": "Utility & Data", "icon": "plug", "tabs": (
        ("Your readings", "customer_utility_page", {}),
        ("Utility account details", "customer_utility_account_page", {}),
        ("People & access", "customer_admin_page", {}),
        ("Upload a file", "customer_history_page", {}),
        ("Get my file", "customer_get_history_page", {}),
        ("Automatic updates", "customer_automatic_page", {}),
        ("Import permission", "customer_permission_page", {}),
    )},
    {"key": "account", "label": "Sign-in, billing & privacy", "icon": "shield", "group": "Your account", "tabs": (
        ("Sign-in & security", "customer_security_page", {}),
        ("Billing", "customer_billing_page", {}),
        ("Data & privacy", "customer_data_requests_page", {}),
    )},
)

# Pages without a tab of their own: endpoint -> (section, tab label).
ALSO = {
    "day_report_page": ("usage", "Days"),
    "customer_home_setup_page": ("house", "Equipment"),
    "commission_sharing_page": ("utility", "People & access"),
    "customer_account_page": ("home", "My Home"),
    "compare_exports": ("compare", "Two periods"),
    "customer_note_page": ("notes", "Notes"),
    "customer_new_note_page": ("notes", "Notes"),
    "import_job_page": ("utility", "Upload a file"),
    "request_account_deletion": ("account", "Data & privacy"),
    "cancel_account_deletion": ("account", "Data & privacy"),
}
# What the page is called at the top, where that differs from its tab.
TITLES = {
    "customer_house_page": "My House",
    "customer_utility_page": "Utility & Data",
    "day_report_page": "Day",
    "customer_account_page": "Your homes",
    "customer_home_setup_page": "Describe your house",
    "commission_sharing_page": "Commission access information",
    "compare_exports": "Comparison result",
    "customer_note_page": "Note",
    "customer_new_note_page": "Add a note",
    "import_job_page": "Adding your file",
}
# Pages that are about the person, not one home: their links carry no account number.
PERSONAL = {"customer_security_page", "customer_data_requests_page"}


def _matches(endpoint: str, view_args: dict, query: dict, tab_endpoint: str, fixed: dict) -> bool:
    if endpoint != tab_endpoint:
        return False
    for name, value in fixed.items():
        if str(view_args.get(name, query.get(name, ""))) != str(value):
            return False
    return True


def layout(endpoint: str | None, view_args: dict | None, query: dict | None) -> dict[str, object]:
    """The menu and tab row for the page being drawn, with the current section and tab marked."""
    endpoint, view_args, query = endpoint or "", dict(view_args or {}), dict(query or {})
    current_section, current_tab = None, None
    # The most specific tab wins: "Flagged days" over "Days" when the page was asked to show flagged days.
    best = -1
    for section in SECTIONS:
        for label, tab_endpoint, fixed in section["tabs"]:
            if _matches(endpoint, view_args, query, tab_endpoint, fixed) and len(fixed) > best:
                current_section, current_tab, best = section["key"], label, len(fixed)
    if current_section is None and endpoint in ALSO:
        current_section, current_tab = ALSO[endpoint]
    menu = []
    tabs = []
    for section in SECTIONS:
        first = section["tabs"][0]
        menu.append({
            "key": section["key"], "label": section["label"], "icon": section["icon"], "group": section.get("group"),
            "endpoint": first[1], "args": dict(first[2]), "personal": first[1] in PERSONAL,
            "current": section["key"] == current_section,
        })
        if section["key"] == current_section and len(section["tabs"]) > 1:
            tabs = [{"label": label, "endpoint": tab_endpoint, "args": dict(fixed), "personal": tab_endpoint in PERSONAL,
                     "current": label == current_tab} for label, tab_endpoint, fixed in section["tabs"]]
    section_label = next((section.get("group") or section["label"] for section in SECTIONS if section["key"] == current_section), None)
    title = TITLES.get(endpoint) or (current_tab if endpoint not in ALSO else None)
    return {"menu": menu, "tabs": tabs, "section": current_section, "section_label": section_label, "tab": current_tab, "title": title}
