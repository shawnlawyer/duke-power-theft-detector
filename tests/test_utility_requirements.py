"""Per-utility requirements: a truthful, itemised record that cannot claim more than the evidence."""
from datetime import date, timedelta

import pytest

import app
import utility_requirements as requirements
from test_app import configure_tmp_paths, customer_sign_in, sign_in

TODAY = date.today().isoformat()
BASE = "/staff/utilities/conedison/requirements"


@pytest.fixture
def client(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config["TESTING"] = True
    client = app.web_app.test_client()
    sign_in(client)
    return client


def rows(utility_id="conedison"):
    return {row["id"]: row for row in requirements.for_utility(app, utility_id)}


def form(row, **changes):
    data = {key: row[key] for key in requirements.FIELDS}
    data.update(revision=row["revision"], **changes)
    return data


def save(client, requirement_id, utility_id="conedison", **changes):
    row = rows(utility_id)[requirement_id]
    return client.post(f"/staff/utilities/{utility_id}/requirements/{requirement_id}", data=form(row, **changes))


EVIDENCE = {"owner": "Shawn Lawyer", "evidence": "Signed copy kept in the company records folder; sent Dec 6.", "reviewed_on": TODAY}


def test_seed_states_what_was_asked_and_claims_nothing(client):
    with app.get_db_connection() as conn:
        requirements.ensure_schema(app, conn)                 # Running it again adds nothing.
        conn.commit()
    coned, oru = rows("conedison"), rows("orange_rockland")

    assert len(coned) == len(oru) == 22                       # 6 packet items and 16 attestation statements, each utility on its own.
    assert set(coned).isdisjoint(oru)
    for row in list(coned.values()) + list(oru.values()):
        assert row["status"] == "unverified" and row["evidence"] == "" and row["owner"] == "" and row["reviewed_on"] == ""
    summary = requirements.summary(list(coned.values()))
    assert (summary["mandatory"], summary["accepted"], summary["outstanding"], summary["complete"]) == (21, 0, 21, False)
    optional = coned["conedison:attest:audit"]
    assert not optional["mandatory"] and optional["applicability"] == "undetermined" and not optional["outstanding"]
    with app.get_db_connection() as conn:
        counts = {row["utility_id"]: row["n"] for row in conn.execute("SELECT utility_id, COUNT(*) AS n FROM utility_requirements GROUP BY utility_id")}
        assert conn.execute("SELECT COUNT(*) AS n FROM utility_requirements_history").fetchone()["n"] == sum(counts.values())
    assert counts["conedison"] == counts["orange_rockland"] == 22       # The packet rows only; the standard list is not stacked on top.


def test_every_utility_on_the_list_is_tracked_and_none_is_dressed_up(client):
    with app.get_db_connection() as conn:
        register = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM utility_onboarding")}
        requirements.ensure_schema(app, conn)                 # A restart adds nothing.
        conn.commit()
    summaries = requirements.summaries(app)

    assert set(summaries) == set(register) and len(register) == 72
    for utility_id, summary in summaries.items():
        assert summary["accepted"] == 0 and not summary["complete"], utility_id
    xcel = rows("xcel")
    assert len(xcel) == 8 and all(row["status"] == "unverified" and not row["evidence"] and not row["owner"] for row in xcel.values())
    # The onboarding list's own note is carried over word for word, with its next step.
    note = xcel["xcel:register:note"]
    assert note["requirement"] == register["xcel"]["requirements"] and note["action"] == register["xcel"]["next_action"]
    assert note["source"] == "Utility onboarding list entry" and note["applicability"] == "applies"
    # The standard rows are questions, not findings: nothing is said to apply or to be met.
    standard = [row for key, row in xcel.items() if ":baseline:" in key]
    assert len(standard) == 7 and all(row["applicability"] == "undetermined" and row["outstanding"] for row in standard)
    assert all("not taken from this utility's documents" in row["source"] for row in standard)
    assert all(row["requirement"].startswith("Establish ") for row in standard)


def test_a_utility_added_later_gets_the_standard_list_and_edits_are_never_overwritten(client):
    save(client, "xcel:baseline:cost", utility_id="xcel", applicability="not_applicable", evidence="Xcel's program page lists no fee (viewed today).")
    with app.get_db_connection() as conn:
        conn.execute("DELETE FROM utility_requirements WHERE utility_id = 'duke' AND id LIKE 'duke:baseline:%'")   # Simulate rows a person pruned.
        conn.execute(
            """INSERT INTO utility_onboarding (id, name, country, territory, registration, connection, cost, queue, requirements, next_action, revision, updated_at, created_at)
               SELECT 'new_utility', 'New Utility', country, territory, registration, connection, cost, queue, '', '', 1, updated_at, created_at FROM utility_onboarding WHERE id = 'xcel'"""
        )
        requirements.ensure_schema(app, conn)
        conn.commit()

    assert rows("xcel")["xcel:baseline:cost"]["applicability"] == "not_applicable"       # The edit stands.
    assert list(rows("duke")) == ["duke:register:note"]                                    # A utility with any rows is left alone.
    assert len(rows("new_utility")) == 7                                                   # No note to carry, so only the standard list.
    page = client.get("/staff/utilities/new_utility/requirements").get_data(as_text=True)
    assert "Third-party registration or approval" in page and "0 of 7" in page


@pytest.mark.parametrize("status", ["implemented", "tested", "submitted", "approved"])
def test_a_claim_needs_an_owner_evidence_and_a_review_date(client, status):
    refused = save(client, "conedison:packet:dsa-signed", status=status)
    assert refused.status_code == 400 and b"is a claim, so it needs" in refused.data
    assert rows()["conedison:packet:dsa-signed"]["status"] == "unverified"

    future = save(client, "conedison:packet:dsa-signed", status=status, **{**EVIDENCE, "reviewed_on": (date.today() + timedelta(days=1)).isoformat()})
    assert future.status_code == 400 and b"cannot be in the future" in future.data

    assert save(client, "conedison:packet:dsa-signed", status=status, **EVIDENCE).status_code == 302
    assert rows()["conedison:packet:dsa-signed"]["status"] == status


def test_not_applicable_needs_a_reason_and_cannot_also_be_claimed_done(client):
    assert save(client, "conedison:attest:audit", applicability="not_applicable").status_code == 400
    assert save(client, "conedison:attest:audit", applicability="not_applicable", status="approved", **EVIDENCE).status_code == 400
    ok = save(client, "conedison:attest:audit", applicability="not_applicable", evidence="Exhibit A marks the audit report as optional.")
    assert ok.status_code == 302 and rows()["conedison:attest:audit"]["applicability"] == "not_applicable"


def test_one_utilitys_acceptance_says_nothing_about_another(client):
    save(client, "conedison:packet:dsa-signed", status="approved", **EVIDENCE)

    assert rows("conedison")["conedison:packet:dsa-signed"]["status"] == "approved"
    assert rows("orange_rockland")["orange_rockland:packet:dsa-signed"]["status"] == "unverified"
    assert requirements.summaries(app)["orange_rockland"]["accepted"] == 0
    # A requirement id from one utility cannot be saved through another utility's page.
    row = rows("conedison")["conedison:packet:dsa-signed"]
    assert client.post("/staff/utilities/orange_rockland/requirements/conedison:packet:dsa-signed", data=form(row, status="missing")).status_code == 404


def test_complete_is_worked_out_and_the_register_cannot_outrun_it(client):
    with app.get_db_connection() as conn:
        record = dict(conn.execute("SELECT * FROM utility_onboarding WHERE id = 'conedison'").fetchone())
    register_form = {key: record[key] for key in app.utility_onboarding.FIELDS}
    register_form.update(revision=record["revision"], queue="complete", blocker="", requirements="")

    blocked = client.post("/staff/utilities/conedison", data=register_form)
    assert blocked.status_code == 400 and b"mandatory requirement(s) the utility has not accepted" in blocked.data

    for requirement_id, row in rows().items():
        if row["mandatory"]:
            assert save(client, requirement_id, status="approved", **EVIDENCE).status_code == 302
    assert not requirements.summary(list(rows().values()))["complete"]            # The optional item is still undetermined.
    save(client, "conedison:attest:audit", applicability="not_applicable", evidence="Marked optional in Exhibit A.")
    summary = requirements.summary(list(rows().values()))
    assert summary["complete"] and summary["outstanding"] == 0


def test_edits_keep_history_and_a_stale_form_is_refused(client):
    row = rows()["conedison:packet:notice-contacts"]
    first = client.post(f"{BASE}/{row['id']}", data=form(row, status="missing", action="Ask the utility for its incident contact."))
    stale = client.post(f"{BASE}/{row['id']}", data=form(row, status="approved", **EVIDENCE))      # Still carrying the old revision.

    assert first.status_code == 302 and stale.status_code == 409 and b"changed while you were editing" in stale.data
    current = rows()[row["id"]]
    assert (current["status"], current["revision"]) == ("missing", 2)
    with app.get_db_connection() as conn:
        history = conn.execute("SELECT revision, actor FROM utility_requirements_history WHERE requirement_id = ? ORDER BY revision", (row["id"],)).fetchall()
        audits = conn.execute("SELECT COUNT(*) AS n FROM audit_events WHERE action = 'utility.requirement_updated'").fetchone()["n"]
    assert [item["revision"] for item in history] == [1, 2] and history[1]["actor"].startswith("Staff #") and audits == 1


def test_adding_a_requirement_for_another_utility(client):
    added = client.post("/staff/utilities/xcel/requirements", data={
        "title": "Green Button Connect registration", "requirement": "Register as a third party.", "source": "Xcel onboarding page",
        "source_version": "", "source_date": "", "applicability": "applies", "mandatory": "1", "owner": "", "evidence": "",
        "action": "Read the current onboarding package first.", "status": "unverified", "reviewed_on": "",
    })
    assert added.status_code == 302 and [row["title"] for row in rows("xcel").values()][-1] == "Green Button Connect registration"
    invalid = client.post("/staff/utilities/xcel/requirements", data={"title": "", "status": "nonsense", "applicability": "applies"})
    assert invalid.status_code == 400 and len(rows("xcel")) == 9
    assert client.post("/staff/utilities/no-such-utility/requirements", data={"title": "x"}).status_code == 404
    page = client.get("/staff/utilities").get_data(as_text=True)
    assert "Requirements: 0 of 9 accepted" in page and "Requirements: 0 of 21 accepted" in page and page.count("Requirements: 0 of") == 72


def test_report_and_export_show_the_record_without_dressing_it_up(client):
    save(client, "conedison:attest:mfa", status="implemented", **EVIDENCE)

    report = client.get("/staff/utilities/requirements/report")
    text = report.get_data(as_text=True)
    assert "no-store" in report.headers["Cache-Control"]
    assert "It is not a certification" in text and "0 of 21" in text and "Company-wide control: Not reviewed" in text
    assert "What our own records show about automatic connections" in text and "None recorded" in text

    export = client.get("/staff/utilities/requirements/export.csv")
    lines = export.get_data(as_text=True).splitlines()
    assert export.headers["Content-Type"].startswith("text/csv") and len(lines) >= 45 + 70 * 8
    assert lines[0].startswith("Utility,Requirement,Mandatory,Applies,Status,Still outstanding")
    assert any(line.startswith("Con Edison,Multi-factor authentication,Yes,Applies,\"In place, not yet tested\",Yes,Shawn Lawyer") for line in lines)


def test_connector_facts_come_from_the_database(client):
    from test_app import authorize_account
    authorize_account("acct-1")
    connection = app.save_utility_connection("acct-1", {
        "provider_name": "Duke Energy", "connection_label": "Main", "access_method": "customer_api_key",
        "access_identifier": "https://utility.example.test/meter.xml", "access_secret": "customer-approved-key-1234",
    })
    with app.get_db_connection() as conn:
        conn.execute("UPDATE utility_connections SET access_method = ?, last_sync_status = 'success', last_sync_at = '2026-12-01T02:15:00' WHERE id = ?", (app.national_grid.METHOD, connection["id"]))
        conn.commit()

    facts = {item["name"]: item for item in requirements.connector_facts(app)}

    assert (facts["National Grid"]["connections"], facts["National Grid"]["succeeded"], facts["National Grid"]["last_success"][:10]) == (1, 1, "2026-12-01")
    assert facts["Xcel Energy"]["connections"] == 0 and facts["Xcel Energy"]["last_success"] == ""
    assert facts["National Grid"]["configured"] is False        # Not set up in this test environment, and it says so.


@pytest.mark.parametrize("path", [BASE, "/staff/utilities/requirements/report", "/staff/utilities/requirements/export.csv"])
def test_only_internal_admin_staff_can_read_or_write(client, path, monkeypatch):
    anonymous = app.web_app.test_client()
    assert anonymous.get(path).status_code == 302 and anonymous.post(BASE, data={"title": "x"}).status_code in (302, 400)
    app.create_customer_user("owner@example.com", "Home Owner", "customer-password-123")
    customer = app.web_app.test_client()
    customer_sign_in(customer)
    assert customer.get(path).status_code in (302, 403)
    assert customer.post(f"{BASE}/conedison:packet:dsa-signed", data={"title": "x"}).status_code in (302, 400, 403)
    monkeypatch.setattr(app, "get_staff_commission_access", lambda staff_id: {"commission_id": 1})   # Staff tied to an outside commission.
    assert client.get(path).status_code == 403
    assert rows()["conedison:packet:dsa-signed"]["status"] == "unverified"
