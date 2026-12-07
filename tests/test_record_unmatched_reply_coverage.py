"""record-unmatched-reply: the greeting check and the refusals that record nothing."""

from __future__ import annotations

from pathlib import Path

from job_tracker.cli.record_unmatched_reply import main, stub_lead_names
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_BODY = "Hello,\nOur client is hiring a Data Engineer. Are you open to it?"


def _park(db: Path, mid: str = "imap:<a@example>") -> None:
    conn = connect(db)
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, direction, from_address, subject, body_text, detected_at) "
        "VALUES (?, 'inbound', 'inmail-hit-reply@linkedin.com', 'A new role', ?, '2026-10-12T22:10:45+00:00')",
        (mid, _BODY),
    )
    conn.commit()
    conn.close()


def _counts(db: Path) -> tuple[int, int]:
    conn = connect(db)
    leads = conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0]
    convs = conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0]
    conn.close()
    return leads, convs


def test_check_greeting_warns_and_exits_three_when_it_names_someone_else(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    _park(db)

    rc = main(
        [
            "--db", str(db),
            "--message-id", "imap:<a@example>",
            "--contact-name", "Pat Example",
            "--text", "Hi Jordan,\n\nYes, I am interested.",
            "--check-greeting",
        ]
    )

    assert rc == 3
    assert "Pat" in capsys.readouterr().out
    assert _counts(db) == (0, 0)


def test_check_greeting_passes_quietly_and_records_nothing(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    _park(db)

    rc = main(
        [
            "--db", str(db),
            "--message-id", "imap:<a@example>",
            "--contact-name", "Pat Example",
            "--text", "Hi Pat,\n\nYes, I am interested.",
            "--check-greeting",
        ]
    )

    assert rc == 0
    assert capsys.readouterr().out == ""
    assert _counts(db) == (0, 0)


def test_missing_database_exits_one_and_does_not_create_it(tmp_path: Path, capsys):
    db = tmp_path / "nope.db"

    assert main(["--db", str(db), "--message-id", "m", "--text", "Hi"]) == 1

    assert f"No leads DB found at {db}." in capsys.readouterr().err
    assert not db.exists()


def test_blank_reply_text_exits_two(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    _park(db)

    assert main(["--db", str(db), "--message-id", "imap:<a@example>", "--text", "   "]) == 2

    assert "--text is empty." in capsys.readouterr().err
    assert _counts(db) == (0, 0)


def test_unknown_message_id_exits_one(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    _park(db)

    assert main(["--db", str(db), "--message-id", "no-such-id", "--text", "Hi Pat"]) == 1

    assert "No unmatched_messages row for message_id='no-such-id'." in capsys.readouterr().err
    assert _counts(db) == (0, 0)


def test_email_reply_goes_on_the_named_existing_lead(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    _park(db)
    conn = connect(db)
    lead = JobLead(company="Acme", title="Data Engineer", source_message_id="m-0", source_label="single-jd")
    upsert_lead(conn, lead)
    conn.close()

    rc = main(
        [
            "--db", str(db),
            "--message-id", "imap:<a@example>",
            "--company", "Acme",
            "--title", "Data Engineer",
            "--channel", "email",
            "--text", "Hi Pat,\n\nYes, I am interested.",
            "--sent-at", "2026-10-14T18:00:00+00:00",
        ]
    )

    assert rc == 0
    # No --contact-name and no name read from the signature: the fallback wording.
    assert capsys.readouterr().out.strip() == (
        f"Recorded reply on {lead.normalized_key!r}; waiting on the recruiter since 2026-10-14T18:00:00+00:00."
    )
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 1
    sent = conn.execute(
        "SELECT job_key, channel, occurred_at FROM job_conversations WHERE direction = 'outbound'"
    ).fetchone()
    assert (sent["job_key"], sent["channel"], sent["occurred_at"]) == (
        lead.normalized_key,
        "email",
        "2026-10-14T18:00:00+00:00",
    )
    resolved = conn.execute("SELECT resolved_job_key FROM unmatched_messages").fetchone()
    assert resolved["resolved_job_key"] == lead.normalized_key
    conn.close()


def test_stub_names_fall_back_when_nothing_is_known():
    assert stub_lead_names("") == ("End-client TBD via LinkedIn recruiter", "Role TBD")
    assert stub_lead_names("Pat Example", " Acme ", " Engineer ") == ("Acme", "Engineer")
