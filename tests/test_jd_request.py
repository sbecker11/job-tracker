"""Request-JD drafts on JD-unresolved Pending Actions cards (2026-12-18)."""

from __future__ import annotations

from job_tracker.pipeline.models import JobContact, JobConversation, JobLead
from job_tracker.pipeline.pending_workflow import build_decide_apply_stage, draft_jd_request
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, upsert_lead


def _lead(conn, *, company="ALKU", title="Software Developer") -> str:
    lead = JobLead(
        company=company, title=title, source_message_id="m1", source_label="self-forward",
        jd_resolved=False, jd_source="digest_snippet", jd_text="short", match_pct=0.0,
        matched_skills=[], verdict="REVIEW NEEDED", rationale=["no JD"], status="new",
    )
    upsert_lead(conn, lead)
    return lead.normalized_key


def _bucket(conn, key: str) -> dict:
    stage = build_decide_apply_stage(
        ready_to_apply=[], needs_decision=[], needs_decision_forced=[], awaiting_llm_review=[],
        jd_unresolved=[{"normalizedKey": key, "company": "ALKU", "title": "Software Developer"}],
        exclude_keys=set(), conn=conn,
    )
    (row,) = stage["jdUnresolved"]
    return row


def test_draft_asks_for_the_full_jd_by_name():
    text = draft_jd_request(recruiter_name="Molly Tyle", company="ALKU", title="Software Developer")
    assert text.startswith("Hi Molly,")
    assert "Software Developer role at ALKU" in text
    assert "full job description" in text


def test_recruiter_waiting_gets_a_request_jd_draft(tmp_path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn)
    cid = add_job_contact(conn, JobContact(job_key=key, name="Molly Tyle", email="mtyle@alku.com"))
    add_job_conversation(conn, JobConversation(job_key=key, contact_id=cid, message_id="in-1", direction="inbound"))
    row = _bucket(conn, key)
    assert row["recruiterName"] == "Molly Tyle"
    assert row["draftReply"].startswith("Hi Molly,")
    assert "Ask Molly for the full JD" in row["nextAction"]


def test_after_shawn_asked_it_waits_instead_of_offering_again(tmp_path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn)
    cid = add_job_contact(conn, JobContact(job_key=key, name="Molly Tyle", email="mtyle@alku.com"))
    add_job_conversation(conn, JobConversation(job_key=key, contact_id=cid, message_id="in-1", direction="inbound",
                                               occurred_at="2026-12-17T10:00:00+00:00"))
    add_job_conversation(conn, JobConversation(job_key=key, contact_id=cid, message_id="out-1", direction="outbound",
                                               occurred_at="2026-12-18T10:00:00+00:00"))
    row = _bucket(conn, key)
    assert "draftReply" not in row
    assert "waiting for Molly to send the full JD" in row["nextAction"]


def test_no_person_to_ask_means_no_draft(tmp_path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn)
    row = _bucket(conn, key)
    assert "draftReply" not in row
    assert row["nextAction"] == "YOUR ACTION: Recover the full JD before scoring/deciding."
