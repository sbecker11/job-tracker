"""decline-lead: argument checks, not-found paths, and the unmatched-message letter paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from job_tracker.cli import decline_lead
from job_tracker.pipeline.models import JobLead, UnmatchedMessage
from job_tracker.pipeline.store import connect, record_unmatched_message, upsert_lead

_MID = "imap:<pitch@example>"


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "leads.db"
    conn = connect(path)
    upsert_lead(conn, JobLead(company="Acme", title="Engineer", source_message_id="m-1", source_label="single-jd"))
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id=_MID,
            direction="inbound",
            from_address="inmail-hit-reply@linkedin.com",
            subject="Software Architect, Springfield",
            body_text="Hello,\n\nMy client in Springfield is hiring a Software Architect.\n\nPat Example\n",
        ),
    )
    conn.close()
    return path


def _state(db: Path) -> tuple[list[tuple[str, str]], int, int]:
    conn = connect(db)
    leads = [(r["company"], r["status"]) for r in conn.execute("SELECT company, status FROM job_leads ORDER BY company")]
    convs = conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0]
    open_parked = conn.execute("SELECT COUNT(*) FROM unmatched_messages WHERE resolved_at IS NULL").fetchone()[0]
    conn.close()
    return leads, convs, open_parked


def test_missing_database_exits_one_and_does_not_create_it(tmp_path: Path, capsys):
    missing = tmp_path / "nope.db"

    assert decline_lead.main(["--db", str(missing), "--key", "acme::engineer", "--reason", "location"]) == 1

    assert f"No leads DB found at {missing}." in capsys.readouterr().err
    assert not missing.exists()


def test_reason_other_without_a_note_exits_two(db: Path, capsys):
    before = _state(db)

    assert decline_lead.main(["--db", str(db), "--key", "acme::engineer", "--reason", "other", "--note", "  "]) == 2

    assert "--reason other needs --note." in capsys.readouterr().err
    assert _state(db) == before


@pytest.mark.parametrize("target", [[], ["--key", "acme::engineer", "--message-id", _MID]])
def test_neither_or_both_of_key_and_message_id_exits_two(db: Path, capsys, target):
    before = _state(db)

    assert decline_lead.main(["--db", str(db), "--reason", "location", *target]) == 2

    assert "Pass exactly one of --key or --message-id." in capsys.readouterr().err
    assert _state(db) == before


def test_unknown_key_exits_one(db: Path, capsys):
    before = _state(db)

    assert decline_lead.main(["--db", str(db), "--key", "no::such", "--reason", "location"]) == 1

    assert "No lead found with normalized_key='no::such'." in capsys.readouterr().err
    assert _state(db) == before


def test_unknown_message_id_exits_one(db: Path, capsys):
    before = _state(db)

    assert decline_lead.main(["--db", str(db), "--message-id", "no-such-id", "--reason", "location"]) == 1

    assert "No unmatched message 'no-such-id'." in capsys.readouterr().err
    assert _state(db) == before


def test_print_letter_for_a_parked_message_changes_nothing(db: Path, capsys):
    before = _state(db)

    rc = decline_lead.main(
        ["--db", str(db), "--message-id", _MID, "--reason", "location", "--contact-name", "Pat Example", "--print-letter"]
    )

    assert rc == 0
    letter = capsys.readouterr().out
    assert letter.startswith("Hi Pat,")
    assert "Software Architect" in letter
    assert _state(db) == before


def test_edited_letter_is_logged_when_declining_a_parked_message(db: Path, capsys):
    edited = "Hi Pat,\n\nThanks, but this one is too far for me.\n\nBest,\nSam"

    rc = decline_lead.main(
        [
            "--db", str(db),
            "--message-id", _MID,
            "--reason", "location",
            "--channel", "linkedin",
            "--contact-name", "Pat Example",
            "--company", "Globex",
            "--title", "Software Architect",
            "--letter-text", edited,
        ]
    )

    assert rc == 0
    assert "'Software Architect' @ 'Globex': new -> skipped (declined: location)" in capsys.readouterr().out
    conn = connect(db)
    lead = conn.execute("SELECT normalized_key, status, decline_reason FROM job_leads WHERE company = 'Globex'").fetchone()
    assert (lead["status"], lead["decline_reason"]) == ("skipped", "location")
    logged = conn.execute(
        "SELECT body_text, channel FROM job_conversations WHERE job_key = ? AND message_id LIKE 'decline:%'",
        (lead["normalized_key"],),
    ).fetchone()
    assert (logged["body_text"], logged["channel"]) == (edited, "linkedin")
    parked = conn.execute("SELECT resolved_job_key FROM unmatched_messages WHERE message_id = ?", (_MID,)).fetchone()
    assert parked["resolved_job_key"] == lead["normalized_key"]
    conn.close()
