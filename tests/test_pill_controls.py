"""Dropdowns in toolbars and headers, and buttons that are not part of a form, are compact pills."""
import re

import app


def rule_for(css, marker):
    start = css.index(marker)
    return css[start:css.index("}", start)]


def test_toolbar_dropdowns_and_buttons_outside_forms_are_pill_sized():
    css = (app.STATIC_DIR / "hew-design.css").read_text()

    dropdowns = rule_for(css, ".hew-app :is(.sort-field, .table-toolbar, .account-switcher, .section-header, .pagination-row, .report-nav) select")
    assert "height: 30px" in dropdowns and "border-radius: var(--hew-radius-pill)" in dropdowns and "width: auto" in dropdowns

    buttons = rule_for(css, ".hew-app :is(button, a.button-secondary, a.button-primary, a.button-link, span.button-secondary):not(form *)")
    assert "min-height: 30px" in buttons and "border-radius: var(--hew-radius-pill)" in buttons
    # Headings that sort a table, filter chips and the marketing buttons keep their own look.
    for kept in (":not(.sort-header)", ":not(.filter-chip)", ":not(.hew-btn)"):
        assert kept in buttons
    # Header and toolbar buttons are pills even when a small form wraps them (the account switcher's Open).
    assert re.search(r"\.hew-app :is\(\.app-topbar, \.account-switcher, \.section-header, \.table-toolbar, \.pagination-row\) :is\(button", buttons)
