"""Qualifying LinkedIn reply drafts + heuristic Position/company promotion."""

from __future__ import annotations

from pathlib import Path

import pytest

from job_tracker.pipeline.llm_apply import _safe_filename
from job_tracker.pipeline.models import JobLead, UnmatchedMessage
from job_tracker.pipeline.qualifying_reply import (
    COMPANY_TBD_PLACEHOLDER,
    detect_pitch_gaps,
    draft_qualifying_reply,
    extract_role_heuristic,
    extract_soft_theme_role,
    promote_heuristic_unmatched,
    relabel_endclient_tbd_via_leads,
)
from job_tracker.pipeline.store import (
    connect,
    list_unmatched_messages,
    record_unmatched_message,
    upsert_lead,
)

MADHVENDRA = """
Exciting opportunity in software and data engineering

      Madhvendra Kumar
        Reply
        https://www.linkedin.com/messaging/thread/2-ZDMxMTM2MDUtOTQ2My00M2Q0LWEzZTUtNDNlZDY1YTUwYjNlXzEwMA==/

Hi,

Position: LLM Data Engineer
Type: Contract (Long term)
Location: Remote

Context
: We are looking for a Generalist Data Engineer for one of our clients building a healthcare-focused AI benchmark.

Required Skills
	• Data engineering: Production-grade pipeline code
	• AWS data stack: S3, AWS Glue, Spark on EMR, Athena

Best regards,
Madhvendra Kumar
Sr. Technical Recruiter
KPG99,INC
  madhvendra@kpgtech.com   Direct: 6098300389
"""

EVAN = """
AI Engineer Job Opportunity

      Evan T.
        Reply
        https://www.linkedin.com/messaging/thread/2-MjVhMzhmNDEtMzQ3MS00NzVlLWE5ZDUtYmJjM2I2Y2NlMGU5XzEwMA==/

Hey Shawn, I wanted to reach out because we currently have an opening with one of our main clients for an AI Engineer. I've attached the job description, if you are interested please send me over a copy of your resume and some availability to discuss the role!

Evan Turner
Technology Recruiter
"""


def test_extract_role_heuristic_madhvendra():
    role = extract_role_heuristic(MADHVENDRA)
    assert role is not None
    assert role.title == "LLM Data Engineer"
    assert "KPG99" in role.company.upper()
    assert "Glue" in role.snippet or "AWS" in role.snippet


def test_extract_role_heuristic_evan_thin_pitch_returns_none():
    assert extract_role_heuristic(EVAN) is None
    assert extract_role_heuristic(EVAN, subject="AI Engineer Job Opportunity") is None


GRANT = """
Sr. Analytics Engineer - Remote - FTE

        Grant Naudet
        Reply
        https://www.linkedin.com/messaging/thread/2-ZWU4OWZlYTQtYzA3Yi00ODVjLWE0ZjUtMWZiY2M1ZDliNTBhXzEwMA==/

I'm partnering with a higher education client to fill two full-time Analytics Engineer opportunities.

Analytics Engineer III — Requirements
* Advanced SQL and Python skills, with dbt or similar transformation tools.

Grant Naudet
Sourcing Recruiter
GNaudet@remycorp.com
Remy Corporation
www.remycorp.com

----------------------------------------

This email was intended for Shawn Becker (Open to Senior Software, Full Stack, & Data Engineer · AI/ML Engineer)
"""


def test_extract_role_heuristic_subject_title_and_corporation_line():
    role = extract_role_heuristic(GRANT, subject="Sr. Analytics Engineer - Remote - FTE")
    assert role is not None
    assert role.title == "Sr. Analytics Engineer"
    assert role.company == "Remy Corporation"
    assert "This email was intended" not in role.snippet


def test_extract_role_heuristic_subject_without_role_noun_returns_none():
    assert extract_role_heuristic(GRANT, subject="Exploring new opportunities together") is None
    assert extract_role_heuristic(GRANT, subject="Building high-volume data products with Python and AWS") is None


def test_draft_evan_is_screen_first_not_jd_gate():
    """Evan asks for résumé + availability with no real JD — send generic résumé, don't gate on a paste."""
    gaps = detect_pitch_gaps(EVAN, subject="AI Engineer Job Opportunity")
    assert gaps.needs_jd is True
    assert gaps.screen_first is True
    draft = draft_qualifying_reply(EVAN, subject="AI Engineer Job Opportunity")
    assert draft.recruiter_name.startswith("Evan")
    assert "messaging/thread/" in draft.thread_url
    assert "latest résumé" in draft.body.lower()
    assert "paste the job description" not in draft.body.lower()
    assert "before I send a résumé" not in draft.body
    assert "C2C" in draft.body
    assert "rate" not in draft.body.lower()
    assert "$" not in draft.body
    assert draft.body.strip().endswith("Best, Shawn\nshawn.becker@spexture.com")


def test_draft_madhvendra_skips_jd_and_remote_asks():
    gaps = detect_pitch_gaps(MADHVENDRA)
    assert gaps.needs_jd is False
    assert gaps.needs_remote is False
    assert gaps.needs_engagement is True
    assert gaps.needs_end_client is True
    draft = draft_qualifying_reply(MADHVENDRA)
    assert "LLM Data Engineer" in draft.body
    assert "paste the job description" not in draft.body.lower()
    assert "C2C" in draft.body
    assert draft.body.strip().endswith("Best, Shawn\nshawn.becker@spexture.com")
    assert draft.gaps.screen_first is False


STEPHEN_CALL_THEN_JD = """
AI Engineer Salt Lake City

        Stephen Gordon Joughin
        Reply
        https://www.linkedin.com/messaging/thread/2-N2UzNDQ3NTgtZjVlMS00YWZhLTk0NGMtZmQ3YTAyNDk5NzdiXzEwMA==/

Would you be open to a confidential chat? I can share who the client is when we speak.
It's a hybrid role based in Salt Lake City.
"""


RAHMAN_BRIEF_CONVERSATION = """
Applied AI & Data Architecture Advisory Opportunity

Dr. Md Mostafizur Rahman
HR Director | Talent Acquisition

Hello Shawn,

I'm representing a U.S.-based AI startup exploring a remote Consultant/Advisor opportunity.

Would you be open to a brief conversation to learn more about this opportunity?
"""


@pytest.mark.parametrize(
    "ask",
    [
        "Would you be open to a brief conversation to learn more about this opportunity?",
        "Are you open to a quick chat to explore this further?",
        "Let me know if you'd be open to connecting.",
        "Do you have time for a quick call this week?",
    ],
)
def test_call_ask_without_jd_is_screen_first(ask):
    gaps = detect_pitch_gaps(f"Hi Shawn,\n\nI have an opportunity with a client.\n\n{ask}\n")
    assert gaps.screen_first is True


def test_draft_rahman_brief_conversation_offers_a_call():
    draft = draft_qualifying_reply(
        RAHMAN_BRIEF_CONVERSATION, subject="Applied AI & Data Architecture Advisory Opportunity"
    )
    assert draft.gaps.screen_first is True
    assert "call" in draft.body.lower()
    assert "paste the job description" not in draft.body.lower()


def test_interested_only_pitch_is_not_screen_first():
    gaps = detect_pitch_gaps(
        "Hi Shawn\nI have a Job Opportunity for you with client.\n"
        "Type – Contract to Hire\nLocation -Remote\nPlease let me know if you are Interested,\n"
    )
    assert gaps.screen_first is False


def test_draft_confidential_chat_is_screen_first():
    gaps = detect_pitch_gaps(STEPHEN_CALL_THEN_JD, subject="AI Engineer Salt Lake City")
    assert gaps.screen_first is True
    draft = draft_qualifying_reply(STEPHEN_CALL_THEN_JD, subject="AI Engineer Salt Lake City")
    assert "latest résumé" in draft.body.lower()
    assert "Who is the end client" not in draft.body
    assert "paste the job description" not in draft.body.lower()
    assert draft.body.strip().endswith("Best, Shawn\nshawn.becker@spexture.com")


def test_promote_heuristic_unmatched(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="imap:madh-1",
            direction="inbound",
            from_address="inmail-hit-reply@linkedin.com",
            to_address="shawn.becker@spexture.com",
            subject="Exciting opportunity",
            body_text=MADHVENDRA,
        ),
    )
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="imap:evan-1",
            direction="inbound",
            from_address="inmail-hit-reply@linkedin.com",
            subject="AI Engineer Job Opportunity",
            body_text=EVAN,
        ),
    )
    promoted = promote_heuristic_unmatched(conn, output_root=tmp_path / "packages")
    assert len(promoted) == 2
    assert len(list_unmatched_messages(conn)) == 0
    by_key = {
        row["normalized_key"]: row
        for row in conn.execute("SELECT normalized_key, company, title, source_label FROM job_leads")
    }
    madh = next(k for k in promoted if "llm data engineer" in k)
    evan = next(k for k in promoted if k != madh)
    assert "KPG99" in by_key[madh]["company"].upper()
    assert by_key[madh]["title"] == "LLM Data Engineer"
    assert by_key[evan]["company"] == COMPANY_TBD_PLACEHOLDER
    assert by_key[evan]["title"] == "AI Engineer for Evan"
    assert by_key[evan]["source_label"] == "linkedin_message"
    soft_dir = (
        tmp_path
        / "packages"
        / _safe_filename(COMPANY_TBD_PLACEHOLDER)
        / _safe_filename("AI Engineer for Evan")
    )
    assert soft_dir.is_dir()
    conn.close()


PAWAN = """
Texas Initiative – Data Infrastructure & Applied AI Engineering
Texas Initiative – Data Infrastructure & Applied AI Engineering

        Pawan Shahi

        Reply
        https://www.linkedin.com/messaging/thread/2-MzliYmM5OGQtODMyMi00M2UzLThmMzMtMjhhNzUzMDMxOWMzXzEwMA==/

Happy Monday, Shawn!
Your background in software engineering, data architecture, and applied AI caught my attention.
I am doing preliminary talent sourcing for an early-stage industrial/infrastructure initiative in Texas.
Would you be open to hearing more?

Pawan Shahi
Independent Recruitment Consultant
"""


def test_extract_soft_theme_role_pawan_style():
    assert extract_role_heuristic(
        PAWAN, subject="Texas Initiative – Data Infrastructure & Applied AI Engineering"
    ) is None
    role = extract_soft_theme_role(
        PAWAN, subject="Texas Initiative – Data Infrastructure & Applied AI Engineering"
    )
    assert role is not None
    assert role.company == COMPANY_TBD_PLACEHOLDER
    assert role.title == "Data Infrastructure & Applied AI Engineering for Pawan"
    assert role.source == "linkedin_soft_theme"


def test_extract_soft_theme_skips_when_end_client_named():
    body = (
        "Hi Shawn\nClient: Acme Corp\nWe need a Senior Data Engineer for our platform.\n"
        "Jane Doe\nReply\nhttps://www.linkedin.com/messaging/thread/2-abc/\n"
    )
    assert (
        extract_soft_theme_role(body, subject="Senior Data Engineer - Remote") is None
    )


def test_extract_soft_theme_greeting_falls_back_to_role_tbd():
    body = (
        "Happy Thursday!\n\n        Karley Monell\n        Reply\n"
        "https://www.linkedin.com/messaging/thread/2-abc/\n\n"
        "Would you be open to a quick chat about a role?\n"
    )
    assert extract_soft_theme_role(body, subject="Happy Thursday!") is None
    role = extract_soft_theme_role(
        body, subject="Happy Thursday!", allow_role_tbd_fallback=True
    )
    assert role is not None
    assert role.company == COMPANY_TBD_PLACEHOLDER
    assert role.title == "Role TBD for Karley"


def test_extract_soft_theme_scan_skips_thin_re_subject():
    body = (
        "Re: role\n\n        Someone\n        Reply\n"
        "https://www.linkedin.com/messaging/thread/2-abc/\n"
    )
    assert extract_soft_theme_role(body, subject="Re: role") is None
    role = extract_soft_theme_role(
        body, subject="Re: role", allow_role_tbd_fallback=True
    )
    assert role is not None
    assert role.company == COMPANY_TBD_PLACEHOLDER
    assert "Role TBD" in role.title


def test_extract_soft_theme_substantive_subject_without_role_noun():
    body = (
        "Snowflake Cortex Contract - Remote\n\n        Charlie Wahler\n        Reply\n"
        "https://www.linkedin.com/messaging/thread/2-abc/\n\n"
        "I have a Snowflake Cortex contract — interested?\n"
    )
    # Scan path requires a role-theme subject; parked unmatched allows
    # substantive subjects via allow_role_tbd_fallback.
    assert (
        extract_soft_theme_role(body, subject="Snowflake Cortex Contract - Remote")
        is None
    )
    role = extract_soft_theme_role(
        body,
        subject="Snowflake Cortex Contract - Remote",
        allow_role_tbd_fallback=True,
    )
    assert role is not None
    assert role.company == COMPANY_TBD_PLACEHOLDER
    assert "Snowflake Cortex Contract" in role.title
    assert role.title.endswith("for Charlie")


def test_extract_soft_theme_skips_message_replied_subject():
    body = (
        "Message replied: Sr. Analytics Engineer - Remote - FTE\n"
        "InMail: You have a new message\n\n        Grant Naudet\n        Reply\n"
        "https://www.linkedin.com/messaging/thread/2-abc/\n\nThank you for letting me know!\n"
    )
    assert (
        extract_soft_theme_role(
            body, subject="Message replied: Sr. Analytics Engineer - Remote - FTE"
        )
        is None
    )


def test_relabel_endclient_tbd_via_leads(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    packages = tmp_path / "packages"
    upsert_lead(
        conn,
        JobLead(
            company="End-client TBD via Brianna Griffin",
            title="Role TBD",
            source_message_id="m1",
            source_label="linkedin_message",
            status="new",
        ),
    )
    upsert_lead(
        conn,
        JobLead(
            company="End-client TBD via Gabriella Fonseca",
            title="Senior Software Engineer",
            source_message_id="m2",
            source_label="linkedin_message",
            status="new",
        ),
    )
    upsert_lead(
        conn,
        JobLead(
            company="End-client TBD via Skip Me",
            title="Role TBD",
            source_message_id="m3",
            source_label="linkedin_message",
            status="skipped",
        ),
    )
    keys = relabel_endclient_tbd_via_leads(conn, output_root=packages)
    assert len(keys) == 2
    rows = {
        r["normalized_key"]: r
        for r in conn.execute("SELECT normalized_key, company, title FROM job_leads")
    }
    brianna_key = next(k for k in keys if "brianna" in k)
    gabi_key = next(k for k in keys if "gabriella" in k)
    assert rows[brianna_key]["company"] == COMPANY_TBD_PLACEHOLDER
    assert rows[brianna_key]["title"] == "Role TBD for Brianna"
    assert rows[gabi_key]["company"] == COMPANY_TBD_PLACEHOLDER
    assert rows[gabi_key]["title"] == "Senior Software Engineer for Gabriella"
    skip_key = next(k for k in rows if "skip" in k)
    assert rows[skip_key]["company"].startswith("End-client TBD")
    assert (
        packages
        / _safe_filename(COMPANY_TBD_PLACEHOLDER)
        / _safe_filename("Role TBD for Brianna")
    ).is_dir()
    conn.close()


def test_promote_soft_theme_unmatched_creates_company_tbd_folder(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    packages = tmp_path / "packages"
    # Gmail copy first, then IMAP survivor — same LinkedIn thread collapses
    # so only the survivor stays open; resolve still clears both.
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="gmail:pawan-copy",
            direction="inbound",
            from_address="inmail-hit-reply@linkedin.com",
            to_address="shawn.becker@spexture.com",
            subject="Texas Initiative – Data Infrastructure & Applied AI Engineering",
            body_text=PAWAN,
            detected_at="2026-11-30T00:09:20+00:00",
        ),
    )
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="imap:pawan-1",
            direction="inbound",
            from_address="inmail-hit-reply@linkedin.com",
            to_address="shawn.becker@spexture.com",
            subject="Texas Initiative – Data Infrastructure & Applied AI Engineering",
            body_text=PAWAN,
            detected_at="2026-11-30T00:09:23+00:00",
        ),
    )
    promoted = promote_heuristic_unmatched(conn, output_root=packages)
    assert len(promoted) == 1
    key = promoted[0]
    row = conn.execute(
        "SELECT company, title, notes, rationale FROM job_leads WHERE normalized_key = ?",
        (key,),
    ).fetchone()
    assert row["company"] == COMPANY_TBD_PLACEHOLDER
    assert row["title"] == "Data Infrastructure & Applied AI Engineering for Pawan"
    assert "company unconfirmed" in (row["notes"] or "")
    assert "company_TBD" in (row["rationale"] or "")
    assert list_unmatched_messages(conn) == []
    resolved = conn.execute(
        "SELECT message_id, resolved_job_key FROM unmatched_messages ORDER BY message_id"
    ).fetchall()
    assert {r["resolved_job_key"] for r in resolved} == {key}
    folder = (
        packages
        / _safe_filename(COMPANY_TBD_PLACEHOLDER)
        / _safe_filename("Data Infrastructure & Applied AI Engineering for Pawan")
    )
    assert folder.is_dir()
    conn.close()


def test_draft_names_recruiter_date_and_client_location():
    body = (
        "Hi We have a Lead Python Fullstack role with our direct client in New Jersey it's a Remote role\n\n"
        "Skills : Python , Fullstack , Claude is Must to Have AI tool Django , Numpy , Panda's\n\n"
        "Please let me know if you would be interested in this role\n\nRajneesh bhardwaj\nRecruitment Specialist"
    )
    draft = draft_qualifying_reply(
        body,
        subject="Position for a Lead AI Python Fullstack Remote with Direct client",
        known_recruiter_name="Rajneesh Bhardwaj",
        received_at="2026-10-12T16:34:00+00:00",
    )
    assert draft.body.startswith("Hi Rajneesh,")
    assert "Thanks for reaching out on October 12" in draft.body
    assert "before I send you my résumé" in draft.body
    assert "on-site with the client in New Jersey?" in draft.body
    assert draft.body.endswith("Best, Shawn\nshawn.becker@spexture.com")


INMAIL_WITH_CREDENTIAL = """Enterprise Data Architecture & Applied AI Consulting Opportunity
Carlson Nkwain, PhD
Global Health & International Development Advisor | Health Security
https://www.linkedin.com/comm/in/carlson-nkwain?lipi=urn%3Ali&trk=eml
Hello Shawn,
I'm representing a U.S.-based AI startup. Would you be interested in learning more?
Carlson Nkwain, PhD
Yes, interested…https://www.linkedin.com/comm/messaging/thread/2-NzRkZDc0MzctOWUwMC00ODVkLWJjMjUtMzFmZjFlMDNhNWJlXzEwMA==/?lipi=urn%3Ali&midToken=AQH
Reply
        https://www.linkedin.com/comm/messaging/thread/2-NzRkZDc0MzctOWUwMC00ODVkLWJjMjUtMzFmZjFlMDNhNWJlXzEwMA==/?lipi=urn%3Ali
"""


def test_inmail_with_credential_greets_by_name_and_finds_comm_thread():
    draft = draft_qualifying_reply(INMAIL_WITH_CREDENTIAL, subject="Enterprise Data Architecture & Applied AI Consulting Opportunity")
    assert draft.recruiter_name == "Carlson Nkwain"
    assert draft.body.startswith("Hi Carlson,")
    assert draft.thread_url == (
        "https://www.linkedin.com/messaging/thread/2-NzRkZDc0MzctOWUwMC00ODVkLWJjMjUtMzFmZjFlMDNhNWJlXzEwMA==/"
    )


RAJNEESH_PITCH = (
    "Position for a Lead AI Python Fullstack Remote with Direct client\n"
    "Hi We have a Lead Python Fullstack role with our direct client in New Jersey.\n"
    "https://www.linkedin.com/messaging/thread/2-abc/"
)
RAJNEESH_REPLY = "Message replied: Position for a Lead AI Python Fullstack Remote with Direct client\nHi Shawn rate on this is $80/hr on w2 max , Remote no Travel"


def test_followup_reads_the_whole_thread_and_does_not_reask():
    draft = draft_qualifying_reply(
        RAJNEESH_PITCH, subject="Message replied", known_recruiter_name="Rajneesh Bhardwaj",
        thread_replies=RAJNEESH_REPLY, followup=True,
    )
    assert draft.body.startswith("Hi Rajneesh,\n\nThanks for the update.")
    assert "Thanks for reaching out" not in draft.body
    assert "remote" not in draft.body.lower()
    assert "W2 or 1099" not in draft.body
    assert "rate or salary band" not in draft.body
    assert "end client" in draft.body


def test_onsite_or_hybrid_closes_the_remote_question():
    onsite = (
        "Hi Shawn, I'm looking Data Engineer (Databricks & Cloud Analytics), "
        "SaltLake City,UT-W2 or H1 Transfer- Onsite. Python, Spark, AWS, SQL."
    )
    assert detect_pitch_gaps(onsite).needs_remote is False
    draft = draft_qualifying_reply(onsite, known_recruiter_name="Jaideep S")
    assert "Is the role fully remote" not in draft.body
    hybrid = "It's a hybrid role based in Salt Lake City for a Data Engineer. Python, Spark, AWS, SQL."
    assert detect_pitch_gaps(hybrid).needs_remote is False
    unstated = "Data Engineer role. Python, Spark, AWS, SQL. W2."
    assert detect_pitch_gaps(unstated).needs_remote is True


def test_doctor_is_greeted_formally_by_family_name():
    draft = draft_qualifying_reply(
        "Hello Shawn,\n\nWould you be open to a brief conversation?\n",
        known_recruiter_name="Dr. Md Mostafizur Rahman",
        received_at="2026-10-24T16:00:00",
    )
    assert draft.first_name == "Dr. Rahman"
    assert draft.body.startswith("Hello, Dr. Rahman.")


def test_doctor_follow_up_uses_the_same_formal_greeting():
    from job_tracker.pipeline.qualifying_reply import detect_pitch_gaps
    from job_tracker.pipeline.reply_intent import draft_live_thread_reply

    reply = draft_live_thread_reply(
        "Could we schedule a quick call tomorrow?",
        first_name="Dr. Rahman",
        gaps=detect_pitch_gaps(""),
    )
    assert reply is not None
    assert reply.startswith("Hello, Dr. Rahman.")


def test_md_abbreviation_is_not_a_doctorate():
    draft = draft_qualifying_reply(
        "Hello Shawn,\n\nWould you be open to a brief conversation?\n",
        known_recruiter_name="Md Rahim",
        received_at="2026-10-24T16:00:00",
    )
    assert draft.body.startswith("Hi Rahim,")


def test_c2c_only_mention_still_asks_about_engagement():
    pitch = "Data Engineer, 12-month contract, $60/hr on C2C. Python, Spark, AWS Glue, SQL."
    assert detect_pitch_gaps(pitch).needs_engagement
    assert not detect_pitch_gaps(pitch.replace("on C2C", "on W2 or C2C")).needs_engagement
    assert not detect_pitch_gaps(pitch, thread_replies="It's C2C only, sorry.").needs_engagement
