"""The quoted thread under a reply (REQUIREMENTS DRAFT-12)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from job_tracker.cli.export_communications import clean_body_for_quote
from job_tracker.pipeline import reply_quote as rq
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead
from job_tracker.pipeline.pending_workflow import _is_bounce_conversation
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, upsert_lead

SIG = "Best, Shawn\nshawn.becker@spexture.com"


def _lead(conn, *, with_contact: bool = True) -> tuple[str, int | None]:
    lead = JobLead(
        company="Acme",
        title="Data Engineer",
        source_message_id="m-acme",
        source_label="linkedin_message",
        jd_text="python aws",
        match_pct=75.0,
        verdict="pursue",
    )
    upsert_lead(conn, lead)
    contact = None
    if with_contact:
        contact = add_job_contact(
            conn, JobContact(job_key=lead.normalized_key, name="Stephanie Cunningham", email="sc@acme.example", role="recruiter")
        )
    return lead.normalized_key, contact


def _msg(conn, key, contact, *, mid, when, direction="inbound", channel="linkedin", body="Hi Shawn", summary=""):
    add_job_conversation(
        conn,
        JobConversation(
            job_key=key,
            contact_id=contact if direction == "inbound" else None,
            message_id=mid,
            channel=channel,
            direction=direction,
            summary=summary,
            occurred_at=when,
            body_text=body,
        ),
    )


def _conn(tmp_path: Path):
    return connect(tmp_path / "leads.db")


def test_format_when_and_quote_lines():
    assert rq.format_when("2026-12-31T00:40:00Z") == "Wed, Dec 30, 2026 at 5:40 PM MST"
    assert rq.format_when("2026-07-01T15:05:00") == "Wed, Jul 1, 2026 at 9:05 AM MDT"
    assert rq.format_when("not a time") == ""
    assert rq.quote_lines("one\n\ntwo") == "> one\n>\n> two"


def test_linkedin_reply_lists_sender_and_time_newest_first(tmp_path):
    conn = _conn(tmp_path)
    key, contact = _lead(conn)
    _msg(conn, key, contact, mid="li-1", when="2026-12-21T18:11:00Z", body="First pitch")
    _msg(conn, key, contact, mid="out-1", when="2026-12-22T20:44:00Z", direction="outbound", body="My answer")
    _msg(conn, key, contact, mid="inferred-reply:x", when="2026-12-23T00:00:00Z", direction="outbound")
    _msg(conn, key, contact, mid="li-2", when="2026-12-31T00:40:00Z", body="The range is fine")

    quote = rq.reply_quote(conn, key, channel="linkedin", sender_name="Stephanie")
    assert quote == (
        "In reply to:\n"
        "> Stephanie Cunningham — Wed, Dec 30, 2026 at 5:40 PM MST\n"
        "> Shawn Becker — Tue, Dec 22, 2026 at 1:44 PM MST\n"
        "> Stephanie Cunningham — Mon, Dec 21, 2026 at 11:11 AM MST"
    )
    # Never the message text.
    assert "range" not in quote and "pitch" not in quote


def test_nothing_is_quoted_when_shawn_wrote_last_or_nobody_wrote(tmp_path):
    conn = _conn(tmp_path)
    key, contact = _lead(conn)
    assert rq.reply_quote(conn, key, channel="linkedin") == ""
    _msg(conn, key, contact, mid="li-1", when="2026-12-21T18:11:00Z")
    _msg(conn, key, contact, mid="out-1", when="2026-12-22T20:44:00Z", direction="outbound")
    assert rq.reply_quote(conn, key, channel="linkedin") == ""
    assert rq.reply_quote(conn, key, channel="text") == ""
    assert rq.reply_quote(conn, "", channel="email") == ""


def test_email_reply_quotes_their_message_with_attribution(tmp_path):
    conn = _conn(tmp_path)
    key, contact = _lead(conn)
    body = "Hi Shawn,\n\nCan you talk Friday?\n\nOn Mon, someone wrote:\n> earlier text"
    _msg(conn, key, contact, mid="e-1", when="2026-12-31T00:40:00Z", channel="email", body=body)

    quote = rq.reply_quote(conn, key, channel="email", sender_name="Stephanie Cunningham", sender_email="sc@acme.example")
    head, *lines = quote.splitlines()
    assert head == "On Wed, Dec 30, 2026 at 5:40 PM MST, Stephanie Cunningham <sc@acme.example> wrote:"
    assert lines[:3] == ["> Hi Shawn,", ">", "> Can you talk Friday?"]
    assert "> > earlier text" in lines

    # A LinkedIn relay address is not shown as theirs; no name and no address says "they".
    relay = rq.reply_quote(conn, key, channel="email", sender_name="Stephanie", sender_email="x@reply.linkedin.com")
    assert relay.startswith("On Wed, Dec 30, 2026 at 5:40 PM MST, Stephanie wrote:")
    assert rq.reply_quote(conn, key, channel="email").startswith("On Wed, Dec 30, 2026 at 5:40 PM MST, they wrote:")


def test_email_quote_picks_the_named_message_and_is_capped(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    key, contact = _lead(conn)
    _msg(conn, key, contact, mid="e-1", when="2026-12-20T00:40:00Z", channel="email", body="older one " * 50)
    _msg(conn, key, contact, mid="e-2", when="2026-12-31T00:40:00Z", channel="email", body="newest")
    monkeypatch.setattr(rq, "MAX_QUOTED_CHARS", 40)

    quote = rq.reply_quote(conn, key, channel="email", sender_name="S", message_id="e-1")
    assert "older one" in quote and quote.endswith("> […]")
    assert "newest" in rq.reply_quote(conn, key, channel="email", sender_name="S", message_id="nope")


def test_email_with_no_readable_text_or_time(tmp_path):
    conn = _conn(tmp_path)
    key, contact = _lead(conn)
    _msg(conn, key, contact, mid="e-1", when="2026-12-31T00:40:00Z", channel="email", body="   ")
    assert rq.reply_quote(conn, key, channel="email", sender_name="S") == ""
    conn.execute("UPDATE job_conversations SET body_text = 'Hello', occurred_at = 'junk'")
    conn.commit()
    # Unreadable time: no "On …," and no LinkedIn line either.
    assert rq.reply_quote(conn, key, channel="email", sender_name="S") == "S wrote:\n> Hello"
    assert rq._linkedin_history(conn, key, fallback_name="S") == ""


def test_attach_reply_quote_adds_it_once_to_every_draft(tmp_path):
    conn = _conn(tmp_path)
    key, contact = _lead(conn)
    _msg(conn, key, contact, mid="li-1", when="2026-12-31T00:40:00Z")
    item = {
        "normalizedKey": key,
        "replyPlan": {"channel": "linkedin"},
        "recruiterName": "Stephanie",
        "draftReply": f"Hi Stephanie,\n\nThanks.\n\n{SIG}",
        "followupDraft": "",
        "templateDraft": "Template",
        "followupOptions": [{"text": "Option"}, {"text": ""}, "not a dict"],
    }
    rq.attach_reply_quote(item, conn)
    quote = "In reply to:\n> Stephanie Cunningham — Wed, Dec 30, 2026 at 5:40 PM MST"
    assert item["replyQuote"] == quote
    assert item["draftReply"] == f"Hi Stephanie,\n\nThanks.\n\n{SIG}\n\n{quote}"
    assert item["templateDraft"].endswith(quote)
    assert item["followupDraft"] == ""
    assert item["followupOptions"][0]["text"].endswith(quote)
    rq.attach_reply_quote(item, conn)  # a second pass does not add it again
    assert item["draftReply"].count("In reply to:") == 1


def test_attach_reply_quote_without_a_quote_or_with_a_busy_database(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    item = {"normalizedKey": "", "draftReply": "Hi"}
    rq.attach_reply_quote(item, conn)
    assert item == {"normalizedKey": "", "draftReply": "Hi", "replyQuote": ""}

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rq, "reply_quote", locked)
    item = {"normalizedKey": "k", "channel": "email", "draftReply": "Hi"}
    rq.attach_reply_quote(item, conn)
    assert item["replyQuote"] == "" and item["draftReply"] == "Hi"


def test_clean_body_for_quote_keeps_the_thread_and_drops_noise():
    body = (
        "Re: role\u200b\u200c\n"
        "Hi Shawn,<br>\n\n\n\n"
        "Call me: <a href=\"mailto:x@y.example\">x@y.example</a>\n"
        "> older quoted line\n"
        "Stephanie\n"
    )
    out = clean_body_for_quote(body, summary="Re: role")
    assert "\u200b" not in out and "<a" not in out and "<br>" not in out
    assert "> older quoted line" in out and out.rstrip().endswith("Stephanie")
    assert "\n\n\n" not in out
    assert clean_body_for_quote("") == ""


def test_bounce_notices_are_not_the_recruiter_writing():
    def row(summary, body):
        return {"summary": summary, "body_text": body, "direction": "inbound", "message_id": "m", "channel": "email"}

    bounce = row("Undelivered Mail Returned to Sender", "550 5.4.1 access denied")
    nested = row("Re: role", "Your message could not be delivered to one or more recipients.")
    real = row("Re: Data Engineer", "Hi Shawn, the delivery date for the project moved.")
    assert _is_bounce_conversation(bounce) and _is_bounce_conversation(nested)
    assert not _is_bounce_conversation(real)
