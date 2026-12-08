"""What each utility requires of us, one requirement at a time, with the evidence for where it stands.

This sits beside the utility onboarding register (utility_onboarding.py). The register holds one
status per utility; this holds that utility's individual requirements: where each one comes from,
whether it applies, who owns it, what evidence exists, what is still to do, and its status.

Rules this file enforces, because the point is a truthful record:

- Every requirement belongs to one utility. An approval or agreement recorded for one utility says
  nothing about another, even when the same paperwork covers both.
- A status that claims something (in place, tested, submitted, accepted) needs an owner, evidence
  and a review date. "Does not apply" needs the reason.
- A utility's requirements count as finished only when every mandatory requirement that applies has
  been accepted by that utility. That is worked out here, never typed in.
- Nothing here signs, submits or sends anything, changes a connection, or enables collection. It
  records what people have done and can show.

Seeded requirements start as "Not verified" with no evidence. The seed states what was asked of us,
never that we meet it.
"""
from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import date, datetime, timezone

from flask import abort, flash, redirect, render_template, request, url_for

STATUSES = {
    "unverified": "Not verified",
    "missing": "Not in place",
    "implemented": "In place, not yet tested",
    "tested": "In place and tested",
    "submitted": "Submitted to the utility",
    "approved": "Accepted by the utility",
}
CLAIMS = ("implemented", "tested", "submitted", "approved")   # Statuses that assert something was done.
APPLICABILITY = {"undetermined": "Not yet determined", "applies": "Applies", "not_applicable": "Does not apply"}
TEXT_LIMITS = {"title": 200, "requirement": 4000, "source": 400, "source_version": 200, "owner": 120, "evidence": 4000, "action": 2000}
FIELDS = ("title", "requirement", "source", "source_version", "source_date", "applicability", "mandatory", "owner", "evidence", "action", "status", "reviewed_on")

SETUP_840_SOURCE = "Setup 840 Data Security Agreement with Exhibit A (Self-Attestation), as received from the utility"
SETUP_840_UTILITIES = ("conedison", "orange_rockland")
SETUP_840_PACKET = (
    ("dsa-signed", "Signed Data Security Agreement returned", "Return the Data Security Agreement signed by an authorized officer. The utility has said registration is complete but the signed agreement was not received."),
    ("attestation-signed", "Signed Self-Attestation returned", "Return Exhibit A (Self-Attestation) with every required statement initialed and the form signed. A statement may be initialed only when the evidence supports it."),
    ("execution-copies", "Execution copies for each utility confirmed", "Confirm with the utility whether one signed packet covers both Con Edison and Orange & Rockland or each needs its own. The received guide and reply do not settle this."),
    ("notice-contacts", "Notice and incident contacts confirmed", "Confirm the utility's contacts for formal notices and for reporting a security incident, and ours as given to the utility."),
    ("revocation-retention", "Customer withdrawal and retained records handled", "Confirm how a customer's withdrawal of consent is honored for this utility's data, including what is kept in reports, uploads and backups, and for how long."),
    ("technical-onboarding", "Technical onboarding completed", "Complete the utility's technical onboarding and testing after it has reviewed the signed packet. Submitting the packet is not approval."),
)


# What has to be established for any utility before its data can be collected automatically. These
# are questions to answer from that utility's own current documents. They say nothing about what
# the answer is, so each starts as "Not verified" and "Not yet determined".
BASELINE_SOURCE = "Standard list of what to establish for every utility; not taken from this utility's documents"
BASELINE = (
    ("registration", "Third-party registration or approval",
     "Establish which program this utility uses for third-party data access, whether we must register or be approved, and where that stands."),
    ("agreements", "Agreements and security terms",
     "Establish every agreement this utility requires (data security, terms of use, representative or hosting agreements), its current version, and any attestation, insurance or certificate it asks for."),
    ("authorization", "Customer authorization",
     "Establish how a customer authorizes sharing with us at this utility, what the utility must see as proof, how long an authorization lasts, and what ends it (including inactivity)."),
    ("technical", "Technical onboarding and testing",
     "Establish the technical steps this utility requires before live use: credentials, endpoints, any workbook or certification, and test customers."),
    ("revocation", "Customer withdrawal and retained data",
     "Establish what this utility requires when a customer withdraws: what must stop, what must be deleted, and what may be kept in reports, uploads and backups."),
    ("contacts", "Notice and incident contacts",
     "Establish this utility's contacts and deadlines for formal notices and for reporting a security incident, and the contacts it holds for us."),
    ("cost", "Fees and paid prerequisites",
     "Establish every fee or paid prerequisite for access at this utility. Flag any required cost before anything is bought or agreed."),
)


def seed_baseline(conn, utility: dict) -> int:
    """Give a utility that has no itemised requirements the standard list, plus its onboarding-list note.

    Only for a utility with no rows at all, so nothing a person has entered is ever touched. The
    onboarding list's own "outstanding requirements" note is carried over word for word as one row,
    with its next step, so the two records agree. Returns how many rows were added.
    """
    utility_id = str(utility["id"])
    if conn.execute("SELECT 1 FROM utility_requirements WHERE utility_id = ? LIMIT 1", (utility_id,)).fetchone() is not None:
        return 0
    stamp = now()
    seeds = []
    note = str(utility.get("requirements") or "").strip()
    if note:
        seeds.append((f"{utility_id}:register:note", "From the onboarding list", note, "Utility onboarding list entry",
                      str(utility.get("reviewed_on") or ""), "applies", str(utility.get("next_action") or "").strip()))
    seeds += [(f"{utility_id}:baseline:{key}", title, text, BASELINE_SOURCE, "", "undetermined", "") for key, title, text in BASELINE]
    added = 0
    for order, (requirement_id, title, text, source, source_date, applies, action) in enumerate(seeds, 1):
        record = {"title": title, "requirement": text, "source": source, "source_version": "", "source_date": source_date,
                  "applicability": applies, "mandatory": 1, "owner": "", "evidence": "", "action": action, "status": "unverified", "reviewed_on": ""}
        inserted = conn.execute(
            """INSERT INTO utility_requirements (id, utility_id, title, requirement, source, source_date, applicability, mandatory, action, sort_order, updated_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING""",
            (requirement_id, utility_id, title, text[:TEXT_LIMITS["requirement"]], source, source_date, applies, action[:TEXT_LIMITS["action"]], order, stamp, stamp),
        ).rowcount
        if inserted:
            _add_history(conn, requirement_id, record, 1, "Standard list added; nothing verified", stamp)
            added += 1
    return added


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_schema(host, conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS utility_requirements (
        id TEXT PRIMARY KEY, utility_id TEXT NOT NULL, title TEXT NOT NULL, requirement TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '', source_version TEXT NOT NULL DEFAULT '', source_date TEXT NOT NULL DEFAULT '',
        applicability TEXT NOT NULL DEFAULT 'undetermined', mandatory INTEGER NOT NULL DEFAULT 1,
        owner TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '', action TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'unverified', reviewed_on TEXT NOT NULL DEFAULT '', shared_control TEXT NOT NULL DEFAULT '',
        sort_order INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_utility_requirements_utility ON utility_requirements (utility_id, sort_order)")
    conn.execute("""CREATE TABLE IF NOT EXISTS utility_requirements_history (
        id TEXT PRIMARY KEY, requirement_id TEXT NOT NULL, revision INTEGER NOT NULL, actor TEXT NOT NULL,
        changed_at TEXT NOT NULL, snapshot TEXT NOT NULL, UNIQUE (requirement_id, revision))""")
    stamp = "2026-12-06T00:00:00+00:00"
    for utility_id in SETUP_840_UTILITIES:
        if conn.execute("SELECT 1 FROM utility_onboarding WHERE id = ?", (utility_id,)).fetchone() is None:
            continue
        seeds = [(f"{utility_id}:packet:{key}", title, text, 1, "") for key, title, text in SETUP_840_PACKET]
        seeds += [
            (f"{utility_id}:attest:{key}", title, text, 1 if required else 0, key)
            for key, title, text, required in host.security_checklist.CONTROLS
        ]
        for order, (requirement_id, title, text, mandatory, shared) in enumerate(seeds, 1):
            record = {"title": title, "requirement": text, "source": SETUP_840_SOURCE, "source_version": "", "source_date": "",
                      "applicability": "applies" if mandatory else "undetermined", "mandatory": mandatory, "owner": "", "evidence": "",
                      "action": "", "status": "unverified", "reviewed_on": ""}
            inserted = conn.execute(
                """INSERT INTO utility_requirements (id, utility_id, title, requirement, source, applicability, mandatory, shared_control, sort_order, updated_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING""",
                (requirement_id, utility_id, title, text, SETUP_840_SOURCE, record["applicability"], mandatory, shared, order, stamp, stamp),
            ).rowcount
            if inserted:
                _add_history(conn, requirement_id, record, 1, "Imported from the received packet; nothing verified", stamp)
    # Every other utility on the onboarding list gets the standard list, so none is left untracked.
    for utility in [dict(row) for row in conn.execute("SELECT * FROM utility_onboarding ORDER BY id").fetchall()]:
        seed_baseline(conn, utility)


def _add_history(conn, requirement_id: str, record: dict, revision: int, actor: str, stamp: str) -> None:
    conn.execute(
        "INSERT INTO utility_requirements_history (id, requirement_id, revision, actor, changed_at, snapshot) VALUES (?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), requirement_id, revision, actor, stamp, json.dumps({key: record[key] for key in FIELDS}, sort_keys=True)),
    )


def validate(form) -> tuple[dict, list[str]]:
    record = {key: str(form.get(key) or "").strip() for key in FIELDS if key != "mandatory"}
    record["mandatory"] = 1 if str(form.get("mandatory") or "") == "1" else 0
    errors = []
    if not record["title"]:
        errors.append("Give the requirement a short name.")
    for key, limit in TEXT_LIMITS.items():
        if len(record[key]) > limit:
            errors.append(f"{key.replace('_', ' ').capitalize()} is too long (limit {limit} characters).")
    if record["status"] not in STATUSES:
        errors.append("Choose a status from the list.")
    if record["applicability"] not in APPLICABILITY:
        errors.append("Choose whether this requirement applies.")
    for key, label in (("source_date", "The document date"), ("reviewed_on", "The review date")):
        if record[key]:
            try:
                if date.fromisoformat(record[key]) > date.today():
                    errors.append(f"{label} cannot be in the future.")
            except ValueError:
                errors.append(f"{label} is not a valid date.")
    if record["status"] in CLAIMS:
        missing = [label for key, label in (("owner", "who is responsible"), ("evidence", "the evidence"), ("reviewed_on", "the review date")) if not record[key]]
        if missing:
            errors.append(f"\"{STATUSES[record['status']]}\" is a claim, so it needs {', '.join(missing)}.")
        if record["applicability"] != "applies":
            errors.append(f"\"{STATUSES[record['status']]}\" only makes sense for a requirement marked as applying.")
    if record["applicability"] == "not_applicable" and not record["evidence"]:
        errors.append("Say in the evidence box why this requirement does not apply, and where that comes from.")
    return record, errors


def for_utility(host, utility_id: str) -> list[dict]:
    with host.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM utility_requirements WHERE utility_id = ? ORDER BY sort_order, created_at, id", (utility_id,),
        ).fetchall()]
        controls = {}
        if any(row["shared_control"] for row in rows):
            try:
                controls = {row["control_id"]: json.loads(row["payload"] or "{}") for row in conn.execute("SELECT control_id, payload FROM coned_security_controls").fetchall()}
            except Exception:
                conn.rollback()   # The company-wide checklist has not been opened yet, so its table does not exist.
    for row in rows:
        row["status_label"] = STATUSES.get(row["status"], row["status"])
        row["applicability_label"] = APPLICABILITY.get(row["applicability"], row["applicability"])
        row["outstanding"] = bool(row["mandatory"]) and row["applicability"] != "not_applicable" and row["status"] != "approved"
        if row["shared_control"]:
            control = controls.get(row["shared_control"], {})
            row["company_control_status"] = host.security_checklist.STATUSES.get(control.get("status", "unreviewed"), "Not reviewed")
    return rows


def summary(rows: list[dict]) -> dict:
    """Where a utility's requirements stand. `complete` is derived: it cannot be set by hand."""
    counted = [row for row in rows if row["mandatory"] and row["applicability"] != "not_applicable"]
    return {
        "total": len(rows),
        "mandatory": len(counted),
        "accepted": sum(row["status"] == "approved" for row in counted),
        "outstanding": sum(row["status"] != "approved" for row in counted),
        "undetermined": sum(row["applicability"] == "undetermined" for row in rows),
        "by_status": {key: sum(row["status"] == key for row in rows) for key in STATUSES},
        "complete": bool(counted) and all(row["status"] == "approved" for row in counted) and not any(row["applicability"] == "undetermined" for row in rows),
    }


def summaries(host) -> dict:
    with host.get_db_connection() as conn:
        ids = [row["utility_id"] for row in conn.execute("SELECT DISTINCT utility_id FROM utility_requirements").fetchall()]
    return {utility_id: summary(for_utility(host, utility_id)) for utility_id in ids}


def connector_facts(host) -> list[dict]:
    """What our own records show about automatic connections: facts from the database, not claims.

    A connector being configured, or a utility being listed on the public site, is not evidence that
    customers' data is arriving. Successful imports are.
    """
    connectors = [
        ("Duke Energy sign-in helper", getattr(host, "DUKE_OAUTH_ACCESS_METHOD", "duke_oauth"), None),
        ("National Grid", host.national_grid.METHOD, host.national_grid.available),
        ("Xcel Energy", host.xcel.METHOD, host.xcel.available),
        ("Con Edison / Orange & Rockland", host.coned_oru.METHOD, None),
        ("Customer-supplied export link (any utility)", "customer_api_key", None),
    ]
    with host.get_db_connection() as conn:
        counts = {row["access_method"]: dict(row) for row in conn.execute(
            """SELECT access_method, COUNT(*) AS connections,
                      SUM(CASE WHEN last_sync_status = 'success' THEN 1 ELSE 0 END) AS succeeded,
                      SUM(CASE WHEN last_sync_status = 'failed' THEN 1 ELSE 0 END) AS failing,
                      MAX(last_sync_at) AS last_success
               FROM utility_connections GROUP BY access_method"""
        ).fetchall()}
    facts = []
    for name, method, available in connectors:
        row = counts.get(method, {})
        configured = None
        if available is not None:
            try:
                configured = bool(available())
            except Exception:
                configured = None
        facts.append({
            "name": name, "configured": configured, "connections": int(row.get("connections") or 0),
            "succeeded": int(row.get("succeeded") or 0), "failing": int(row.get("failing") or 0),
            "last_success": str(row.get("last_success") or ""),
        })
    return facts


def register_routes(app, host, require_staff) -> None:
    def authorized():
        staff = require_staff()
        if not isinstance(staff, dict):
            return staff
        if staff["role"] not in host.STAFF_ADMIN_ROLES or host.get_staff_commission_access(int(staff["id"])) is not None:
            abort(403)
        return staff

    def utility(utility_id: str) -> dict:
        with host.get_db_connection() as conn:
            row = conn.execute("SELECT * FROM utility_onboarding WHERE id = ?", (utility_id,)).fetchone()
        if row is None:
            abort(404)
        return dict(row)

    def render(record: dict, errors=(), draft=None, status=200):
        with host.get_db_connection() as conn:
            if seed_baseline(conn, record):      # A utility added to the list since the last start.
                conn.commit()
        rows = for_utility(host, record["id"])
        return render_template(
            "utility_requirements.html", page_title=f"{record['name']} requirements", utility=record, requirements=rows,
            summary=summary(rows), statuses=STATUSES, applicability=APPLICABILITY, errors=errors, draft=draft or {},
            text_limits=TEXT_LIMITS, report=False,
        ), status

    @app.get("/staff/utilities/<utility_id>/requirements")
    def utility_requirements_page(utility_id):
        staff = authorized()
        if not isinstance(staff, dict):
            return staff
        return render(utility(utility_id))

    @app.post("/staff/utilities/<utility_id>/requirements")
    def utility_requirement_add(utility_id):
        staff = authorized()
        if not isinstance(staff, dict):
            return staff
        record = utility(utility_id)
        values, errors = validate(request.form)
        if errors:
            return render(record, errors, {**values, "id": ""}, 400)
        requirement_id, stamp = f"{utility_id}:{uuid.uuid4()}", now()
        with host.get_db_connection() as conn:
            order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS next FROM utility_requirements WHERE utility_id = ?", (utility_id,)).fetchone()["next"]
            conn.execute(
                f"INSERT INTO utility_requirements (id, utility_id, {', '.join(FIELDS)}, sort_order, updated_at, created_at) VALUES ({', '.join(['?'] * (len(FIELDS) + 5))})",
                [requirement_id, utility_id, *[values[key] for key in FIELDS], int(order), stamp, stamp],
            )
            _add_history(conn, requirement_id, values, 1, f"Staff #{staff['id']}", stamp)
            conn.commit()
        host.record_audit_event(
            "utility.requirement_added", actor_type="staff", actor_id=int(staff["id"]), target_type="utility_requirement",
            target_id=requirement_id, metadata={"utility": utility_id, "status": values["status"]},
        )
        flash("Requirement added. Nothing was sent to the utility.")
        return redirect(url_for("utility_requirements_page", utility_id=utility_id) + f"#{requirement_id}")

    @app.post("/staff/utilities/<utility_id>/requirements/<path:requirement_id>")
    def utility_requirement_save(utility_id, requirement_id):
        staff = authorized()
        if not isinstance(staff, dict):
            return staff
        record = utility(utility_id)
        with host.get_db_connection() as conn:
            existing = conn.execute("SELECT * FROM utility_requirements WHERE id = ? AND utility_id = ?", (requirement_id, utility_id)).fetchone()
        if existing is None:
            abort(404)
        values, errors = validate(request.form)
        try:
            revision = int(request.form.get("revision", ""))
        except ValueError:
            revision = -1
        if revision != int(existing["revision"]):
            errors = ["This requirement changed while you were editing. Your entries are shown below; reload before saving them."]
            return render(record, errors, {**values, "id": requirement_id}, 409)
        if errors:
            return render(record, errors, {**values, "id": requirement_id}, 400)
        stamp = now()
        with host.get_db_connection() as conn:
            changed = conn.execute(
                f"UPDATE utility_requirements SET {', '.join(key + ' = ?' for key in FIELDS)}, revision = revision + 1, updated_at = ? WHERE id = ? AND utility_id = ? AND revision = ?",
                [*[values[key] for key in FIELDS], stamp, requirement_id, utility_id, revision],
            ).rowcount
            if changed != 1:
                conn.rollback()
                return render(record, ["Another edit was saved first. Reload before saving your entries."], {**values, "id": requirement_id}, 409)
            _add_history(conn, requirement_id, values, revision + 1, f"Staff #{staff['id']}", stamp)
            conn.commit()
        host.record_audit_event(
            "utility.requirement_updated", actor_type="staff", actor_id=int(staff["id"]), target_type="utility_requirement",
            target_id=requirement_id, metadata={"utility": utility_id, "status": values["status"], "revision": revision + 1},
        )
        flash("Requirement saved. Nothing was sent to the utility.")
        return redirect(url_for("utility_requirements_page", utility_id=utility_id) + f"#{requirement_id}")

    def everything() -> list[dict]:
        with host.get_db_connection() as conn:
            utilities = [dict(row) for row in conn.execute(
                "SELECT * FROM utility_onboarding WHERE id IN (SELECT DISTINCT utility_id FROM utility_requirements) ORDER BY LOWER(name)"
            ).fetchall()]
        for record in utilities:
            record["requirements"] = for_utility(host, record["id"])
            record["summary"] = summary(record["requirements"])
        return utilities

    @app.get("/staff/utilities/requirements/report")
    def utility_requirements_report():
        staff = authorized()
        if not isinstance(staff, dict):
            return staff
        response = app.make_response(render_template(
            "utility_requirements.html", page_title="Utility requirements report", report=True, utilities=everything(),
            connectors=connector_facts(host), provider_check=host.provider_status.mismatches(host), generated_at=now(),
            statuses=STATUSES, applicability=APPLICABILITY,
            onboarding_choices=host.utility_onboarding.CHOICES,
        ))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/staff/utilities/requirements/export.csv")
    def utility_requirements_export():
        staff = authorized()
        if not isinstance(staff, dict):
            return staff
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["Utility", "Requirement", "Mandatory", "Applies", "Status", "Still outstanding", "Owner", "Evidence", "Outstanding action",
                         "Source", "Source version", "Source date", "Reviewed on", "Company-wide control status", "Last changed", "Full text"])
        for record in everything():
            for row in record["requirements"]:
                writer.writerow([host.csv_safe(value) if hasattr(host, "csv_safe") else value for value in (
                    record["name"], row["title"], "Yes" if row["mandatory"] else "Optional", row["applicability_label"], row["status_label"],
                    "Yes" if row["outstanding"] else "No", row["owner"], row["evidence"], row["action"], row["source"], row["source_version"],
                    row["source_date"], row["reviewed_on"], row.get("company_control_status", ""), row["updated_at"], row["requirement"],
                )])
        host.record_audit_event("utility.requirements_exported", actor_type="staff", actor_id=int(staff["id"]), target_type="utility_requirements")
        response = app.make_response(buffer.getvalue())
        response.headers["Content-Type"] = "text/csv; charset=utf-8"
        response.headers["Content-Disposition"] = f"attachment; filename=utility-requirements-{date.today().isoformat()}.csv"
        response.headers["Cache-Control"] = "no-store"
        return response
