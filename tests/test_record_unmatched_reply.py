"""record-unmatched-reply — logging a LinkedIn reply LinkedIn never emails back."""

from __future__ import annotations

from pathlib import Path

from job_tracker.cli.record_unmatched_reply import main
from job_tracker.pipeline.store import connect

RELAY = "inmail-hit-reply@linkedin.com"


def _park(conn, mid: str, *, superseded_by: str | None = None) -> None:
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, direction, from_address, subject, body_text, detected_at, "
        "superseded_by) VALUES (?, 'inbound', ?, 'Exploring new opportunities together', ?, "
        "'2026-10-12T22:10:45+00:00', ?)",
        (mid, RELAY, "Hi Shawn,\nOur client is looking...\n\nBest regards,\nNagesh", superseded_by),
    )
    conn.commit()


def test_records_reply_on_stub_lead_and_resolves_both_copies(tmp_path: Path):
    db = tmp_path / "leads.db"
    conn = connect(db)
    _park(conn, "imap:<a@linkedin>")
    _park(conn, "gmail-a", superseded_by="imap:<a@linkedin>")
    conn.close()

    rc = main(
        [
            "--db", str(db),
            "--message-id", "gmail-a",
            "--contact-name", "Nagesh Galam",
            "--text", "Nagesh, yes I am quite interested.\nBest, Shawn",
            "--sent-at", "2026-10-14T18:00:00+00:00",
        ]
    )
    assert rc == 0

    conn = connect(db)
    lead = conn.execute("SELECT * FROM job_leads").fetchone()
    assert lead["company"] == "End-client TBD via Nagesh Galam"
    assert lead["title"] == "Role TBD"
    assert lead["awaiting_response_since"] == "2026-10-14T18:00:00+00:00"
    unresolved = conn.execute("SELECT COUNT(*) FROM unmatched_messages WHERE resolved_at IS NULL").fetchone()[0]
    assert unresolved == 0
    convs = conn.execute(
        "SELECT direction, channel, body_text FROM job_conversations WHERE job_key = ? ORDER BY occurred_at",
        (lead["normalized_key"],),
    ).fetchall()
    assert [c["direction"] for c in convs] == ["inbound", "outbound"]
    assert convs[1]["channel"] == "linkedin"
    assert convs[1]["body_text"].startswith("Nagesh, yes")
    conn.close()


def test_second_reply_reuses_the_resolved_lead(tmp_path: Path):
    db = tmp_path / "leads.db"
    conn = connect(db)
    _park(conn, "imap:<b@linkedin>")
    conn.close()
    for text in ("first reply", "second reply"):
        assert main(["--db", str(db), "--message-id", "imap:<b@linkedin>", "--contact-name", "Ann", "--text", text]) == 0
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE direction = 'outbound'").fetchone()[0] == 2
    conn.close()


COMM_THREAD = "https://www.linkedin.com/comm/messaging/thread/2-RmFrZVRocmVhZElkMDAx==/?lipi=x"


def _park_on_thread(conn, mid: str, subject: str, detected_at: str, *, preview_cut: bool = False) -> None:
    preview = f"interested…{COMM_THREAD[:60]}\n" if preview_cut else ""
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, direction, from_address, subject, body_text, detected_at) "
        "VALUES (?, 'inbound', 'hit-reply@linkedin.com', ?, ?, ?)",
        (mid, subject, f"{preview}Hi Shawn, a role for you.\nReply {COMM_THREAD}\nPat Example", detected_at),
    )
    conn.commit()


def test_a_reply_resolves_every_earlier_message_on_the_same_linkedin_thread(tmp_path: Path):
    db = tmp_path / "leads.db"
    conn = connect(db)
    _park_on_thread(conn, "pitch", "Seeking talent", "2026-12-03T17:13:36+00:00", preview_cut=True)
    _park_on_thread(conn, "nudge", "Inmail from Pat Example", "2026-12-06T15:11:49+00:00")
    _park_on_thread(conn, "nudge-gmail", "Inmail from Pat Example", "2026-12-06T15:11:46+00:00")
    conn.execute("UPDATE unmatched_messages SET superseded_by = 'nudge' WHERE message_id = 'nudge-gmail'")
    _park_on_thread(conn, "after", "Inmail from Pat Example", "2026-12-09T09:00:00+00:00")
    conn.commit()
    conn.close()

    rc = main(
        [
            "--db", str(db),
            "--message-id", "pitch",
            "--contact-name", "Pat Example",
            "--text", "Hi Pat, yes, please send the details.\nBest, Shawn",
            "--sent-at", "2026-12-08T19:39:54+00:00",
        ]
    )

    assert rc == 0
    conn = connect(db)
    key = conn.execute("SELECT normalized_key FROM job_leads").fetchone()[0]
    rows = dict(conn.execute("SELECT message_id, resolved_job_key FROM unmatched_messages").fetchall())
    assert rows == {"pitch": key, "nudge": key, "nudge-gmail": key, "after": None}
    directions = [
        r[0]
        for r in conn.execute(
            "SELECT direction FROM job_conversations WHERE job_key = ? ORDER BY occurred_at, id", (key,)
        )
    ]
    assert directions == ["inbound", "inbound", "outbound"]
    conn.close()


def test_an_older_message_logged_late_keeps_the_wait_clock(tmp_path: Path):
    from job_tracker.pipeline.models import JobConversation, JobLead
    from job_tracker.pipeline.store import add_job_conversation, upsert_lead

    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="linkedin_message")
    upsert_lead(conn, lead)

    def log(direction: str, when: str, mid: str) -> str | None:
        add_job_conversation(
            conn,
            JobConversation(job_key=lead.normalized_key, message_id=mid, direction=direction,
                            summary=mid, body_text=mid, occurred_at=when),
        )
        return conn.execute(
            "SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (lead.normalized_key,)
        ).fetchone()[0]

    assert log("inbound", "2026-12-03T17:00:00+00:00", "pitch") is None
    assert log("outbound", "2026-12-08T19:39:54+00:00", "reply") == "2026-12-08T19:39:54+00:00"
    # Their older InMail, attached after the reply, does not make it Shawn's turn.
    assert log("inbound", "2026-12-06T15:11:49+00:00", "nudge") == "2026-12-08T19:39:54+00:00"
    # An older outbound logged late does not move the clock back either.
    assert log("outbound", "2026-12-05T09:00:00+00:00", "old-note") == "2026-12-08T19:39:54+00:00"
    # A newer inbound does: it is Shawn's turn again.
    assert log("inbound", "2026-12-09T10:00:00+00:00", "answer") is None
    conn.close()
