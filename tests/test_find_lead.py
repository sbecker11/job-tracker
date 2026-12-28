"""Tests for pipeline.find_lead — the Pending Actions "Find lead" box."""

from __future__ import annotations

from pathlib import Path

import pytest

from job_tracker.pipeline.find_lead import MAX_RESULTS, find_leads
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead
from job_tracker.pipeline.store import (
    add_job_contact,
    add_job_conversation,
    advance_status,
    connect,
    mark_duplicate,
    upsert_lead,
)


def _lead(conn, company: str, title: str, mid: str) -> str:
    lead = JobLead(company=company, title=title, source_message_id=mid, source_label="single-jd")
    upsert_lead(conn, lead)
    return lead.normalized_key


@pytest.fixture()
def conn(tmp_path: Path):
    c = connect(tmp_path / "leads.db")
    yield c
    c.close()


def test_short_query_asks_for_more(conn):
    assert find_leads(conn, " a ") == {"query": "a", "leads": [], "error": "Type at least 2 characters."}


def test_every_word_must_match_company_title_or_recruiter(conn):
    adobe = _lead(conn, "Adobe", "Forward Deployed Engineer", "m1")
    _lead(conn, "Adobe", "Data Architect", "m2")
    _lead(conn, "Fidelity", "Full Stack Engineer", "m3")
    add_job_contact(conn, JobContact(job_key=adobe, name="Palash Agarwal", email="palash@example.com"))

    assert [l["title"] for l in find_leads(conn, "adobe FORWARD")["leads"]] == ["Forward Deployed Engineer"]
    assert sorted(l["title"] for l in find_leads(conn, "adobe")["leads"]) == [
        "Data Architect",
        "Forward Deployed Engineer",
    ]
    by_contact = find_leads(conn, "palash")
    assert [(l["company"], l["recruiter"]) for l in by_contact["leads"]] == [("Adobe", "Palash Agarwal")]
    assert find_leads(conn, "palash@example")["total"] == 1
    assert find_leads(conn, "nobody here") == {"query": "nobody here", "leads": [], "total": 0, "error": ""}


def test_summary_tells_the_lead_history_and_messages(conn):
    key = _lead(conn, "Adobe", "Forward Deployed Engineer", "m1")
    advance_status(conn, key, "applied", when="2026-11-10T12:00:00+00:00")
    advance_status(conn, key, "interviewing", when="2026-11-11T12:00:00+00:00")
    add_job_conversation(
        conn,
        JobConversation(job_key=key, direction="inbound", channel="email", occurred_at="2026-11-04T10:00:00+00:00"),
    )
    add_job_conversation(
        conn,
        JobConversation(job_key=key, direction="outbound", channel="linkedin", occurred_at="2026-12-28T19:00:00+00:00"),
    )
    add_job_conversation(
        conn, JobConversation(job_key=key, direction="other", summary="note", occurred_at="2026-12-28T20:00:00+00:00")
    )

    lead = find_leads(conn, "adobe")["leads"][0]
    assert lead["status"] == "interviewing"
    summary = lead["summary"]
    assert any(line.endswith(" Found") for line in summary)
    assert summary.index("2026-11-10 Applied") < summary.index("2026-11-11 Interviewing")
    assert "2026-11-10 Applied" in summary
    assert "2026-11-11 Interviewing" in summary
    assert "2 messages: 1 from them, 1 from you" in summary
    assert "Your last message: 2026-12-28 (linkedin)" in summary
    assert "Their last message: 2026-11-04 (email)" in summary
    assert "Waiting on them since 2026-12-28" in summary


def test_closes_are_worded_as_closes(conn):
    keep = _lead(conn, "Taxbit", "Agentic AI Engineer", "m1")
    dup = _lead(conn, "Taxbit", "AI Engineer", "m2")
    declined = _lead(conn, "Mastech", "Software Engineer", "m3")
    mark_duplicate(conn, dup, duplicate_of_key=keep)
    advance_status(conn, declined, "skipped")
    conn.execute("UPDATE job_leads SET decline_reason='no_travel' WHERE normalized_key=?", (declined,))
    add_job_conversation(conn, JobConversation(job_key=declined, direction="inbound"))
    conn.commit()

    summaries = {l["normalized_key"]: l["summary"] for l in find_leads(conn, "engineer")["leads"]}
    assert any(s.endswith("Closed as a duplicate") for s in summaries[dup])
    assert any(s.endswith("Declined (no travel)") for s in summaries[declined])
    assert "1 message: 1 from them, 0 from you" in summaries[declined]
    assert not any("Closed" in s or "Declined" in s for s in summaries[keep])


def test_most_recently_active_first_and_capped(conn):
    for n in range(MAX_RESULTS + 3):
        key = _lead(conn, f"Acme {n:02d}", "Engineer", f"m{n}")
        advance_status(conn, key, "applied", when=f"2030-01-{n + 1:02d}T00:00:00+00:00")
    result = find_leads(conn, "acme")
    assert result["total"] == MAX_RESULTS + 3
    assert len(result["leads"]) == MAX_RESULTS
    assert result["leads"][0]["company"] == f"Acme {MAX_RESULTS + 2:02d}"
