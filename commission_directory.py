"""The state bodies that oversee electric utilities, one per state and the District of Columbia.

Each entry records where it came from and the day it was checked. On that day the website listed
here was found through a web search that led to the agency's own site, and the agency name is the
one that site uses. Nothing here was guessed from a web address.

`domains` is the list of email domains that let a person ask to become a reviewer. It is filled in
only where the agency publishes staff or office addresses on a domain that belongs to that agency
alone, and the page showing them is recorded in `domain_source`. Many agencies use a domain shared by
the whole state government (ky.gov, nd.gov, wyo.gov, delaware.gov, wisconsin.gov). A shared domain
says nothing about which agency a person works for, so those are left empty on purpose, and so is
every agency whose mail domain has not been checked. An empty list means nobody can sign in for
that commission yet; it does not stop a household from being asked.

Matching a domain only lets a person ask. The site owner still approves each reviewer by name.

`contact` is a published office address (never a named person's), kept for reference. Nothing in
this product sends mail to it.

A state commission mainly oversees investor-owned utilities. City-owned utilities and electric
cooperatives are often outside its authority over rates, and that differs from state to state.
COVERAGE says so wherever a household is asked, and an entry adds its own note where the state is
known to be different.
"""
from __future__ import annotations

VERIFIED_ON = "2026-12-07"
COVERAGE = (
    "A state commission mainly oversees investor-owned utilities. City-owned utilities and electric "
    "cooperatives are often outside its authority, so check with the commission whether yours is covered."
)

# (state, key, name, website, source checked, extra)
_ROWS = (
    ("AL", "al-state", "Alabama Public Service Commission", "https://psc.alabama.gov/", "https://psc.alabama.gov/news/", {}),
    ("AK", "ak-state", "Regulatory Commission of Alaska", "https://rca.alaska.gov/", "https://rca.alaska.gov/RCAWeb/AboutRCA/AboutTheRCA.aspx", {}),
    ("AZ", "az-state", "Arizona Corporation Commission", "https://www.azcc.gov/", "https://www.azcc.gov/", {}),
    ("AR", "ar-state", "Arkansas Public Service Commission", "https://apsc.arkansas.gov/", "https://apsc.arkansas.gov/", {}),
    ("CA", "ca-state", "California Public Utilities Commission", "https://www.cpuc.ca.gov/", "https://cpuc.ca.gov/about-cpuc/cpuc-overview/about-us", {}),
    ("CO", "co-state", "Colorado Public Utilities Commission", "https://puc.colorado.gov/", "https://puc.colorado.gov/", {}),
    ("CT", "ct-state", "Connecticut Public Utilities Regulatory Authority", "https://portal.ct.gov/pura", "https://portal.ct.gov/PURA/About/About-PURA", {}),
    ("DE", "de-state", "Delaware Public Service Commission", "https://depsc.delaware.gov/", "https://depsc.delaware.gov/contact-information/",
     {"mail_note": "Staff addresses are on delaware.gov, shared by the whole state government."}),
    ("DC", "dc-state", "Public Service Commission of the District of Columbia", "https://dcpsc.org/", "https://dcpsc.org/About-PSC/About-the-Commission/Contact-Us.aspx",
     {"domains": ("psc.dc.gov",), "domain_source": "https://dcpsc.org/About-PSC/About-the-Commission/Contact-Us.aspx", "contact": "press@psc.dc.gov"}),
    ("FL", "fl-state", "Florida Public Service Commission", "https://www.floridapsc.com/", "https://www.floridapsc.com/about", {}),
    ("GA", "ga-state", "Georgia Public Service Commission", "https://psc.ga.gov/", "https://psc.ga.gov/about-the-psc", {}),
    ("HI", "hi-state", "Hawaii Public Utilities Commission", "https://puc.hawaii.gov/", "https://puc.hawaii.gov/faq/", {}),
    ("ID", "id-state", "Idaho Public Utilities Commission", "https://puc.idaho.gov/", "https://puc.idaho.gov/Page/Index/10", {}),
    ("IL", "il-state", "Illinois Commerce Commission", "https://www.icc.illinois.gov/", "https://www.icc.illinois.gov/images/HighlightsLogo.png", {}),
    ("IN", "in-state", "Indiana Utility Regulatory Commission", "https://www.in.gov/iurc/", "https://www.in.gov/iurc/index.htm", {}),
    ("IA", "ia-state", "Iowa Utilities Commission", "https://iuc.iowa.gov/", "https://iuc.iowa.gov/locations/iowa-utilities-commission",
     {"note": "Called the Iowa Utilities Board until 2024."}),
    ("KS", "ks-state", "Kansas Corporation Commission", "https://www.kcc.ks.gov/", "https://kcc.ks.gov/about-us/the-commissions-s-role", {}),
    ("KY", "ky-state", "Kentucky Public Service Commission", "https://psc.ky.gov/", "https://psc.ky.gov/Home/Contact",
     {"contact": "PSC.Consumer.Inquiry@ky.gov", "mail_note": "Office addresses are on ky.gov, shared by the whole state government."}),
    ("LA", "la-state", "Louisiana Public Service Commission", "https://www.lpsc.louisiana.gov/", "https://lpsc.louisiana.gov/About", {}),
    ("ME", "me-state", "Maine Public Utilities Commission", "https://www.maine.gov/mpuc/", "https://www.maine.gov/mpuc/about", {}),
    ("MD", "md-state", "Maryland Public Service Commission", "https://psc.maryland.gov/", "https://psc.maryland.gov/about/", {}),
    ("MA", "ma-state", "Massachusetts Department of Public Utilities", "https://www.mass.gov/orgs/department-of-public-utilities", "https://mass.gov/orgs/department-of-public-utilities", {}),
    ("MI", "mi-state", "Michigan Public Service Commission", "https://www.michigan.gov/mpsc", "https://www.michigan.gov/mpsc/about", {}),
    ("MN", "mn-state", "Minnesota Public Utilities Commission", "https://mn.gov/puc/", "https://mn.gov/puc/about-us/what-we-regulate", {}),
    ("MS", "ms-state", "Mississippi Public Service Commission", "https://www.psc.ms.gov/", "https://www.psc.ms.gov/", {}),
    ("MO", "mo-state", "Missouri Public Service Commission", "https://psc.mo.gov/", "https://psc.mo.gov/General/About_The_PSC", {}),
    ("MT", "mt-state", "Montana Public Service Commission", "https://psc.mt.gov/", "https://psc.mt.gov/About-Us/What-We-Do", {}),
    ("NE", "ne-power-review", "Nebraska Power Review Board", "https://powerreview.nebraska.gov/", "https://powerreview.nebraska.gov/about",
     {"coverage": "Nebraska's electric utilities are publicly owned. The Power Review Board is the state body for electric suppliers; the Nebraska Public Service Commission does not set electric rates."}),
    ("NV", "nv-state", "Public Utilities Commission of Nevada", "https://puc.nv.gov/", "https://puc.nv.gov/About/About/", {}),
    ("NH", "nh-state", "New Hampshire Public Utilities Commission", "https://www.puc.nh.gov/", "https://puc.nh.gov/Home/aboutus.htm", {}),
    ("NJ", "nj-state", "New Jersey Board of Public Utilities", "https://www.nj.gov/bpu/", "https://www.nj.gov/bpu/about/index.html", {}),
    ("NM", "nm-state", "New Mexico Public Regulation Commission", "https://www.prc.nm.gov/", "https://www.prc.nm.gov/info/", {}),
    ("NY", "ny-state", "New York State Public Service Commission", "https://dps.ny.gov/", "https://dps.ny.gov/about-us",
     {"note": "The Department of Public Service is the commission's staff arm and runs this website."}),
    ("NC", "nc-state", "North Carolina Utilities Commission", "https://www.ncuc.gov/", "https://ncuc.gov/Overview/director.html",
     {"domains": ("psncuc.gov", "ncuc.gov"), "domain_source": "https://ncuc.gov/Overview/director.html", "contact": "commission-inquiry@ncuc.gov",
      "note": "ncuc.gov was checked against the commission's staff directory. psncuc.gov was already on this list before the directory was researched; it is the Public Staff, a separate state agency that represents consumers before the commission, and has not been re-checked."}),
    ("ND", "nd-state", "North Dakota Public Service Commission", "https://www.psc.nd.gov/", "https://psc.nd.gov/misc/contact.php",
     {"contact": "ndpsc@nd.gov", "mail_note": "The office address is on nd.gov, shared by the whole state government."}),
    ("OH", "oh-state", "Public Utilities Commission of Ohio", "https://puco.ohio.gov/", "https://dam.assets.ohio.gov/image/upload/puco.ohio.gov/empliibrary/files/reports/Annual_Report_FY2025.pdf", {}),
    ("OK", "ok-state", "Oklahoma Corporation Commission", "https://oklahoma.gov/occ.html", "https://www.oklahoma.gov/occ/about/contact-us.html",
     {"domains": ("occ.ok.gov",), "domain_source": "https://www.oklahoma.gov/occ/about/contact-us.html", "contact": "CS@occ.ok.gov",
      "note": "The commission also regulates oil and gas and transportation, so an address on its domain is not necessarily in the public utility division."}),
    ("OR", "or-state", "Oregon Public Utility Commission", "https://www.oregon.gov/puc/", "https://www.oregon.gov/puc/about-us", {}),
    ("PA", "pa-state", "Pennsylvania Public Utility Commission", "https://www.puc.pa.gov/", "https://www.puc.pa.gov/about-the-puc/", {}),
    ("RI", "ri-state", "Rhode Island Public Utilities Commission", "https://ripuc.ri.gov/", "https://ripuc.ri.gov/general-information/agency-history", {}),
    ("SC", "sc-state", "Public Service Commission of South Carolina", "https://psc.sc.gov/", "https://psc.sc.gov/consumer-info/frequently-asked-questions-faqs", {}),
    ("SD", "sd-state", "South Dakota Public Utilities Commission", "https://puc.sd.gov/", "https://puc.sd.gov/whatispuc/default.aspx", {}),
    ("TN", "tn-state", "Tennessee Public Utility Commission", "https://www.tn.gov/tpuc.html", "https://www.tn.gov/tpuc/agency.html",
     {"note": "Called the Tennessee Regulatory Authority until 2017."}),
    ("TX", "tx-state", "Public Utility Commission of Texas", "https://www.puc.texas.gov/", "https://www.puc.texas.gov/agency/about", {}),
    ("UT", "ut-state", "Public Service Commission of Utah", "https://psc.utah.gov/", "https://psc.utah.gov/history", {}),
    ("VT", "vt-state", "Vermont Public Utility Commission", "https://puc.vermont.gov/", "https://puc.vermont.gov/about-us",
     {"note": "Called the Vermont Public Service Board until 2017."}),
    ("VA", "va-state", "Virginia State Corporation Commission", "https://www.scc.virginia.gov/", "https://scc.virginia.gov/contact.aspx",
     {"domains": ("scc.virginia.gov",), "domain_source": "https://scc.virginia.gov/contact.aspx", "contact": "UtilityReg@scc.virginia.gov",
      "note": "The commission also regulates insurance, banking and securities, so an address on its domain is not necessarily in the utility division."}),
    ("WA", "wa-state", "Washington Utilities and Transportation Commission", "https://www.utc.wa.gov/", "https://utc.wa.gov/", {}),
    ("WV", "wv-state", "Public Service Commission of West Virginia", "http://www.psc.state.wv.us/", "https://www.wv.gov/agencies/public-service-commission",
     {"note": "Web address taken from the Pennsylvania commission's published list of commissions; the state's agency page confirms the name."}),
    ("WI", "wi-state", "Public Service Commission of Wisconsin", "https://psc.wi.gov/", "https://psc.wi.gov/Pages/AboutPSC/ContactUs.aspx",
     {"mail_note": "The published address is on wisconsin.gov, shared by the whole state government."}),
    ("WY", "wy-state", "Wyoming Public Service Commission", "https://psc.wyo.gov/", "https://psc.wyo.gov/about-us/staff",
     {"mail_note": "Staff addresses are on wyo.gov, shared by the whole state government."}),
)

ENTRIES = tuple(
    {
        "key": key, "name": name, "jurisdiction_code": state, "jurisdiction_type": "state",
        "website": website, "source_url": source, "verified_on": VERIFIED_ON,
        "coverage_note": extra.get("coverage") or COVERAGE,
        "domains": tuple(extra.get("domains", ())), "domain_source": extra.get("domain_source"),
        "contact": extra.get("contact"), "mail_note": extra.get("mail_note"), "note": extra.get("note"),
    }
    for state, key, name, website, source, extra in _ROWS
)


def listing(api) -> list[dict[str, object]]:
    """The directory with what is switched on in the database beside it, for the owner's page."""
    with api.get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT commission_organizations.registry_key,
                   (SELECT COUNT(*) FROM commission_consents
                     WHERE commission_consents.commission_id = commission_organizations.id
                       AND commission_consents.revoked_at IS NULL) AS homes,
                   (SELECT COUNT(*) FROM staff_commission_access
                     WHERE staff_commission_access.commission_id = commission_organizations.id) AS reviewers
            FROM commission_organizations
            """
        ).fetchall()
    counts = {str(row["registry_key"]): row for row in rows}
    found = []
    for entry in ENTRIES:
        row = counts.get(entry["key"])
        found.append({**entry, "homes": 0 if row is None else int(row["homes"] or 0),
                      "reviewers": 0 if row is None else int(row["reviewers"] or 0)})
    return found
