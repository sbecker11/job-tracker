"""CON-6: "the recruiter" for a lead is picked one way everywhere."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from job_tracker.pipeline.models import JobContact, JobLead, normalize_key
from job_tracker.pipeline.pending_workflow import _recruiter_contact
from job_tracker.pipeline.store import connect, recruiter_contacts, upsert_lead

ROOT = Path(__file__).resolve().parents[1]
KEY = normalize_key("Acme Health", "Senior Data Engineer")


@pytest.fixture()
def conn(tmp_path: Path):
    c = connect(tmp_path / "leads.db")
    upsert_lead(c, JobLead(company="Acme Health", title="Senior Data Engineer", source_message_id="s", source_label="email"))
    yield c
    c.close()


def _add(conn, name, email, role, last):
    conn.execute(
        "INSERT INTO job_contacts (job_key, name, email, role, first_contacted_at, last_contacted_at) "
        "VALUES (?, ?, ?, ?, '2026-10-01T00:00:00Z', ?)",
        (KEY, name, email, role, last),
    )


def test_role_recruiter_beats_more_recent_other_contact(conn):
    _add(conn, "Hiring Manager", "hm@acme.example", "hiring_manager", "2026-10-20T00:00:00Z")
    _add(conn, "Rita Recruiter", "rita@agency.example", "recruiter", "2026-10-02T00:00:00Z")
    assert [r["name"] for r in recruiter_contacts(conn, KEY)] == ["Rita Recruiter", "Hiring Manager"]


def test_most_recently_active_recruiter_wins(conn):
    _add(conn, "Old Contact", "old@agency.example", "recruiter", "2026-10-02T00:00:00Z")
    _add(conn, "New Contact", "new@agency.example", "recruiter", "2026-10-21T00:00:00Z")
    assert recruiter_contacts(conn, KEY)[0]["name"] == "New Contact"
    assert _recruiter_contact(conn, KEY)[1] == "new@agency.example"


def test_company_inbox_is_never_the_recruiter(conn):
    _add(conn, "Acme Careers", "careers@acme.example", "company", "2026-10-22T00:00:00Z")
    assert recruiter_contacts(conn, KEY) == []


def test_no_private_recruiter_order_left():
    """The old picks ordered by id or first_contacted_at; none may remain."""
    for rel in ("src/job_tracker/pipeline/pending_workflow.py", "scripts/render_pending_actions.py",
                "src/job_tracker/pipeline/find_mail.py"):
        text = (ROOT / rel).read_text()
        assert not re.search(r"FROM job_contacts[^\"]*?ORDER BY (?:id|first_contacted_at)", text, re.S), rel


@pytest.mark.parametrize(
    ("contact", "expected"),
    [
        ({"email": "jane.doe@agency.example"}, True),  # a person's own address
        ({"name": "Jane Doe"}, True),
        ({"name": "Jane Doe", "email": "jobs@agency.example"}, True),  # a named person at a shared mailbox
        ({"phone": "801-555-0100"}, True),
        # A LinkedIn thread with a name on it (intake files the address under linkedin_reply_to).
        ({"name": "Jane Doe", "email": "1a2b3c4d-0000-4000-8000-123456789abc@reply.linkedin.com"}, True),
        # Nobody to answer (CON-7): a footer's role mailbox, a job board, a scheduler, a no-reply sender.
        ({"email": "accommodations@bigco.example"}, False),
        ({"email": "jobs@board.example"}, False),
        ({"email": "schedule@interview.bigco.example"}, False),
        ({"email": "no-reply@ats.example"}, False),
    ],
)
def test_a_lead_has_a_recruiter_only_when_there_is_someone_to_answer(conn, contact, expected):
    from job_tracker.pipeline.pending_workflow import _has_human_recruiter_on_file
    from job_tracker.pipeline.store import add_job_contact

    upsert_lead(conn, JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="linkedin_message"))
    key = normalize_key("Acme", "Engineer")
    add_job_contact(conn, JobContact(job_key=key, role="recruiter", **contact))
    assert _has_human_recruiter_on_file(conn, key) is expected


def test_an_address_in_the_body_is_the_contact_only_when_it_is_a_persons():
    from job_tracker.pipeline.store import contact_addresses_from_inbound

    footer = contact_addresses_from_inbound(
        from_address="pat.lee@bigco.example", signature_email="accommodations@bigco.example"
    )
    assert footer == ("pat.lee@bigco.example", "")
    signed = contact_addresses_from_inbound(from_address="jobs@board.example", signature_email="pat.lee@bigco.example")
    assert signed == ("pat.lee@bigco.example", "")
