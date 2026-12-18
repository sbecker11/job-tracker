"""Specific "Follow up — …" drafts in the Manage panel (2026-12-18)."""

from __future__ import annotations

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.pending_workflow import draft_terms_request, followup_options, missing_terms
from job_tracker.pipeline.store import connect, upsert_lead

FULL_JD = (
    "We need a Senior Java Developer to build Spring Boot services for our claims platform. "
    "Remote, 12 month contract, $70/hr W2, start ASAP. " + "Responsibilities include APIs and testing. " * 12
)
NO_TERMS_JD = "We need a Senior Java Developer to build Spring Boot services. " + "You will write APIs and tests. " * 15


def _lead(conn, *, jd: str, resolved: bool) -> dict:
    lead = JobLead(
        company="Acme", title="Java Developer", source_message_id="m1", source_label="email",
        jd_resolved=resolved, jd_source="email", jd_text=jd, match_pct=70.0, matched_skills=[],
        verdict="pursue", rationale=["x"], status="new",
    )
    upsert_lead(conn, lead)
    return {"normalizedKey": lead.normalized_key, "company": "Acme", "title": "Java Developer", "recruiterName": "Pat Lee"}


def test_missing_terms_names_only_what_is_absent():
    assert missing_terms(FULL_JD) == []
    assert missing_terms(NO_TERMS_JD) == [
        "the W2 hourly rate range",
        "the contract length, and whether it could extend",
        "whether it's remote, hybrid or onsite",
        "the expected start date",
    ]
    assert missing_terms("Hybrid in Lehi. " + NO_TERMS_JD) == [
        "the W2 hourly rate range",
        "the contract length, and whether it could extend",
        "the expected start date",
    ]


def test_terms_draft_asks_for_each_missing_term():
    text = draft_terms_request(
        missing=["the W2 hourly rate range", "the expected start date"],
        recruiter_name="Pat Lee", company="Acme", title="Java Developer",
    )
    assert text.startswith("Hi Pat,")
    assert "could you confirm the W2 hourly rate range and the expected start date?" in text


def test_no_jd_offers_request_jd(tmp_path):
    conn = connect(tmp_path / "leads.db")
    item = _lead(conn, jd="Java Developer, ping me.", resolved=False)
    assert [o["kind"] for o in followup_options(conn, item)] == ["request_jd"]


def test_jd_missing_terms_offers_clarify_terms(tmp_path):
    conn = connect(tmp_path / "leads.db")
    item = _lead(conn, jd=NO_TERMS_JD, resolved=True)
    (opt,) = followup_options(conn, item)
    assert (opt["kind"], opt["label"]) == ("clarify_terms", "clarify terms")
    assert "W2 hourly rate range" in opt["text"]


def test_complete_jd_with_a_ready_package_offers_send_resume_only(tmp_path):
    conn = connect(tmp_path / "leads.db")
    item = {**_lead(conn, jd=FULL_JD, resolved=True), "packageReady": True}
    assert [o["kind"] for o in followup_options(conn, item)] == ["send_resume"]


def test_card_without_a_lead_key_gets_nothing(tmp_path):
    conn = connect(tmp_path / "leads.db")
    assert followup_options(conn, {"company": "Acme"}) == []
