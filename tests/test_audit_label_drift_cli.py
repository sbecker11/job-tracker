"""cli/audit_label_drift.py: report Gmail outcome labels that no longer match the lead's verdict.

Gmail is a fake: label lookups answer from a dict, and nothing is ever written.
"""

from __future__ import annotations

import json

import pytest

from job_tracker.cli import audit_label_drift as cli
from job_tracker.email import gmail_writer
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, record_message_processed, upsert_lead
from job_tracker.pipeline.triage import NEEDS_REVIEW, PURSUE, SKIP


class _FakeGmail:
    """`labels` maps a Gmail label name to the message ids that carry it."""

    def __init__(self, labels: dict[str, list[str]] | None = None):
        self.labels = labels or {}
        self.service = object()
        self.service_calls: list[tuple] = []
        self.queries: list[str] = []

    def get_gmail_service(self, credentials_path, token_path, *, account=None):
        self.service_calls.append((credentials_path, token_path, account))
        return self.service

    def list_message_ids(self, service, *, query):
        assert service is self.service
        self.queries.append(query)
        return list(self.labels.get(query.removeprefix("label:"), []))


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


def _install(monkeypatch, labels: dict[str, list[str]] | None = None) -> _FakeGmail:
    fake = _FakeGmail(labels)
    monkeypatch.setattr(cli, "get_gmail_service", fake.get_gmail_service)
    monkeypatch.setattr(cli, "list_message_ids", fake.list_message_ids)
    return fake


def _args(db, tmp_path, *extra: str) -> list[str]:
    return [
        "--db",
        str(db),
        "--credentials",
        str(tmp_path / "credentials.json"),
        "--token",
        str(tmp_path / "token.json"),
        *extra,
    ]


def _triaged(conn, message_id: str, company: str, *, verdict: str, outcome: str) -> str:
    """A lead with `verdict` whose source mail was triaged as `outcome`."""
    lead = JobLead(
        company=company,
        title="Data Engineer",
        source_message_id=message_id,
        source_label="recruiter_job",
        jd_text="python aws",
        verdict=verdict,
    )
    upsert_lead(conn, lead)
    record_message_processed(conn, message_id, outcome=outcome, lead_keys=[lead.normalized_key])
    return lead.normalized_key


def test_current_label_map_reads_each_outcome_label(monkeypatch):
    fake = _install(
        monkeypatch,
        {
            gmail_writer.PURSUE_LABEL: ["m-1", "m-2"],
            gmail_writer.SKIP_LABEL: ["m-3"],
            gmail_writer.NEEDS_REVIEW_LABEL: [],
        },
    )

    assert cli._current_label_map(fake.service) == {"m-1": PURSUE, "m-2": PURSUE, "m-3": SKIP}
    assert sorted(fake.queries) == sorted(
        f"label:{name}"
        for name in (gmail_writer.PURSUE_LABEL, gmail_writer.SKIP_LABEL, gmail_writer.NEEDS_REVIEW_LABEL)
    )


def test_empty_database_reports_and_never_queries_labels(db, tmp_path, monkeypatch, capsys):
    fake = _install(monkeypatch)

    assert cli.main(_args(db, tmp_path)) == 0

    captured = capsys.readouterr()
    assert "No triaged messages in DB." in captured.err
    assert captured.out == ""
    assert fake.service_calls == [(tmp_path / "credentials.json", tmp_path / "token.json", None)]
    assert fake.queries == []


def test_drift_is_listed_and_returns_one(db, tmp_path, monkeypatch, capsys):
    conn = connect(db)
    # The lead now reads "pass", but the mail still carries the PURSUE label.
    _triaged(conn, "m-acme", "Acme", verdict="pass", outcome=PURSUE)
    # In step: the lead reads "pursue" and the mail carries PURSUE.
    _triaged(conn, "m-globex", "Globex", verdict="pursue", outcome=PURSUE)
    # Triaged from IMAP: has no Gmail label to compare.
    _triaged(conn, "imap:<initech@example.com>", "Initech", verdict="pass", outcome=PURSUE)
    conn.close()
    _install(monkeypatch, {gmail_writer.PURSUE_LABEL: ["m-acme", "m-globex"]})

    assert cli.main(_args(db, tmp_path)) == 1

    out = capsys.readouterr().out
    assert "Checked 2 triaged message(s): 1 would need relabeling" in out
    assert "(1 IMAP-sourced message(s) skipped — not Gmail-labeled)" in out
    assert f"  m-acme: {PURSUE} -> {SKIP} (every role scored 'pass')" in out
    assert "m-globex" not in out
    assert "Fix: python scripts/resync_labels.py" in out


def test_gmail_label_wins_over_the_stored_outcome(db, tmp_path, monkeypatch, capsys):
    conn = connect(db)
    # Stored outcome says SKIP, the lead says "pass", but Gmail shows NEEDS_REVIEW.
    _triaged(conn, "m-acme", "Acme", verdict="pass", outcome=SKIP)
    conn.close()
    _install(monkeypatch, {gmail_writer.NEEDS_REVIEW_LABEL: ["m-acme"]})

    assert cli.main(_args(db, tmp_path)) == 1

    assert f"  m-acme: {NEEDS_REVIEW} -> {SKIP}" in capsys.readouterr().out


def test_no_drift_returns_zero_without_a_fix_hint(db, tmp_path, monkeypatch, capsys):
    conn = connect(db)
    _triaged(conn, "m-globex", "Globex", verdict="pursue", outcome=PURSUE)
    conn.close()
    _install(monkeypatch, {gmail_writer.PURSUE_LABEL: ["m-globex"]})

    assert cli.main(_args(db, tmp_path)) == 0

    out = capsys.readouterr().out
    assert "Checked 1 triaged message(s): 0 would need relabeling" in out
    assert "IMAP-sourced" not in out
    assert "Fix:" not in out


def test_limit_caps_the_printed_rows(db, tmp_path, monkeypatch, capsys):
    conn = connect(db)
    for index, company in enumerate(("Acme", "Globex", "Initech"), 1):
        _triaged(conn, f"m-{index}", company, verdict="pass", outcome=PURSUE)
    conn.close()
    _install(monkeypatch)

    assert cli.main(_args(db, tmp_path, "--limit", "1")) == 1

    out = capsys.readouterr().out
    assert "Checked 3 triaged message(s): 3 would need relabeling" in out
    assert len([line for line in out.splitlines() if f"{PURSUE} -> {SKIP}" in line]) == 1
    assert "... and 2 more (use --json for full list)" in out


def test_json_output_lists_every_drift_row(db, tmp_path, monkeypatch, capsys):
    conn = connect(db)
    _triaged(conn, "m-acme", "Acme", verdict="review", outcome=SKIP)
    _triaged(conn, "m-globex", "Globex", verdict="pursue", outcome=PURSUE)
    _triaged(conn, "imap-uid:42", "Initech", verdict="pass", outcome=PURSUE)
    conn.close()
    _install(monkeypatch)

    # JSON mode returns 0 even with drift: the caller reads the payload.
    assert cli.main(_args(db, tmp_path, "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "checked": 2,
        "wouldRelabel": 1,
        "skippedImap": 1,
        "drift": [
            {
                "messageId": "m-acme",
                "current": SKIP,
                "desired": NEEDS_REVIEW,
                "reason": "at least one role scored 'review', none scored 'pursue'",
            }
        ],
    }


def test_the_audit_changes_nothing_in_the_database(db, tmp_path, monkeypatch):
    conn = connect(db)
    _triaged(conn, "m-acme", "Acme", verdict="pass", outcome=PURSUE)
    before = [tuple(r) for r in conn.execute("SELECT message_id, outcome, label_applied FROM processed_messages")]
    conn.close()
    _install(monkeypatch, {gmail_writer.PURSUE_LABEL: ["m-acme"]})

    assert cli.main(_args(db, tmp_path)) == 1

    conn = connect(db)
    after = [tuple(r) for r in conn.execute("SELECT message_id, outcome, label_applied FROM processed_messages")]
    conn.close()
    assert after == before
