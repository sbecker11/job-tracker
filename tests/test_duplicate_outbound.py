"""One sent reply is logged once (REQUIREMENTS LOG-4)."""

from __future__ import annotations

from pathlib import Path

from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import MARKED_SENT_PREFIX, add_job_conversation, connect, upsert_lead

KEY = "artech::software engineer"
DRAFT = "Hi Priyanshu,\n\nThanks for reaching out on the Software Engineer role.\n\nBest, Shawn\nshawn.becker@spexture.com"
SENT = "RE: Artech Software Engineer " + DRAFT.replace("\n", " ") + " On Oct 21, 2026, Priyanshu wrote: > Hi Shawn ..."


def _conn(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    upsert_lead(conn, JobLead(company="Artech", title="Software Engineer", source_message_id="m1", source_label="single-jd"))
    return conn


def _outbound(message_id: str, body: str, when: str) -> JobConversation:
    return JobConversation(
        job_key=KEY, message_id=message_id, channel="email", direction="outbound",
        summary="RE: Artech Software Engineer", body_text=body, occurred_at=when,
    )


def _rows(conn):
    return conn.execute(
        "SELECT message_id, body_text FROM job_conversations WHERE job_key = ? AND direction = 'outbound'", (KEY,)
    ).fetchall()


def test_one_send_copied_into_two_mailboxes_is_logged_once(tmp_path: Path):
    conn = _conn(tmp_path)
    first = add_job_conversation(conn, _outbound("19ff66ff674e93e6", SENT, "2026-10-22T15:13:46+00:00"))
    second = add_job_conversation(conn, _outbound("19ff66f987d8eb73", SENT, "2026-10-22T15:13:47+00:00"))
    assert second == first and len(_rows(conn)) == 1


def test_marked_sent_row_takes_the_gmail_copy_id_and_body(tmp_path: Path):
    conn = _conn(tmp_path)
    marked = f"{MARKED_SENT_PREFIX}{KEY}:2026-10-22T15:10:00+00:00"
    first = add_job_conversation(conn, _outbound(marked, DRAFT, "2026-10-22T15:10:00+00:00"))
    second = add_job_conversation(conn, _outbound("1a1642c133a44756", SENT, "2026-10-22T15:13:46+00:00"))
    assert second == first
    assert [tuple(r) for r in _rows(conn)] == [("1a1642c133a44756", SENT)]


def test_marked_sent_after_the_gmail_copy_is_not_logged_again(tmp_path: Path):
    conn = _conn(tmp_path)
    first = add_job_conversation(conn, _outbound("1a1642c133a44756", SENT, "2026-10-22T15:13:46+00:00"))
    marked = f"{MARKED_SENT_PREFIX}{KEY}:2026-10-22T15:20:00+00:00"
    assert add_job_conversation(conn, _outbound(marked, DRAFT, "2026-10-22T15:20:00+00:00")) == first
    assert [r["message_id"] for r in _rows(conn)] == ["1a1642c133a44756"]


def test_two_different_replies_minutes_apart_are_both_logged(tmp_path: Path):
    conn = _conn(tmp_path)
    add_job_conversation(conn, _outbound("a1", "I confirm the rate. Attached is the RTR. > quoted thread", "2026-08-12T17:18:21+00:00"))
    add_job_conversation(conn, _outbound("a2", "Who is the client for this role? > quoted thread", "2026-08-12T17:28:54+00:00"))
    assert len(_rows(conn)) == 2


SPEXTURE_COPY = (
    "RE: Artech Software Engineer\r\nHi Priyanshu,\r\n\r\nThanks for reaching out on the Software Engineer role, "
    "it's a good fit.\r\n\r\nBest, Shawn\r\nshawn.becker@spexture.com"
)
GMAIL_COPY = (
    "RE: Artech Software Engineer Hi Priyanshu, Thanks for reaching out on the Software Engineer role, it&#39;s a "
    "good...\nRE: Artech Software Engineer\nHi Priyanshu,\n\nThanks for reaching out on the Software Engineer role, "
    "it&#39;s a good fit.\n\nBest, Shawn\nshawn.becker@spexture.com"
)


def test_spexture_sent_copy_and_gmail_bcc_copy_are_one_send(tmp_path: Path):
    conn = _conn(tmp_path)
    first = add_job_conversation(conn, _outbound("1a2d2db4211a8c6a", GMAIL_COPY, "2027-01-01T20:05:14+00:00"))
    second = add_job_conversation(
        conn, _outbound("imap:<1.2@spexture.com>", SPEXTURE_COPY, "2027-01-01T20:05:10+00:00")
    )
    assert second == first and len(_rows(conn)) == 1


def test_two_copies_far_apart_in_time_are_both_logged(tmp_path: Path):
    conn = _conn(tmp_path)
    add_job_conversation(conn, _outbound("1a2d2db4211a8c6a", GMAIL_COPY, "2027-01-01T20:05:14+00:00"))
    add_job_conversation(conn, _outbound("imap:<1.2@spexture.com>", SPEXTURE_COPY, "2027-01-01T21:05:10+00:00"))
    assert len(_rows(conn)) == 2


def test_a_longer_follow_up_quoting_the_first_reply_is_logged(tmp_path: Path):
    conn = _conn(tmp_path)
    add_job_conversation(conn, _outbound("imap:<1.2@spexture.com>", SPEXTURE_COPY, "2027-01-01T20:05:10+00:00"))
    follow_up = "One more thing: " + "I can also share two project write-ups and references. " * 10 + SPEXTURE_COPY
    add_job_conversation(conn, _outbound("imap:<1.3@spexture.com>", follow_up, "2027-01-01T20:07:00+00:00"))
    assert len(_rows(conn)) == 2


def test_decline_letter_row_and_its_sent_copy_are_one_send(tmp_path: Path):
    conn = _conn(tmp_path)
    letter = "Hi Priyanshu,\n\nThanks for thinking of me. Go is central here, so I'll step aside.\n\nBest,\nShawn"
    first = add_job_conversation(conn, _outbound(f"decline:{KEY}:2027-01-01T21:15:01+00:00", letter, "2027-01-01T21:15:01+00:00"))
    copy = "RE: Software Engineer position\r\n" + letter.replace("\n", "\r\n") + "\r\n\r\nOn Dec 26, Priyanshu wrote:\r\n> ..."
    second = add_job_conversation(conn, _outbound("imap:<9@spexture.com>", copy, "2027-01-01T21:12:40+00:00"))
    assert second == first and len(_rows(conn)) == 1
    assert _rows(conn)[0]["message_id"].startswith("decline:")
