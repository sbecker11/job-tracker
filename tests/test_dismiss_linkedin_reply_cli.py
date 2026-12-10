"""cli/dismiss_linkedin_reply.py: the command behind the Pending Actions dismiss button."""

from __future__ import annotations

import pytest

from job_tracker.cli import dismiss_linkedin_reply as cli
from job_tracker.pipeline.models import JobConversation, JobLead, UnmatchedMessage
from job_tracker.pipeline.store import (
    add_job_conversation,
    connect,
    get_unmatched_message,
    list_job_conversations,
    list_unmatched_messages,
    record_unmatched_message,
    upsert_lead,
)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


def _lead_with_pitch(db, message_id: str = "imap:pitch-1") -> str:
    conn = connect(db)
    lead = JobLead(
        company="Acme",
        title="Data Engineer",
        source_message_id=message_id,
        source_label="linkedin_message",
        jd_text="python aws",
    )
    upsert_lead(conn, lead)
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id=message_id,
            channel="linkedin",
            direction="inbound",
            summary="Pitch",
            body_text="A role you may like.",
        ),
    )
    conn.close()
    return lead.normalized_key


def _park(db, message_id: str) -> None:
    conn = connect(db)
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id=message_id,
            direction="inbound",
            from_address="pat@example.com",
            subject="An opportunity",
            body_text="Hello, are you open to new roles?",
        ),
    )
    conn.close()


def test_missing_database_is_an_error_and_is_not_created(db, capsys):
    assert cli.main(["--db", str(db), "--kind", "unmatched", "--message-id", "imap:x"]) == 1

    assert f"No leads DB found at {db}" in capsys.readouterr().err
    assert not db.exists()


def test_dismissing_a_lead_card_logs_an_outbound_row(db, capsys):
    key = _lead_with_pitch(db)

    assert cli.main(["--db", str(db), "--kind", "lead", "--key", key, "--message-id", "imap:pitch-1"]) == 0

    assert capsys.readouterr().out.strip() == f"Dismissed lead:{key}"
    conn = connect(db)
    outbound = [c for c in list_job_conversations(conn, key) if c["direction"] == "outbound"]
    assert [c["message_id"] for c in outbound] == ["dismissed:imap:pitch-1"]
    assert outbound[0]["channel"] == "linkedin"
    assert outbound[0]["summary"] == "Marked replied (pending-actions)"
    conn.close()


def test_dismissing_the_same_lead_card_twice_adds_one_row(db, capsys):
    key = _lead_with_pitch(db)
    argv = ["--db", str(db), "--kind", "lead", "--key", key]

    assert cli.main(argv) == 0
    assert cli.main(argv) == 0

    conn = connect(db)
    rows = [c["message_id"] for c in list_job_conversations(conn, key) if c["direction"] == "outbound"]
    assert rows == [f"dismissed:{key}"]
    conn.close()


def test_dismissing_an_unmatched_card_hides_it(db, capsys):
    _park(db, "imap:parked-1")

    assert cli.main(["--db", str(db), "--kind", "unmatched", "--message-id", "imap:parked-1"]) == 0

    assert capsys.readouterr().out.strip() == "Dismissed unmatched:imap:parked-1"
    conn = connect(db)
    assert list_unmatched_messages(conn) == []
    assert get_unmatched_message(conn, "imap:parked-1")["dismissed_at"]
    conn.close()


def test_unmatched_id_that_was_never_parked_is_a_quiet_success(db, capsys):
    _park(db, "imap:parked-1")

    assert cli.main(["--db", str(db), "--kind", "unmatched", "--message-id", "imap:gone"]) == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == "Dismissed unmatched-missing:imap:gone"
    assert captured.err == ""
    conn = connect(db)
    assert len(list_unmatched_messages(conn)) == 1
    conn.close()


def test_lead_kind_without_a_key_is_an_error(db, capsys):
    _lead_with_pitch(db)

    assert cli.main(["--db", str(db), "--kind", "lead"]) == 1

    captured = capsys.readouterr()
    assert "normalized_key is required for kind=lead" in captured.err
    assert captured.out == ""


def test_unknown_lead_is_an_error_and_writes_nothing(db, capsys):
    key = _lead_with_pitch(db)

    assert cli.main(["--db", str(db), "--kind", "lead", "--key", "nobody::nothing"]) == 1

    assert "Lead not found: 'nobody::nothing'" in capsys.readouterr().err
    conn = connect(db)
    assert [c["direction"] for c in list_job_conversations(conn, key)] == ["inbound"]
    assert conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0] == 1
    conn.close()


def test_kind_is_limited_to_lead_or_unmatched(db):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(db), "--kind", "everything"])
    assert exc.value.code == 2
