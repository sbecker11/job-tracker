"""beBee job-alert digests (2026-12-28): never parked or promoted as one lead
(MAT-9), and a history or a lead's JD shows only the lead's own job (ING-1e)."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from job_tracker.pipeline.models import JobConversation, JobLead, UnmatchedMessage
from job_tracker.pipeline.qualifying_reply import (
    is_digest_row,
    promote_heuristic_unmatched,
    promote_unmatched_row,
)
from job_tracker.pipeline.self_forward import (
    _is_posting_link,
    alert_listing,
    alert_listing_text,
    is_alert_body,
)
from job_tracker.pipeline.store import (
    add_job_conversation,
    connect,
    get_unmatched_message,
    is_job_alert_digest,
    list_unmatched_messages,
    record_unmatched_message,
    upsert_lead,
)
from job_tracker.pipeline.unmatched_llm_promote import promote_unmatched_with_llm
from job_tracker.email.models import ExtractedRole

BEBEE = "noreply@notification.bebee.com"


def _wrap(url: str) -> str:
    token = base64.urlsafe_b64encode(json.dumps({"url": url + "?utm_source=bebee"}).encode()).decode().rstrip("=")
    return f"https://bebee.com/api/t/c/{token}"


PREVEIL = "https://bebee.com/us/jobs/staff-software-engineer-preveil-united-states--fj-2538771946"
TORENTIFY = "https://bebee.com/us/jobs/software-engineer-torentify-united-states--fj-2538672076"
SUPERWORQ = "https://bebee.com/us/jobs/python-software-engineer-superworq-united-states--fj-2538610720"

# The layout of a stored "30 jobs matched to you" body: a "Best match" card,
# then one card per job with the company's initial glued to the title.
DIGEST = "\n".join(
    [
        "30 jobs matched to you",
        f"beBee {_wrap('https://bebee.com/')}",
        "Hi Shawn,",
        "★ Best matchPosted 10 h ago",
        "Torentify",
        "Software Engineer,",
        "United States",
        "",
        "55% match with your profile",
        f"View role {_wrap(TORENTIFY)}",
        "30",
        "New today",
        "SPython Software Engineer55%",
        "Superworq · United States",
        f" {_wrap(SUPERWORQ)}",
        "PStaff Software Engineer55%",
        "PreVeil · United States · $180,000 - $220,000 a year",
        f" {_wrap(PREVEIL)}",
    ]
)

# "20 new roles on your alert": the company link wraps the company's name.
ROLES = "\n".join(
    [
        "20 new roles on your “Software Engineer” alert",
        "beBee",
        "S",
        "Software Engineer",
        f" <{_wrap('https://bebee.com/company/sound')}>Sound Decisions Inc · Salt Lake City",
        f" <{_wrap('https://bebee.com/company/sound')}>\tView role <{_wrap('https://bebee.com/us/jobs/software-engineer-sound-decisions-inc-salt-lake-city--x1')}>",
        "Software Engineer",
        f"Teiko · Salt Lake City\tView role <{_wrap('https://bebee.com/us/jobs/software-engineer-teiko-salt-lake-city--x2')}>",
    ]
)


@pytest.mark.parametrize(
    "sender, subject, expected",
    [
        (BEBEE, "30 jobs matched to you", True),
        (BEBEE, "Software Engineer in Orem · Epic", True),  # alert-only sender
        (BEBEE, "Shawn, You're now Premium! See what you can do - BeBee", True),
        # Jobcase's company blast: a template, not a recruiter (2026-12-30).
        ("email@umail.jobcase.com", "Shawn, Adobe has open roles that may interest you", True),
        ("noreply@example.com", "20 new roles on your “Software Engineer” alert", True),
        ("noreply@example.com", "Shawn, a new role just matched your “Data Engineer” alert", True),
        ("noreply@example.com", "Shawn, there's a role that matches 100 %", True),
        # A recruiter's own words are not digest wording.
        ("jobs@agency.example", "I have a role that matches your background", False),
        # A person can always be answered.
        ("jane.doe@example.com", "30 jobs matched to you", False),
    ],
)
def test_bebee_mail_is_a_job_alert_digest(sender, subject, expected):
    assert is_job_alert_digest(sender, subject, "") is expected


def test_a_bebee_digest_is_not_parked(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    record_unmatched_message(
        conn, UnmatchedMessage(message_id="b1", from_address=BEBEE, subject="30 jobs matched to you", body_text=DIGEST)
    )
    assert get_unmatched_message(conn, "b1") is None


def _park_old_digest(conn, message_id: str = "old1") -> None:
    """A digest parked before MAT-9 knew beBee's wording."""
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, direction, from_address, subject, body_text, detected_at) "
        "VALUES (?, 'inbound', ?, '30 jobs matched to you', ?, '2026-12-28T02:38:45+00:00')",
        (message_id, BEBEE, DIGEST),
    )
    conn.commit()


def test_a_parked_digest_is_never_promoted(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _park_old_digest(conn)
    row = list_unmatched_messages(conn)[0]
    assert is_digest_row(row)
    assert promote_heuristic_unmatched(conn) == []

    class _NoCalls:
        messages = None

    assert promote_unmatched_with_llm(conn, client=_NoCalls()) == []


def test_a_role_promoted_from_a_digest_never_gets_the_digest_as_its_jd(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _park_old_digest(conn)
    row = list_unmatched_messages(conn)[0]
    role = ExtractedRole(company="PreVeil", title="Staff Software Engineer", source="llm", confidence=0.9)
    key = promote_unmatched_row(conn, row, role)
    lead = conn.execute("SELECT jd_text, jd_resolved FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert lead["jd_text"] == "" and not lead["jd_resolved"]


def test_alert_listing_reads_each_card_layout():
    preveil = alert_listing(DIGEST, company="PreVeil", title="Staff Software Engineer")
    assert preveil == {
        "title": "Staff Software Engineer",
        "company": "PreVeil",
        "location": "United States",
        "pay": "$180,000 - $220,000 a year",
        "link": PREVEIL,
        "listed": 3,
    }
    best = alert_listing(DIGEST, company="Torentify", title="Software Engineer")
    assert (best["company"], best["location"], best["link"]) == ("Torentify", "United States", TORENTIFY)
    sound = alert_listing(ROLES, company="Sound Decisions Inc", title="Software Engineer")
    assert sound["company"] == "Sound Decisions Inc" and sound["location"] == "Salt Lake City"
    assert sound["link"].endswith("--x1")


def test_alert_listing_text_and_misses():
    text = alert_listing_text(DIGEST, company="PreVeil", title="Staff Software Engineer")
    assert text.splitlines()[0] == "Title: Staff Software Engineer"
    assert f"Link: {PREVEIL}" in text and "One of 3 jobs" in text
    assert "Superworq" not in text
    assert alert_listing_text(DIGEST, company="Acme", title="Staff Software Engineer") is None
    assert alert_listing(DIGEST, company="", title="x") is None
    # A one-job alert does not say it was one of many.
    one = f"Data Engineer\nAcme · Lehi\tView role <{_wrap('https://bebee.com/us/jobs/data-engineer-acme-lehi--z9')}>"
    assert "One of" not in alert_listing_text(one, company="Acme", title="Data Engineer")


def test_is_alert_body_and_posting_links():
    assert is_alert_body("30 jobs matched to you", "")
    assert is_alert_body("Software Engineer in Orem · Epic", f"x {_wrap(PREVEIL)}")
    assert not is_alert_body("Checking in", "Hi Shawn, are you free?")
    assert _is_posting_link(PREVEIL)
    assert _is_posting_link("https://www.indeed.com/viewjob")
    assert _is_posting_link("https://www.linkedin.com/jobs/view/123/")
    assert not _is_posting_link("https://bebee.com/us/jobs?q=x")
    assert not _is_posting_link("https://bebee.com/")


def test_history_of_a_digest_lead_shows_only_its_job_with_a_short_link(tmp_path: Path):
    from job_tracker.cli.export_communications import export_job_history

    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    lead = JobLead(company="PreVeil", title="Staff Software Engineer", source_message_id="m1", source_label="link-only-digest")
    upsert_lead(conn, lead)
    add_job_conversation(
        conn,
        JobConversation(job_key=lead.normalized_key, direction="inbound", summary="30 jobs matched to you", body_text=DIGEST),
    )
    # A single-job alert keeps its text, with the tracking wrapper shortened.
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key, direction="inbound", summary="Note",
            body_text=f"Hi Shawn, see {_wrap('https://bebee.com/us/jobs/other-role--q1')} for details",
        ),
    )
    conn.close()
    result = export_job_history(
        company="PreVeil", title="Staff Software Engineer", job_key=lead.normalized_key,
        db_path=db_path, output_root=tmp_path / "out",
    )
    text = Path(result["path"]).read_text(encoding="utf-8")
    assert f"Link: {PREVEIL}" in text
    assert "Superworq" not in text and "/api/t/c/" not in text
    assert "see https://bebee.com/us/jobs/other-role--q1 for details" in text
    log = Path(result["log_path"]).read_text(encoding="utf-8")
    assert "tracking_url: https://bebee.com/api/t/c/" in log
