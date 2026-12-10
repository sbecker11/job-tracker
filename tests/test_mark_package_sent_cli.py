"""cli/mark_package_sent.py: the command behind the Pending Actions "Mark sent" button."""

from __future__ import annotations

import pytest

from job_tracker.cli import mark_package_sent as cli
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, list_job_conversations, upsert_lead


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


@pytest.fixture(autouse=True)
def refreshes(monkeypatch):
    """Record card-refresh requests instead of starting a background script."""
    calls: list[tuple] = []
    monkeypatch.setattr(cli, "spawn_card_refresh", lambda db_path, job_key: calls.append((db_path, job_key)))
    return calls


def _lead(db) -> str:
    conn = connect(db)
    lead = JobLead(
        company="Acme",
        title="Data Engineer",
        source_message_id="m-acme",
        source_label="recruiter_job",
        jd_text="python aws",
        status="package_generated",
    )
    upsert_lead(conn, lead)
    conn.close()
    return lead.normalized_key


def _waiting_since(db, key: str):
    conn = connect(db)
    try:
        return conn.execute(
            "SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)
        ).fetchone()[0]
    finally:
        conn.close()


def test_missing_database_is_an_error_and_is_not_created(db, capsys):
    assert cli.main(["--db", str(db), "--key", "acme::data engineer"]) == 1

    assert f"No leads DB found at {db}" in capsys.readouterr().err
    assert not db.exists()


def test_marking_sent_logs_an_outbound_row_and_starts_the_wait(db, capsys):
    key = _lead(db)
    assert _waiting_since(db, key) is None

    assert cli.main(["--db", str(db), "--key", key]) == 0

    assert capsys.readouterr().out.strip() == f"Marked package-sent:{key}"
    conn = connect(db)
    rows = list_job_conversations(conn, key)
    conn.close()
    assert [(r["message_id"], r["direction"], r["channel"]) for r in rows] == [
        (f"package-sent:{key}", "outbound", "email")
    ]
    assert rows[0]["summary"].startswith("Sent résumé package")
    assert _waiting_since(db, key) == rows[0]["occurred_at"]


def test_marking_sent_asks_for_that_one_card_to_be_updated(db, refreshes, capsys):
    key = _lead(db)

    assert cli.main(["--db", str(db), "--key", key, "--channel", "linkedin"]) == 0

    assert refreshes == [(db, key)]


def test_a_failed_mark_asks_for_no_card_update(db, refreshes, capsys):
    _lead(db)

    assert cli.main(["--db", str(db), "--key", "nobody::nothing"]) == 1
    assert cli.main(["--db", str(db.with_name("missing.db")), "--key", "nobody::nothing"]) == 1

    assert refreshes == []


def test_channel_flag_is_stored_on_the_row(db, capsys):
    key = _lead(db)

    assert cli.main(["--db", str(db), "--key", key, "--channel", "linkedin"]) == 0

    conn = connect(db)
    assert [r["channel"] for r in list_job_conversations(conn, key)] == ["linkedin"]
    conn.close()


def test_marking_twice_keeps_one_row(db, capsys):
    key = _lead(db)

    assert cli.main(["--db", str(db), "--key", key]) == 0
    assert cli.main(["--db", str(db), "--key", key, "--channel", "call"]) == 0

    conn = connect(db)
    rows = list_job_conversations(conn, key)
    conn.close()
    assert [(r["message_id"], r["channel"]) for r in rows] == [(f"package-sent:{key}", "email")]
    assert _waiting_since(db, key)


def test_unknown_lead_is_an_error_and_writes_nothing(db, capsys):
    _lead(db)

    assert cli.main(["--db", str(db), "--key", "nobody::nothing"]) == 1

    captured = capsys.readouterr()
    assert "Lead not found: 'nobody::nothing'" in captured.err
    assert captured.out == ""
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0] == 0
    conn.close()


def test_blank_key_is_an_error(db, capsys):
    _lead(db)

    assert cli.main(["--db", str(db), "--key", "  "]) == 1

    assert "normalized_key is required" in capsys.readouterr().err


def test_unknown_channel_is_rejected_by_the_parser(db):
    key = _lead(db)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(db), "--key", key, "--channel", "fax"])

    assert exc.value.code == 2
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0] == 0
    conn.close()
