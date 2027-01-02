"""Tests for stage-based pending workflow (Clarify → Send résumé → Wait → Decide/apply)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_tracker.pipeline.models import JobContact, JobConversation, JobLead, UnmatchedMessage
from job_tracker.pipeline.pending_workflow import build_workflow_payload
from job_tracker.pipeline.store import (
    add_job_contact,
    add_job_conversation,
    connect,
    mark_duplicate,
    record_unmatched_message,
    upsert_lead,
)

# Import render helpers the same way as test_render_pending_actions.
import importlib.util
import sys
from job_tracker.pipeline.pending_workflow import (
    TIER_APPLY,
    TIER_DEAD,
    TIER_DECIDE,
    TIER_DECLINE,
    TIER_LIVE,
    TIER_SEND_PACKAGE,
    TODAY_TIERS,
)

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "render_pending_actions.py"
_spec = importlib.util.spec_from_file_location("render_pending_actions", _SCRIPT_PATH)
render_pending_actions = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("render_pending_actions", render_pending_actions)
assert _spec.loader is not None
_spec.loader.exec_module(render_pending_actions)

NOW = datetime(2026, 8, 7, 12, 0, 0, tzinfo=timezone.utc)


def test_workflow_clarify_includes_linkedin_stub_and_sorts_by_attempts(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="Acme",
        title="Senior Engineer",
        source_message_id="m1",
        source_label="linkedin_message",
        jd_text="python aws data",
        match_pct=80.0,
        verdict="review",
    )
    upsert_lead(conn, lead)
    conn.execute(
        "UPDATE job_leads SET first_seen = ? WHERE normalized_key = ?",
        ((NOW - timedelta(days=2)).isoformat(), lead.normalized_key),
    )
    conn.commit()
    body = (
        "Hi Shawn,\n\nI'm Jane Doe at Acme.\n"
        "https://www.linkedin.com/messaging/thread/abc/\n\nBest,\nJane"
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id="imap:<1@li>",
            channel="linkedin",
            direction="inbound",
            summary="Exciting opportunity for your skills",
            occurred_at=(NOW - timedelta(days=2)).isoformat(),
            body_text=body,
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id="imap:<2@li>",
            channel="linkedin",
            direction="inbound",
            summary="Following up",
            occurred_at=(NOW - timedelta(days=1)).isoformat(),
            body_text=body + "\nJust following up.",
        ),
    )

    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW
    )
    conn.close()

    assert workflow["pipeline"][0]["id"] == "clarify"
    clarify = workflow["stages"]["clarify"]
    assert any(i.get("normalizedKey") == lead.normalized_key for i in clarify)
    hit = next(i for i in clarify if i.get("normalizedKey") == lead.normalized_key)
    assert hit["contactAttempts"] == 2
    assert hit["channel"] == "linkedin"
    assert hit["draftReply"]
    assert hit["nextAction"].startswith("YOUR ACTION:")
    assert "LinkedIn" in hit["nextAction"]
    assert hit["status"] == "new"


def test_gmail_copy_of_a_paste_is_one_contact(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="End-client TBD via Jaideep S",
        title="Data Engineer",
        source_label="linkedin_message",
        source_message_id="paste:jaideep",
        jd_text="python aws data",
        match_pct=70.0,
        verdict="review",
    )
    upsert_lead(conn, lead)
    conn.execute(
        "UPDATE job_leads SET first_seen = ? WHERE normalized_key = ?",
        ((NOW - timedelta(days=1)).isoformat(), lead.normalized_key),
    )
    conn.commit()
    add_job_contact(
        conn,
        JobContact(job_key=lead.normalized_key, name="Jaideep S", role="recruiter"),
    )
    pitch = (
        "Hi Shawn, I'm looking Data Engineer (Databricks & Cloud Analytics), "
        "SaltLake City,UT-W2 or H1 Transfer- Onsite. "
        "Plz let me know if you are available and would like to apply"
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id="paste:jaideep",
            channel="linkedin",
            direction="inbound",
            summary="Data Engineer",
            occurred_at=(NOW - timedelta(days=1)).isoformat(),
            body_text=pitch,
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id="gmail-notice",
            channel="email",
            direction="inbound",
            summary="Jaideep S sent you a message",
            occurred_at=NOW.isoformat(),
            body_text=f"Jaideep S sent you a message\n\n{pitch}\n",
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW
    )
    conn.close()
    clarify = workflow["stages"]["clarify"]
    hit = next(i for i in clarify if i.get("normalizedKey") == lead.normalized_key)
    assert hit["contactAttempts"] == 1
    assert "Databricks" in hit["messageBody"]


def test_workflow_email_unmatched_lands_in_clarify(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="gmail:email-1",
            direction="inbound",
            from_address="prachi@agency.com",
            to_address="shawnbecker.recruiting@gmail.com",
            subject="Exploring a new opportunity together",
            body_text=(
                "Hi Shawn,\n\nI'm Prachi Gupta with an exciting contract role.\n"
                "Please reply with your interest.\n\nBest,\nPrachi Gupta\nRecruiter"
            ),
            detected_at=NOW.isoformat(),
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW
    )
    conn.close()

    clarify = workflow["stages"]["clarify"]
    assert any(i.get("messageId") == "gmail:email-1" for i in clarify)
    hit = next(i for i in clarify if i.get("messageId") == "gmail:email-1")
    assert hit["channel"] == "email"
    assert "W2" in hit["draftReply"] or "1099" in hit["draftReply"]
    assert hit["nextAction"].startswith("YOUR ACTION:")
    assert "Gmail" not in hit["nextAction"]
    assert "from shawn.becker@spexture.com" in hit["nextAction"]
    assert hit["replyPlan"]["channel"] == "email"
    for stage in ("clarify", "sendResume", "waitSchedule"):
        assert all("replyPlan" in i for i in workflow["stages"][stage])


def test_linkedin_imap_and_gmail_copies_collapse_to_one_clarify_card(tmp_path: Path):
    """Spexture IMAP + recruiting Gmail both receive the same LinkedIn InMail.

    Folded MIME subjects (``\\r\\n``) used to beat name+subject dedupe, so Max
    Caron / NBA AI showed twice. Collapse on thread URL instead.
    """
    conn = connect(tmp_path / "leads.db")
    thread = (
        "https://www.linkedin.com/messaging/thread/"
        "2-YjZlZDYzN2QtMzU4OS00NjcyLTlkOGQtNGQ5N2RkZGNhOGJjXzEwMA==/"
    )
    body = (
        "Hi Shawn,\n\nI'm Max Caron.\n"
        f"{thread}\n\n"
        "Sr. Fullstack Developer for NBA AI Platform (6 month contract/Remote).\n"
        "Please reply with your interest.\n\nBest,\nMax Caron"
    )
    detected = (NOW - timedelta(days=14)).isoformat()
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="imap:<556882751.1105589.1789423691424@lor1-app149064.prod.linkedin.com>",
            direction="inbound",
            from_address="Max Caron <inmail-hit-reply@linkedin.com>",
            to_address="shawn.becker@spexture.com",
            subject="Sr. Fullstack Developer for NBA AI Platform (6 month\r\n contract/Remote)",
            body_text=body,
            detected_at=detected,
        ),
    )
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="1a0a1f6c588b34c7",
            direction="inbound",
            from_address="Max Caron <inmail-hit-reply@linkedin.com>",
            to_address="shawnbecker.recruiting@gmail.com",
            subject="Sr. Fullstack Developer for NBA AI Platform (6 month contract/Remote)",
            body_text=body,
            detected_at=detected,
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW
    )
    conn.close()

    li_hits = [
        i
        for i in data["linkedin_reply_queue"]
        if "NBA AI" in (i.get("subject") or "")
        or (i.get("recruiterName") or "") == "Max Caron"
    ]
    assert len(li_hits) == 1, li_hits
    assert li_hits[0]["threadUrl"] == thread
    assert not str(li_hits[0]["messageId"]).startswith("imap:"), li_hits[0]["messageId"]

    clarify_hits = [
        i
        for i in workflow["stages"]["clarify"]
        if "NBA AI" in (i.get("subject") or "")
        or (i.get("recruiterName") or "") == "Max Caron"
    ]
    assert len(clarify_hits) == 1, [i.get("messageId") for i in clarify_hits]


def test_digest_alert_not_in_send_resume_or_clarify(tmp_path: Path):
    """Neighbor-style talent.com digests must not pollute Contact priority."""
    from job_tracker.pipeline.models import JobContact
    from job_tracker.pipeline.store import add_job_contact

    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="Neighbor",
        title="Senior Software Engineer",
        source_message_id="m-digest",
        source_label="job-alert",
        jd_text="python aws",
        match_pct=82.0,
        verdict="pursue",
        apply_url="https://jobs.example.com/neighbor/sse",
    )
    upsert_lead(conn, lead)
    add_job_contact(
        conn,
        JobContact(
            job_key=lead.normalized_key,
            name="Talent.com Alerts",
            email="no-reply@alerts.talent.com",
            role="recruiter",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id="gmail:digest-1",
            channel="email",
            direction="inbound",
            summary="Jobs you don't want to miss",
            occurred_at=(NOW - timedelta(days=1)).isoformat(),
            body_text=(
                "Jobs you don't want to miss\n"
                "More jobs like Senior Software Engineer at Neighbor\n"
                "From talent.com alerts"
            ),
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    data.setdefault("readyToApply", [])
    if not any(x.get("normalizedKey") == lead.normalized_key for x in data.get("readyToApply", [])):
        data["readyToApply"].append(
            {
                "normalizedKey": lead.normalized_key,
                "company": "Neighbor",
                "title": "Senior Software Engineer",
                "ageDays": 1,
                "matchPct": 82.0,
                "applyUrl": lead.apply_url,
                "folderPath": str(tmp_path / "Neighbor"),
                "directRecruiter": False,
            }
        )
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    send = workflow["stages"]["sendResume"]
    clarify = workflow["stages"]["clarify"]
    assert not any(i.get("normalizedKey") == lead.normalized_key for i in send)
    assert not any(i.get("normalizedKey") == lead.normalized_key for i in clarify)


def test_resume_ask_without_package_is_one_clarify_card_not_send(tmp_path: Path):
    """Recruiter asked for résumé, but Shawn hasn't pursued/generated yet."""
    from job_tracker.pipeline.models import JobContact
    from job_tracker.pipeline.store import add_job_contact

    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="NeoTek",
        title="AWS AI Engineer",
        source_message_id="m-neo",
        source_label="linkedin_message",
        jd_text="python aws sagemaker",
        match_pct=88.0,
        verdict="pursue",
    )
    upsert_lead(conn, lead)
    conn.execute(
        "UPDATE job_leads SET llm_verdict = ?, llm_match_pct = ? WHERE normalized_key = ?",
        ("review", 52.0, lead.normalized_key),
    )
    conn.commit()
    add_job_contact(
        conn,
        JobContact(
            job_key=lead.normalized_key,
            name="Deven Mehta",
            email="deven@example.com",
            role="recruiter",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="Pitch",
            occurred_at=(NOW - timedelta(days=5)).isoformat(),
            body_text="Hi Shawn, role details...",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="outbound",
            summary="Clarifiers",
            occurred_at=(NOW - timedelta(days=3)).isoformat(),
            body_text="Quick clarifiers...",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="please send resume",
            occurred_at=(NOW - timedelta(days=1)).isoformat(),
            body_text="Thanks — please send resume when you can.",
        ),
    )
    # Review folder only — no résumé/cover.
    pkg = tmp_path / "NeoTek"
    pkg.mkdir()
    (pkg / "no-LLM-review.docx").write_bytes(b"x")
    (pkg / "full-LLM-review.docx").write_bytes(b"x")

    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    assert not any(
        i.get("normalizedKey") == lead.normalized_key for i in workflow["stages"]["sendResume"]
    )
    # CARD-1: the reply owed wins; the lead is not also shown as a Decide card.
    assert any(i.get("normalizedKey") == lead.normalized_key for i in workflow["stages"]["clarify"])
    assert not any(
        i.get("normalizedKey") == lead.normalized_key
        for bucket in workflow["stages"]["decideApply"].values()
        for i in bucket
    )


def test_workflow_wait_uses_awaiting_response_since(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="Beta",
        title="Engineer",
        source_message_id="m2",
        source_label="single-jd",
        jd_text="java spring",
        match_pct=75.0,
        verdict="review",
    )
    upsert_lead(conn, lead)
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="outbound",
            summary="Sent clarifiers",
            occurred_at=(NOW - timedelta(days=3)).isoformat(),
            body_text="Hi, quick clarifiers...",
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW
    )
    conn.close()

    wait = workflow["stages"]["waitSchedule"]
    assert any(i.get("normalizedKey") == lead.normalized_key for i in wait)
    hit = next(i for i in wait if i.get("normalizedKey") == lead.normalized_key)
    assert hit["nextAction"].startswith("YOUR ACTION:")
    assert hit["followUpDue"] is False
    assert "wait" in hit["nextAction"].lower()


def test_wait_followup_due_after_threshold(tmp_path: Path):
    """Waiting past wait_followup_days prompts a re-initiate draft."""
    from job_tracker.pipeline.store import set_awaiting_response

    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="Gamma",
        title="Engineer",
        source_message_id="m3",
        source_label="single-jd",
        jd_text="python aws",
        match_pct=80.0,
        verdict="pursue",
    )
    upsert_lead(conn, lead)
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="outbound",
            summary="Sent résumé",
            occurred_at=(NOW - timedelta(days=10)).isoformat(),
            body_text="Please find attached...",
        ),
    )
    set_awaiting_response(conn, lead.normalized_key, True, when=(NOW - timedelta(days=10)).isoformat())
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    wait = workflow["stages"]["waitSchedule"]
    hit = next(i for i in wait if i.get("normalizedKey") == lead.normalized_key)
    assert hit["followUpDue"] is True
    assert hit["waitingDays"] >= 7
    assert hit["draftReply"]
    assert "Manage lead opens on Follow up" in hit["nextAction"]
    assert workflow["waitFollowupDays"] == 7


def test_recruiter_followup_after_outbound_is_clarify_reply_due(tmp_path: Path):
    """Recruiter followed up after our reply — must surface as replyDue Clarify."""
    from job_tracker.pipeline.models import JobContact
    from job_tracker.pipeline.store import add_job_contact

    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="NeoTekTest",
        title="AWS AI Engineer",
        source_message_id="m-follow",
        source_label="linkedin_message",
        jd_text="python aws sagemaker",
        match_pct=88.0,
        verdict="pursue",
    )
    upsert_lead(conn, lead)
    add_job_contact(
        conn,
        JobContact(
            job_key=lead.normalized_key,
            name="Deven Mehta",
            email="deven@example.com",
            role="recruiter",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="Initial pitch",
            occurred_at=(NOW - timedelta(days=10)).isoformat(),
            body_text="Hi Shawn, opportunity details...",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="outbound",
            summary="Clarifiers sent",
            occurred_at=(NOW - timedelta(days=8)).isoformat(),
            body_text="Quick clarifiers on W2 / end client...",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="Follow-up with more detail",
            occurred_at=(NOW - timedelta(days=2)).isoformat(),
            body_text="Thanks — here is more detail on the HIPAA scrubbing vision. Let me know.",
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    clarify = workflow["stages"]["clarify"]
    hit = next(i for i in clarify if i.get("normalizedKey") == lead.normalized_key)
    assert hit["replyDue"] is True
    assert hit["theirReply"] is True
    assert hit["unansweredDays"] >= 2
    assert "They replied to your message" in hit["nextAction"]
    assert hit["draftReply"]
    assert not hit.get("dealbreaker")


def test_eastern_time_reply_keeps_the_reply_draft(tmp_path: Path):
    """A later reply that mentions Eastern time stays a reply draft."""
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="Intentsify",
        title="Backend Engineer",
        source_message_id="m-ed",
        source_label="linkedin_message",
        jd_text="python aws",
        match_pct=90.0,
        verdict="pursue",
    )
    upsert_lead(conn, lead)
    add_job_contact(
        conn,
        JobContact(job_key=lead.normalized_key, name="Ed Soucie", email="ed@example.com", role="recruiter"),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="outbound",
            summary="Still interested",
            occurred_at=(NOW - timedelta(days=1)).isoformat(),
            body_text="Hi Ed, still interested. Send a few times.",
        ),
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="Eastern time required",
            occurred_at=NOW.isoformat(),
            body_text=(
                "Hey Shawn! Unfortunately they're not considering candidates outside of the "
                "Eastern Time Zone at this time."
            ),
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    hit = next(i for i in workflow["stages"]["clarify"] if i.get("normalizedKey") == lead.normalized_key)
    assert not hit.get("dealbreaker")
    assert "Mountain time" not in hit["draftReply"]
    assert "Dealbreaker in the pitch" not in hit["nextAction"]
    assert hit["todayTier"] != TIER_DECLINE
    assert hit["draftReply"]


def test_archived_leads_include_duplicate_of_survivor_details(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    survivor = JobLead(
        company="NeoTek", title="AWS AI Engineer", source_message_id="m1", source_label="single-jd"
    )
    dup = JobLead(
        company="Department of Medicaid",
        title="AWS AI Engineer",
        source_message_id="m2",
        source_label="single-jd",
    )
    plain_skip = JobLead(company="Acme", title="Backend Engineer", source_message_id="m3", source_label="single-jd")
    upsert_lead(conn, survivor)
    upsert_lead(conn, dup)
    upsert_lead(conn, plain_skip)
    mark_duplicate(conn, dup.normalized_key, duplicate_of_key=survivor.normalized_key)
    from job_tracker.pipeline.store import advance_status

    advance_status(conn, plain_skip.normalized_key, "skipped")

    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    archived = workflow["archivedLeads"]
    dup_item = next(i for i in archived if i["normalizedKey"] == dup.normalized_key)
    assert dup_item["duplicateOfKey"] == survivor.normalized_key
    assert dup_item["duplicateOfCompany"] == "NeoTek"
    assert dup_item["duplicateOfTitle"] == "AWS AI Engineer"

    plain_item = next(i for i in archived if i["normalizedKey"] == plain_skip.normalized_key)
    assert "duplicateOfKey" not in plain_item


def test_archived_leads_include_earliest_recruiter_contact(tmp_path: Path):
    """The archived-leads list should surface the earliest job_contacts row
    for each lead (2026-08-19) so the Pending actions search box can match
    on recruiter name/email/phone, not just company/title."""
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Backend Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    from job_tracker.pipeline.store import advance_status

    advance_status(conn, lead.normalized_key, "skipped")
    add_job_contact(
        conn,
        JobContact(job_key=lead.normalized_key, name="Jane Recruiter", email="jane@acme.com", phone="555-1234"),
    )

    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    item = next(i for i in workflow["archivedLeads"] if i["normalizedKey"] == lead.normalized_key)
    assert item["recruiterName"] == "Jane Recruiter"
    assert item["recruiterEmail"] == "jane@acme.com"
    assert item["recruiterPhone"] == "555-1234"


def test_duplicate_count_surfaces_on_survivor_wherever_it_appears(tmp_path: Path):
    """A survivor lead should show its duplicateCount in whatever stage it
    naturally lands in (not only once it's archived) — added 2026-08-17 so
    "how do I see duplicates of the lead I'm looking at right now" works
    from Decide/apply, not just the dedicated Duplicate leads folder."""
    conn = connect(tmp_path / "leads.db")
    survivor = JobLead(
        company="NeoTek",
        title="AWS AI Engineer",
        source_message_id="m-neo",
        source_label="linkedin_message",
        jd_text="python aws sagemaker",
        match_pct=88.0,
        verdict="pursue",
    )
    upsert_lead(conn, survivor)
    conn.execute(
        "UPDATE job_leads SET llm_verdict = ?, llm_match_pct = ? WHERE normalized_key = ?",
        ("review", 52.0, survivor.normalized_key),
    )
    conn.commit()
    dup = JobLead(
        company="Department of Medicaid",
        title="AWS AI Engineer",
        source_message_id="m-dom",
        source_label="single-jd",
    )
    upsert_lead(conn, dup)
    mark_duplicate(conn, dup.normalized_key, duplicate_of_key=survivor.normalized_key)

    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    needs = workflow["stages"]["decideApply"]["needsDecision"]
    hit = next(i for i in needs if i.get("normalizedKey") == survivor.normalized_key)
    assert hit["duplicateCount"] == 1
    assert hit["duplicateKeys"] == [dup.normalized_key]


def test_applied_or_beyond_lead_still_appears_in_archived_leads(tmp_path: Path):
    """A survivor lead that's since moved past the apply gate (status
    "applied"/"interviewing"/etc.) is absent from every clarify/send_resume/
    wait_schedule/decide_apply bucket — added 2026-08-17 after a duplicate's
    "Go to this lead" link hit a dead end for exactly this case: the
    survivor wasn't in the active funnel, and (before this test/fix) wasn't
    in archivedLeads either, so nothing in the whole payload could name it
    as a real, linkable row."""
    conn = connect(tmp_path / "leads.db")
    survivor = JobLead(
        company="Upstart", title="Sr Software Engineer - Lending Platform", source_message_id="m1", source_label="single-jd"
    )
    upsert_lead(conn, survivor)
    from job_tracker.pipeline.store import advance_status

    advance_status(conn, survivor.normalized_key, "applied")

    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    for bucket in workflow["stages"]["decideApply"].values():
        assert all(i["normalizedKey"] != survivor.normalized_key for i in bucket)

    archived = workflow["archivedLeads"]
    hit = next(i for i in archived if i["normalizedKey"] == survivor.normalized_key)
    assert hit["status"] == "applied"


def test_recruiting_gmail_message_url_pins_authuser():
    from job_tracker.pipeline.pending_workflow import recruiting_gmail_message_url

    url = recruiting_gmail_message_url("19fafc5dddc2baa5")
    assert "accounts.google.com/AccountChooser" in url
    assert "shawnbecker.recruiting" in url
    assert "19fafc5dddc2baa5" in url
    assert "#all/19fafc5dddc2baa5" in url or "%23all%2F19fafc5dddc2baa5" in url
    assert recruiting_gmail_message_url("imap:<foo@bar>") == ""
    assert recruiting_gmail_message_url("") == ""


def _ready_lead_with_package(conn, tmp_path: Path, *, company: str, title: str, pct: float = 78.0):
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}",
        source_label="linkedin_message",
        jd_text="python aws",
        match_pct=pct,
        verdict="pursue",
    )
    upsert_lead(conn, lead)
    seen = (NOW - timedelta(days=20)).isoformat()
    conn.execute(
        "UPDATE job_leads SET first_seen = ?, last_seen = ? WHERE normalized_key = ?",
        (seen, seen, lead.normalized_key),
    )
    conn.commit()
    pkg = tmp_path / company / title.replace(" ", "_")
    pkg.mkdir(parents=True)
    (pkg / f"Shawn_Becker_Resume_{company}.docx").write_bytes(b"x")
    (pkg / f"Shawn_Becker_Cover_Letter_{company}.docx").write_bytes(b"x")
    entry = {
        "normalizedKey": lead.normalized_key,
        "company": company,
        "title": title,
        "ageDays": 20,
        "matchPct": pct,
        "applyUrl": "",
        "folderPath": str(pkg),
        "directRecruiter": None,
    }
    return lead, entry


def test_recruiter_pitch_with_ready_package_goes_to_send_resume(tmp_path: Path):
    """An InMail pitch plus a built package is a send-it task, even without a résumé ask
    and after the pitch has aged out of Clarify's 14-day reply window."""
    conn = connect(tmp_path / "leads.db")
    lead, entry = _ready_lead_with_package(conn, tmp_path, company="Mastech", title="Software Engineer")
    add_job_contact(conn, JobContact(job_key=lead.normalized_key, name="Yatharth Singh", role="recruiter"))
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="Software Engineering Opportunity | Contract-to-hire",
            occurred_at=(NOW - timedelta(days=20)).isoformat(),
            body_text="Hi Shawn, I have a contract-to-hire Software Engineer role you'd be a fit for.",
        ),
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    data["ready_to_apply"] = [entry]
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    hit = next(i for i in workflow["stages"]["sendResume"] if i["normalizedKey"] == lead.normalized_key)
    assert hit["resumeRequested"] is False
    assert hit["todayTier"] == TIER_SEND_PACKAGE
    assert hit["todayLabel"] == TODAY_TIERS[TIER_SEND_PACKAGE]
    assert "Yatharth Singh" in hit["nextAction"]


def test_mark_package_sent_leaves_send_resume_after_resume_ask(tmp_path: Path):
    """A résumé ask kept the lead in Send résumé even after Mark package sent;
    a newer ask brings it back out of Wait (Clarify wins while it's unanswered)."""
    from job_tracker.pipeline.store import mark_package_sent

    conn = connect(tmp_path / "leads.db")
    lead, entry = _ready_lead_with_package(conn, tmp_path, company="Esolutions", title="AI Engineer")
    key = lead.normalized_key
    add_job_contact(conn, JobContact(job_key=key, name="Atul Bisen", role="recruiter"))

    def ask(days_ago: int, mid: str) -> None:
        add_job_conversation(
            conn,
            JobConversation(
                job_key=key,
                message_id=mid,
                direction="inbound",
                summary="Right To Represent (RTR)",
                occurred_at=(NOW - timedelta(days=days_ago)).isoformat(),
                body_text="Please share your updated resume along with Visa and DL.",
            ),
        )

    def stages() -> dict:
        data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
        data["ready_to_apply"] = [entry]
        return build_workflow_payload(
            data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
        )["stages"]

    ask(3, "ask-1")
    assert any(i["normalizedKey"] == key for i in stages()["sendResume"])

    mark_package_sent(conn, key, when=(NOW - timedelta(days=1)).isoformat())
    after = stages()
    assert not any(i["normalizedKey"] == key for i in after["sendResume"])
    assert any(i["normalizedKey"] == key for i in after["waitSchedule"])

    ask(0, "ask-2")
    again = stages()
    assert any(i["normalizedKey"] == key for i in again["clarify"] + again["sendResume"])
    assert not any(i["normalizedKey"] == key for i in again["waitSchedule"])
    conn.close()


def test_named_contact_without_a_message_stays_in_apply(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead, entry = _ready_lead_with_package(conn, tmp_path, company="Weave", title="Platform Engineer")
    add_job_contact(conn, JobContact(job_key=lead.normalized_key, name="Hiring Team", role="recruiter"))
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    data["ready_to_apply"] = [{**entry, "applyUrl": "https://jobs.ashbyhq.com/weave/1"}]
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    assert not workflow["stages"]["sendResume"]
    hit = next(
        i for i in workflow["stages"]["decideApply"]["readyToApply"] if i["normalizedKey"] == lead.normalized_key
    )
    assert hit["todayTier"] == TIER_APPLY


def test_ready_package_without_an_apply_link_is_not_apply_directly(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead, entry = _ready_lead_with_package(conn, tmp_path, company="Anrok", title="Software Engineer")
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    data["ready_to_apply"] = [entry]
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    decide = workflow["stages"]["decideApply"]
    assert not decide["readyToApply"]
    hit = next(i for i in decide["needsDecisionForced"] if i["normalizedKey"] == lead.normalized_key)
    assert hit["todayTier"] == TIER_DECIDE
    assert "no apply link" in hit["nextAction"]


def test_silent_interviewing_lead_surfaces_as_probably_dead(tmp_path: Path):
    """Marked interviewing, no wait clock, nothing for 100 days — was on no list at all."""
    from job_tracker.pipeline.store import advance_status

    conn = connect(tmp_path / "leads.db")
    lead = JobLead(
        company="Quantum World",
        title="NodeJS Lead",
        source_message_id="m-qw",
        source_label="manual",
        jd_text="node aws",
        match_pct=0.0,
        verdict="review",
    )
    upsert_lead(conn, lead)
    long_ago = (NOW - timedelta(days=100)).isoformat()
    advance_status(conn, lead.normalized_key, "interviewing", when=long_ago, force=True)
    conn.execute(
        "UPDATE job_leads SET first_seen = ?, last_seen = ?, awaiting_response_since = NULL WHERE normalized_key = ?",
        (long_ago, long_ago, lead.normalized_key),
    )
    conn.commit()
    add_job_contact(conn, JobContact(job_key=lead.normalized_key, name="Sachin Ladhad", role="recruiter"))
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            channel="calendar",
            summary="Meeting invite",
            occurred_at=long_ago,
            body_text="Interview invite",
        ),
        awaiting_response=False,
    )
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    hit = next(i for i in workflow["stages"]["waitSchedule"] if i["normalizedKey"] == lead.normalized_key)
    assert hit["staleActive"] is True
    assert hit["waitingDays"] == 100
    assert hit["todayTier"] == TIER_DEAD
    assert "Still marked interviewing" in hit["nextAction"]
    assert hit["draftReply"]


def test_still_active_covers_applied_and_reopened_but_not_accepted(tmp_path: Path):
    from job_tracker.pipeline.store import advance_status

    conn = connect(tmp_path / "leads.db")
    long_ago = (NOW - timedelta(days=60)).isoformat()
    keys = {}
    for status in ("applied", "reopened", "accepted"):
        lead = JobLead(
            company=f"Co {status}",
            title="Data Engineer",
            source_message_id=f"m-{status}",
            source_label="manual",
            jd_text="python aws",
            match_pct=0.0,
            verdict="review",
        )
        upsert_lead(conn, lead)
        advance_status(conn, lead.normalized_key, status, when=long_ago, force=True)
        conn.execute(
            "UPDATE job_leads SET first_seen = ?, last_seen = ?, awaiting_response_since = NULL "
            "WHERE normalized_key = ?",
            (long_ago, long_ago, lead.normalized_key),
        )
        keys[status] = lead.normalized_key
    conn.commit()
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    conn.close()

    rows = {i["normalizedKey"]: i for i in workflow["stages"]["waitSchedule"]}
    assert rows[keys["applied"]]["staleActive"] is True
    assert "Still marked applied" in rows[keys["applied"]]["nextAction"]
    reopened = rows[keys["reopened"]]
    assert reopened["reopened"] is True and reopened["staleActive"] is False
    assert reopened["todayTier"] == TIER_LIVE
    assert "Reopened" in reopened["nextAction"]
    assert keys["accepted"] not in rows


def test_today_order_ranks_across_stages():
    from job_tracker.pipeline.pending_workflow import annotate_today_order

    clarify = [{"normalizedKey": "c", "replyDue": True, "unansweredDays": 4}]
    send = [
        {"normalizedKey": "s-ask", "resumeRequested": True, "ageDays": 2},
        {"normalizedKey": "s-pitch", "resumeRequested": False, "matchPct": 78, "ageDays": 20},
    ]
    wait = [
        {"normalizedKey": "w-live", "followUpDue": True, "waitingDays": 25, "status": "following_up"},
        {"normalizedKey": "w-applied", "followUpDue": True, "waitingDays": 12, "status": "applied"},
        {"normalizedKey": "w-dead", "followUpDue": True, "waitingDays": 88, "status": "applied"},
        {"normalizedKey": "w-stale", "followUpDue": True, "waitingDays": 102, "staleActive": True},
        {"normalizedKey": "w-quiet", "followUpDue": False, "waitingDays": 0},
        {"normalizedKey": "w-interview", "followUpDue": False, "waitingDays": 5, "status": "interviewing"},
    ]
    decide = {
        "readyToApply": [
            {"normalizedKey": "a-73", "matchPct": 73, "ageDays": 93},
            {"normalizedKey": "a-80", "matchPct": 80, "ageDays": 92},
        ],
        "needsDecision": [{"normalizedKey": "d", "matchPct": 90, "ageDays": 1}],
    }
    annotate_today_order(clarify=clarify, send_resume=send, wait_schedule=wait, decide_apply=decide)

    every = [*clarify, *send, *wait, *decide["readyToApply"], *decide["needsDecision"]]
    order = [i["normalizedKey"] for i in sorted(every, key=lambda i: i["todayRank"])]
    assert order == [
        "w-interview", "a-80", "a-73", "s-ask", "s-pitch", "c", "w-live", "w-applied", "d", "w-quiet",
        "w-dead", "w-stale",
    ]
    assert {i["todayLabel"] for i in wait if i["normalizedKey"] in ("w-dead", "w-stale")} == {
        "Probably dead — check in or close"
    }


def test_today_order_puts_a_reply_to_shawn_ahead_of_a_new_pitch():
    from job_tracker.pipeline.pending_workflow import annotate_today_order

    clarify = [
        {"normalizedKey": "cold-direct", "replyDue": True, "unansweredDays": 0, "matchPct": 95},
        {"normalizedKey": "answered", "replyDue": True, "unansweredDays": 3, "matchPct": 10, "theirReply": True},
    ]
    annotate_today_order(
        clarify=clarify, send_resume=[], wait_schedule=[], decide_apply={},
        direct_keys=frozenset({"cold-direct"}),
    )
    order = [i["normalizedKey"] for i in sorted(clarify, key=lambda i: i["todayRank"])]
    assert order == ["answered", "cold-direct"]
    assert clarify[1]["todayTier"] == clarify[0]["todayTier"]


def test_today_order_puts_direct_recruiter_outreach_first_within_its_tier():
    from job_tracker.pipeline.pending_workflow import annotate_today_order

    clarify = [
        {"normalizedKey": "overdue", "replyDue": True, "unansweredDays": 9},
        {"normalizedKey": "direct", "replyDue": False, "unansweredDays": 0},
    ]
    wait = [{"normalizedKey": "direct-wait", "followUpDue": False, "waitingDays": 0}]
    annotate_today_order(
        clarify=clarify, send_resume=[], wait_schedule=wait, decide_apply={},
        direct_keys=frozenset({"direct", "direct-wait"}),
    )
    order = [i["normalizedKey"] for i in sorted([*clarify, *wait], key=lambda i: i["todayRank"])]
    assert order == ["direct", "overdue", "direct-wait"]


def test_today_order_puts_lower_priority_cards_last_within_their_tier():
    from job_tracker.pipeline.pending_workflow import annotate_today_order

    clarify = [
        {"normalizedKey": "data-direct-answered", "replyDue": True, "matchPct": 95, "theirReply": True},
        {"normalizedKey": "plain", "replyDue": True, "matchPct": 10},
        {"normalizedKey": "data-plain", "replyDue": True, "matchPct": 99},
    ]
    wait = [{"normalizedKey": "waiting", "followUpDue": False, "waitingDays": 0}]
    annotate_today_order(
        clarify=clarify, send_resume=[], wait_schedule=wait, decide_apply={},
        direct_keys=frozenset({"data-direct-answered"}),
        lower_priority=lambda item: item["normalizedKey"].startswith("data-"),
    )

    order = [i["normalizedKey"] for i in sorted([*clarify, *wait], key=lambda i: i["todayRank"])]
    # Last in its own tier, however strong; still ahead of the next tier.
    assert order == ["plain", "data-direct-answered", "data-plain", "waiting"]
    assert len({i["todayTier"] for i in clarify}) == 1
    assert [i["lowerPriority"] for i in clarify] == [True, False, True]
    assert wait[0]["lowerPriority"] is False


def test_today_order_without_a_lower_priority_rule_lowers_nothing():
    from job_tracker.pipeline.pending_workflow import annotate_today_order

    clarify = [
        {"normalizedKey": "a", "title": "Senior Data Engineer", "replyDue": True, "matchPct": 90},
        {"normalizedKey": "b", "title": "Software Engineer", "replyDue": True, "matchPct": 10},
    ]
    annotate_today_order(clarify=clarify, send_resume=[], wait_schedule=[], decide_apply={})

    assert [i["normalizedKey"] for i in sorted(clarify, key=lambda i: i["todayRank"])] == ["a", "b"]
    assert [i["lowerPriority"] for i in clarify] == [False, False]


def _lower_rule(monkeypatch, rule):
    from job_tracker.pipeline import pending_workflow

    monkeypatch.setattr(pending_workflow, "load_framework", lambda path: {"lower_priority": rule})


def test_lower_priority_check_reads_titles_subjects_and_role_families(tmp_path, monkeypatch):
    from job_tracker.pipeline.pending_workflow import lower_priority_check

    _lower_rule(monkeypatch, {"role_families": ["Data"], "title_patterns": [r"\bdata\s+engineer", r"\bsnowflake\b"]})
    conn = connect(tmp_path / "leads.db")
    conn.execute(
        "INSERT INTO lead_skill_extractions (job_key, input_hash, extracted_at, role_family) VALUES (?, ?, ?, ?)",
        ("acme::software developer", "h1", "2026-12-01T00:00:00+00:00", "data"),
    )
    conn.execute(
        "INSERT INTO lead_skill_extractions (job_key, input_hash, extracted_at, role_family) VALUES (?, ?, ?, ?)",
        ("beta::software engineer", "h2", "2026-12-01T00:00:00+00:00", "full_stack"),
    )
    check = lower_priority_check(conn)

    assert check({"normalizedKey": "x", "title": "Senior Data Engineer"})
    assert check({"normalizedKey": "y", "title": "Role TBD", "subject": "Hiring for a SNOWFLAKE contract"})
    assert check({"normalizedKey": "acme::software developer", "title": "Software Developer"})
    assert not check({"normalizedKey": "beta::software engineer", "title": "Software Engineer"})
    assert not check({"title": None, "subject": None})


def test_lower_priority_check_with_no_rule_or_a_broken_one_lowers_nothing(tmp_path, monkeypatch):
    from job_tracker.pipeline import pending_workflow
    from job_tracker.pipeline.pending_workflow import lower_priority_check

    conn = connect(tmp_path / "leads.db")
    card = {"normalizedKey": "x", "title": "Senior Data Engineer"}

    _lower_rule(monkeypatch, None)
    assert not lower_priority_check(conn)(card)
    _lower_rule(monkeypatch, {"role_families": [], "title_patterns": [" "]})
    assert not lower_priority_check(conn)(card)
    _lower_rule(monkeypatch, {"title_patterns": ["("]})  # not a valid pattern
    assert not lower_priority_check(conn)(card)

    def boom(path):
        raise OSError("no framework file")

    monkeypatch.setattr(pending_workflow, "load_framework", boom)
    assert not lower_priority_check(conn)(card)


def test_shipped_framework_lowers_data_engineering_titles_only(tmp_path):
    from job_tracker.pipeline.pending_workflow import lower_priority_check

    check = lower_priority_check(connect(tmp_path / "leads.db"))

    for title in ("Senior Data Engineer", "Data Architect", "ETL Developer", "Analytics Engineer",
                  "Snowflake Cortex Contract", "Databricks Engineer", "AI Full Stack Data Engineer"):
        assert check({"title": title}), title
    for title in ("Senior Software Engineer", "Full Stack Engineer", "Machine Learning Engineer",
                  "Senior AI Engineer", "Software Engineer, Database Internals"):
        assert not check({"title": title}), title


def test_today_order_boosts_fresh_inbound_above_interviewing():
    """CARD-21: new inbox/LinkedIn mail outranks every other tier for N hours."""
    from datetime import datetime, timedelta, timezone

    from job_tracker.pipeline.pending_workflow import TIER_NEW, annotate_today_order

    now = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)
    clarify = [
        {
            "normalizedKey": "fresh-mail",
            "replyDue": True,
            "unansweredDays": 0,
            "lastInboundAt": (now - timedelta(hours=1)).isoformat(),
        }
    ]
    wait = [
        {
            "normalizedKey": "interview",
            "followUpDue": False,
            "waitingDays": 2,
            "status": "interviewing",
            "firstSeenAt": (now - timedelta(days=20)).isoformat(),
            "lastInboundAt": (now - timedelta(days=5)).isoformat(),
        }
    ]
    annotate_today_order(
        clarify=clarify,
        send_resume=[],
        wait_schedule=wait,
        decide_apply={},
        now=now,
        fresh_hours=24,
    )
    order = [i["normalizedKey"] for i in sorted([*clarify, *wait], key=lambda i: i["todayRank"])]
    assert order == ["fresh-mail", "interview"]
    assert clarify[0]["todayTier"] == TIER_NEW
    assert clarify[0]["newMessage"] is True
    assert clarify[0]["todayLabel"] == "New message — just in"
    assert wait[0].get("newMessage") is not True


def test_today_order_fresh_boost_expires_after_window():
    from datetime import datetime, timedelta, timezone

    from job_tracker.pipeline.pending_workflow import TIER_NEW, TIER_REPLY, annotate_today_order

    now = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)
    clarify = [
        {
            "normalizedKey": "stale-mail",
            "replyDue": True,
            "unansweredDays": 1,
            "lastInboundAt": (now - timedelta(hours=25)).isoformat(),
        }
    ]
    annotate_today_order(
        clarify=clarify,
        send_resume=[],
        wait_schedule=[],
        decide_apply={},
        now=now,
        fresh_hours=24,
    )
    assert clarify[0]["todayTier"] == TIER_REPLY
    assert clarify[0].get("newMessage") is not True
    assert clarify[0]["todayTier"] != TIER_NEW


def test_today_order_fresh_unmatched_uses_detected_at():
    from datetime import datetime, timedelta, timezone

    from job_tracker.pipeline.pending_workflow import TIER_NEW, annotate_today_order

    now = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)
    clarify = [
        {
            "kind": "unmatched",
            "replyDue": True,
            "unansweredDays": 0,
            "detectedAt": (now - timedelta(minutes=20)).isoformat(),
        }
    ]
    decide = {
        "readyToApply": [
            {
                "normalizedKey": "old-ready",
                "matchPct": 99,
                "ageDays": 2,
                "firstSeenAt": (now - timedelta(days=2)).isoformat(),
            }
        ]
    }
    annotate_today_order(
        clarify=clarify,
        send_resume=[],
        wait_schedule=[],
        decide_apply=decide,
        now=now,
        fresh_hours=24,
    )
    assert clarify[0]["todayTier"] == TIER_NEW
    assert clarify[0]["todayRank"] < decide["readyToApply"][0]["todayRank"]


def test_today_order_fresh_card_waiting_on_them_is_not_a_new_message():
    """CARD-21: the top tier never tells Shawn to wait."""
    from datetime import datetime, timedelta, timezone

    from job_tracker.pipeline.pending_workflow import (
        TIER_DEAD,
        TIER_FOLLOW_UP,
        TIER_NEW,
        TIER_WAITING,
        annotate_today_order,
    )

    now = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(hours=2)).isoformat()
    clarify = [{"normalizedKey": "reply-me", "replyDue": True, "unansweredDays": 0, "lastInboundAt": fresh}]
    wait = [
        {"normalizedKey": "just-applied", "followUpDue": False, "waitingDays": 0, "status": "applied", "firstSeenAt": fresh},
        {"normalizedKey": "stale", "staleActive": True, "waitingDays": 50, "status": "applied", "lastInboundAt": fresh},
        {"normalizedKey": "due", "followUpDue": True, "waitingDays": 8, "status": "applied", "lastInboundAt": fresh},
    ]
    annotate_today_order(
        clarify=clarify, send_resume=[], wait_schedule=wait, decide_apply={}, now=now, fresh_hours=24
    )
    tiers = {i["normalizedKey"]: i["todayTier"] for i in [*clarify, *wait]}
    assert tiers["reply-me"] == TIER_NEW
    assert tiers["just-applied"] == TIER_WAITING
    assert tiers["stale"] == TIER_DEAD
    assert wait[0].get("newMessage") is not True
    # A follow-up that is due is Shawn's move, so a fresh one still leads.
    assert tiers["due"] == TIER_NEW != TIER_FOLLOW_UP
    assert clarify[0]["todayRank"] < wait[0]["todayRank"]


def test_today_order_fresh_posting_nobody_sent_is_not_a_new_message():
    """CARD-21: a job-alert posting is new, but nobody wrote to Shawn."""
    from datetime import datetime, timedelta, timezone

    from job_tracker.pipeline.pending_workflow import TIER_APPLY, TIER_DECIDE, TIER_NEW, annotate_today_order

    now = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(hours=3)).isoformat()
    decide = {
        "jdUnresolved": [{"normalizedKey": "alert", "hasRecruiter": False, "recruiterName": "", "firstSeenAt": fresh}],
        "needsDecision": [{"normalizedKey": "pitch", "hasRecruiter": True, "firstSeenAt": fresh}],
        "readyToApply": [{"normalizedKey": "ready", "hasRecruiter": False, "firstSeenAt": fresh}],
    }
    annotate_today_order(clarify=[], send_resume=[], wait_schedule=[], decide_apply=decide, now=now, fresh_hours=24)
    assert decide["jdUnresolved"][0]["todayTier"] == TIER_DECIDE
    assert decide["jdUnresolved"][0].get("newMessage") is not True
    assert decide["needsDecision"][0]["todayTier"] == TIER_NEW
    # A package that has just become ready is Shawn's move: it still leads.
    assert decide["readyToApply"][0]["todayTier"] == TIER_NEW != TIER_APPLY


def test_call_logged_lead_channel_is_sms_not_email():
    from job_tracker.pipeline.pending_workflow import _channel_from_addresses

    assert _channel_from_addresses(source_label="call") == "sms"
    assert _channel_from_addresses(source_label="call", from_address="k@ngt.example") == "email"
    assert _channel_from_addresses(source_label="") == "email"


# --- LIFE-8 / CARD-18 / CARD-19: a personal recruiter message stays visible ---


def _personal_lead(
    conn,
    *,
    company: str = "Northwind",
    title: str = "Data Engineer",
    source_label: str = "linkedin_message",
    verdict: str = "review",
    direct: bool | None = None,
    recruiter: bool = True,
) -> str:
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}",
        source_label=source_label,
        jd_text="python aws",
        match_pct=10.0,
        verdict=verdict,
        direct_recruiter_outreach=direct,
    )
    upsert_lead(conn, lead)
    if recruiter:
        add_job_contact(
            conn, JobContact(job_key=lead.normalized_key, name="Pat Example", email="pat@staffing.example")
        )
    return lead.normalized_key


def _say(
    conn,
    key: str,
    *,
    days_ago: float = 2,
    direction: str = "inbound",
    channel: str = "email",
    summary: str = "A role you may like",
    body: str = "Hi Shawn, I have a role for you. Can we talk this week?",
    message_id: str | None = None,
    contact_id: int | None = None,
    at: str | None = None,
) -> None:
    when = at or (NOW - timedelta(days=days_ago)).isoformat()
    add_job_conversation(
        conn,
        JobConversation(
            job_key=key,
            contact_id=contact_id,
            message_id=f"{direction}-{key}-{when}" if message_id is None else message_id,
            channel=channel,
            direction=direction,
            summary=summary,
            occurred_at=when,
            body_text=body,
        ),
    )


def _clarify_card(conn, tmp_path: Path, key: str) -> dict | None:
    data = render_pending_actions.render(conn, output_root=tmp_path, now=NOW)
    workflow = build_workflow_payload(
        data, conn=conn, age_days_fn=render_pending_actions._age_days, now=NOW, output_root=tmp_path
    )
    return next((i for i in workflow["stages"]["clarify"] if i.get("normalizedKey") == key), None)


def _skip(conn, key: str, *, days_ago: float) -> None:
    from job_tracker.pipeline.store import advance_status

    advance_status(conn, key, "skipped", when=(NOW - timedelta(days=days_ago)).isoformat(), force=True)


def test_personal_message_is_unanswered_until_shawn_writes(tmp_path: Path):
    from job_tracker.pipeline.pending_workflow import unanswered_personal_message

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn)
    _say(conn, key, days_ago=3, summary="First pitch")
    _say(conn, key, days_ago=1, summary="Second note")
    assert unanswered_personal_message(conn, key)["summary"] == "Second note"

    _say(conn, key, days_ago=0.5, direction="outbound", summary="Reply")
    assert unanswered_personal_message(conn, key) is None
    conn.close()


def test_personal_message_compares_times_not_strings(tmp_path: Path):
    """TURN-3: 10:00-06:00 is later than 15:00Z, though it sorts earlier as text."""
    from job_tracker.pipeline.pending_workflow import unanswered_personal_message

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn)
    _say(conn, key, direction="outbound", at="2026-08-05T15:00:00+00:00")
    _say(conn, key, at="2026-08-05T10:00:00-06:00")
    assert unanswered_personal_message(conn, key) is not None
    conn.close()


def test_job_board_mail_is_not_a_personal_message(tmp_path: Path):
    from job_tracker.pipeline.pending_workflow import unanswered_personal_message

    conn = connect(tmp_path / "leads.db")
    # Alert mail on a digest lead reads as "human" to the looser rule.
    digest = _personal_lead(conn, company="BoardCo", source_label="multi-jd-in-body")
    _say(conn, digest, summary="Data Engineer at BoardCo", body="Data Engineer\nBoardCo\nRemote")
    assert unanswered_personal_message(conn, digest) is None

    # The same lead with a LinkedIn message on it is personal.
    _say(conn, digest, days_ago=1, channel="linkedin", summary="Quick question")
    assert unanswered_personal_message(conn, digest)["summary"] == "Quick question"

    # A digest or an auto-acknowledgement on a personal lead does not count.
    stub = _personal_lead(conn, company="Stubly")
    _say(conn, stub, summary="New jobs for you", body="Jobs matching your profile")
    _say(conn, stub, days_ago=1, summary="Thank you for applying", body="We received your application.")
    assert unanswered_personal_message(conn, stub) is None

    # Nor does a hand-entered status note.
    manual = _personal_lead(conn, company="Handmade", direct=True, source_label="manual")
    _say(conn, manual, summary="status: still_waiting", body="", message_id="")
    assert unanswered_personal_message(conn, manual) is None
    conn.close()


def test_direct_outreach_lead_ignores_job_alert_senders(tmp_path: Path):
    from job_tracker.pipeline.pending_workflow import unanswered_personal_message

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn, company="Alertly", source_label="link-only-digest", direct=True)
    alerts = add_job_contact(
        conn, JobContact(job_key=key, email="jobalerts-noreply@linkedin.com", role="other")
    )
    relay = add_job_contact(conn, JobContact(job_key=key, email="hit-reply@linkedin.com", role="other"))
    _say(conn, key, days_ago=1, summary="Senior Engineer at Alertly", body="", contact_id=alerts)
    assert unanswered_personal_message(conn, key) is None

    # LinkedIn's message relay carries a member's own message.
    _say(conn, key, days_ago=2, summary="Pat sent you a message", contact_id=relay)
    assert unanswered_personal_message(conn, key)["summary"] == "Pat sent you a message"
    conn.close()


def test_personal_message_needs_a_human_recruiter_on_file(tmp_path: Path):
    from job_tracker.pipeline.pending_workflow import unanswered_personal_message

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn, recruiter=False)
    _say(conn, key)
    assert unanswered_personal_message(conn, key) is None
    assert unanswered_personal_message(conn, "no::such-lead") is None
    conn.close()


def test_pass_verdict_skips_unless_a_personal_message_is_unanswered(tmp_path: Path):
    from job_tracker.pipeline.pending_workflow import PASS_KEPT_NOTE, skip_on_pass_verdict

    conn = connect(tmp_path / "leads.db")
    digest = _personal_lead(conn, company="BoardCo", source_label="single-jd")
    _say(conn, digest)
    assert skip_on_pass_verdict(conn, digest) is True

    personal = _personal_lead(conn)
    _say(conn, personal)
    assert skip_on_pass_verdict(conn, personal) is False
    assert skip_on_pass_verdict(conn, personal) is False  # a second pass adds no second note

    rows = {
        r["normalized_key"]: r
        for r in conn.execute("SELECT normalized_key, status, notes FROM job_leads")
    }
    conn.close()
    assert rows[digest]["status"] == "skipped"
    assert rows[personal]["status"] == "new"
    assert (rows[personal]["notes"] or "").count(PASS_KEPT_NOTE) == 1


def test_low_match_lead_with_a_personal_message_has_a_clarify_card(tmp_path: Path):
    """CARD-18: only the low-match loop reaches a pursued lead with no reply yet."""
    from job_tracker.pipeline.store import advance_status

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn, source_label="email", verdict="pass")
    advance_status(conn, key, "pursued")
    _say(conn, key, days_ago=3)
    card = _clarify_card(conn, tmp_path, key)
    conn.close()

    assert card is not None
    assert card["lowMatch"] is True
    assert card["replyDue"] is True
    assert card["replyId"] == f"low-match:{key}"
    assert "Low match: the score says pass." in card["nextAction"]
    assert card["draftReply"]


def test_low_match_card_follows_the_first_touch_age_limit(tmp_path: Path):
    from job_tracker.pipeline.store import advance_status

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn, source_label="email", verdict="pass")
    advance_status(conn, key, "pursued")
    _say(conn, key, days_ago=20)
    assert _clarify_card(conn, tmp_path, key) is None
    conn.close()


def test_card_on_a_lead_that_is_not_pass_is_not_marked_low_match(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn, verdict="review")
    _say(conn, key, days_ago=3)
    _say(conn, key, days_ago=2, direction="outbound")
    _say(conn, key, days_ago=1, summary="Following up")
    card = _clarify_card(conn, tmp_path, key)
    conn.close()

    assert card is not None
    assert not card.get("lowMatch")
    assert "Low match" not in card["nextAction"]


def test_personal_message_after_skip_brings_back_a_card(tmp_path: Path):
    """CARD-19: the lead was skipped (not declined), then the recruiter wrote."""
    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn, verdict="pass")
    _say(conn, key, days_ago=12, summary="First pitch")
    _skip(conn, key, days_ago=10)
    assert _clarify_card(conn, tmp_path, key) is None  # nothing new since the skip

    _say(conn, key, days_ago=2, summary="Are you still interested?")
    card = _clarify_card(conn, tmp_path, key)
    status = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()["status"]
    conn.close()

    assert card is not None
    assert card["afterSkip"] is True
    assert card["replyId"] == f"after-skip:{key}"
    assert card["subject"] == "Are you still interested?"
    assert card["unansweredDays"] == 2
    assert card["lowMatch"] is True
    assert "after this lead was skipped" in card["nextAction"]
    assert card["nextAction"].startswith("YOUR ACTION: Low match: the score says pass. ")
    assert not card.get("postDecline")
    assert status == "skipped"  # the card does not reopen the lead


def test_after_skip_card_goes_away_when_answered_or_old(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    answered = _personal_lead(conn, company="Answered")
    _skip(conn, answered, days_ago=10)
    _say(conn, answered, days_ago=3)
    _say(conn, answered, days_ago=1, direction="outbound", summary="Marked replied")

    old = _personal_lead(conn, company="Oldco")
    _skip(conn, old, days_ago=60)
    _say(conn, old, days_ago=40)

    assert _clarify_card(conn, tmp_path, answered) is None
    assert _clarify_card(conn, tmp_path, old) is None
    conn.close()


def test_after_skip_card_leaves_out_duplicates_and_job_alerts(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    survivor = _personal_lead(conn, company="Survivor")
    duplicate = _personal_lead(conn, company="Copy")
    mark_duplicate(
        conn, duplicate, duplicate_of_key=survivor, when=(NOW - timedelta(days=10)).isoformat()
    )
    _say(conn, duplicate, days_ago=2)

    digest = _personal_lead(conn, company="BoardCo", source_label="multi-jd-in-body")
    _skip(conn, digest, days_ago=10)
    _say(conn, digest, days_ago=2, summary="Data Engineer at BoardCo", body="Data Engineer\nBoardCo")

    assert _clarify_card(conn, tmp_path, duplicate) is None
    assert _clarify_card(conn, tmp_path, digest) is None
    conn.close()


def test_declined_lead_keeps_the_post_decline_card(tmp_path: Path):
    """LIFE-3 owns declined leads; CARD-19 does not add a second kind of card."""
    from job_tracker.pipeline.decline import DECLINE_REASONS, record_decline

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn)
    _say(conn, key, days_ago=12)
    record_decline(conn, key, code=DECLINE_REASONS[0].code, when=(NOW - timedelta(days=10)).isoformat())
    _say(conn, key, days_ago=2, summary="We can raise the rate")
    card = _clarify_card(conn, tmp_path, key)
    conn.close()

    assert card is not None
    assert card["postDecline"] is True
    assert not card.get("afterSkip")


def test_one_card_update_marks_a_low_match(tmp_path: Path):
    from job_tracker.pipeline.lead_card_cache import build_one_lead_card

    conn = connect(tmp_path / "leads.db")
    key = _personal_lead(conn, verdict="pass")
    _say(conn, key, days_ago=1)
    card = build_one_lead_card(conn, key, now=NOW)
    conn.close()

    assert card["lowMatch"] is True
    assert "Low match: the score says pass." in card["nextAction"]
