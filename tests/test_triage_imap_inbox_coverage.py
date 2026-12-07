"""triage_imap_inbox: time budget, dry runs, own mail, and per-message failures.

IMAP is faked throughout; the database and the package root are under tmp_path.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.cli import triage_imap_inbox as imap_cli
from job_tracker.email.models import EmailMessage
from job_tracker.pipeline.comms_match import MatchOutcome
from job_tracker.pipeline.llm_apply import EvaluationResult, TwoTierPackageResult
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead
from job_tracker.pipeline.triage import PURSUE, SKIP, MessageTriageResult, RoleOutcome
from job_tracker.scoring.scorer import ScoreResult


def _msg(mid: str = "imap:<msg-1>", *, from_address: str = "pat@acme.example", thread_id: str = "",
         subject: str = "Software Engineer @ Acme", body_plain: str = "We are hiring.") -> EmailMessage:
    return EmailMessage(
        id=mid, from_address=from_address, subject=subject, body_plain=body_plain, thread_id=thread_id, label_ids=["INBOX"]
    )


def _role(title: str = "Software Engineer", verdict: str = "pursue") -> RoleOutcome:
    lead = JobLead(company="Acme", title=title, source_message_id="imap:<msg-1>", source_label="single-jd", jd_text="JD")
    package = TwoTierPackageResult(
        no_llm_score=ScoreResult(match_pct=80.0, verdict=verdict),
        evaluation=EvaluationResult(verdict=verdict, match_pct=80.0, rationale="ok"),
        warnings=[],
    )
    return RoleOutcome(lead=lead, package=package)


def _result(outcome: str = PURSUE, *, roles: list[RoleOutcome] | None = None) -> MessageTriageResult:
    return MessageTriageResult(
        message_id="imap:<msg-1>",
        subject="Software Engineer @ Acme",
        from_address="pat@acme.example",
        outcome=outcome,
        reason="test",
        classifier_label="single-jd",
        roles=roles if roles is not None else [_role()],
        extraction_complete=True,
        extraction_issue="",
    )


def _unmatched(conn, message, *, direction, use_llm_fallback=False, llm_model=None):
    return MatchOutcome(None, "unmatched", "no match")


@pytest.fixture()
def imap(monkeypatch, tmp_path: Path):
    """Fake IMAP with one message; returns the recorded moves and base argv."""
    account = SimpleNamespace(host="h", port=993, user="u", password="p")  # pragma: allowlist secret
    monkeypatch.setattr(
        imap_cli,
        "ImapAccount",
        SimpleNamespace(from_env=lambda prefix: account, from_env_if_configured=lambda prefix: account),
    )
    monkeypatch.setattr(imap_cli, "connect", lambda account: SimpleNamespace(logout=lambda: None))
    monkeypatch.setattr(imap_cli, "ensure_folder", lambda conn, folder: None)
    moves: list[dict] = []
    monkeypatch.setattr(
        imap_cli,
        "move_message",
        lambda conn, uid, *, from_folder, to_folder: moves.append({"uid": uid, "to": to_folder}),
    )
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg())
    db = tmp_path / "leads.db"
    return SimpleNamespace(
        moves=moves, db=db, argv=["--db", str(db), "--output-root", str(tmp_path / "packages")]
    )


def _table_count(db: Path, table: str) -> int:
    conn = connect(db)
    n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    conn.close()
    return n


def test_spent_time_budget_stops_before_the_first_message(monkeypatch, imap, capsys):
    def no_fetch(*a, **k):
        raise AssertionError("no message may be fetched once the budget is spent")

    monkeypatch.setattr(imap_cli, "fetch_message", no_fetch)

    rc = imap_cli.main([*imap.argv, "--inbox-batch-wall-budget-secs", "0"])

    assert rc == 0
    err = capsys.readouterr().err
    assert "Stopping: inbox_batch_wall_budget_secs (0s) reached" in err
    assert "stopped early for inbox_batch_wall_budget_secs" in err
    assert "Processed 0 message(s)" in err
    assert imap.moves == []


def test_generous_time_budget_processes_the_message(monkeypatch, imap, capsys):
    monkeypatch.setattr(imap_cli, "match_message_to_job", _unmatched)
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, roles=[]))

    rc = imap_cli.main([*imap.argv, "--inbox-batch-wall-budget-secs", "3600"])

    assert rc == 0
    assert "stopped early" not in capsys.readouterr().err
    assert imap.moves == [{"uid": "1", "to": "INBOX.JobTracker.SKIP"}]


def test_dry_run_reports_a_thread_match_and_stores_nothing(monkeypatch, imap, capsys):
    conn = connect(imap.db)
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="imap:<msg-0>", source_label="single-jd")
    upsert_lead(conn, lead)
    add_job_conversation(
        conn, JobConversation(job_key=lead.normalized_key, message_id="imap:<msg-0>", thread_id="thread-a", direction="inbound")
    )
    conn.close()
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg(thread_id="thread-a", body_plain="Thanks!"))
    monkeypatch.setattr(
        imap_cli, "triage_message", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-triage"))
    )

    rc = imap_cli.main([*imap.argv, "--dry-run"])

    assert rc == 0
    captured = capsys.readouterr()
    assert "[LINKED] Software Engineer @ Acme" in captured.out
    assert "(dry run — no IMAP move applied, no conversation stored)" in captured.out
    assert "linked 1 message(s) to an existing tracked lead" in captured.err
    assert imap.moves == []
    assert _table_count(imap.db, "job_conversations") == 1
    assert _table_count(imap.db, "processed_messages") == 0


def test_dry_run_linkedin_reply_writes_nothing(monkeypatch, imap, capsys):
    monkeypatch.setattr(
        imap_cli, "fetch_message", lambda *a, **k: _msg(from_address="hit-reply@linkedin.com", body_plain="A reply.")
    )
    monkeypatch.setattr(imap_cli, "match_message_to_job", _unmatched)

    rc = imap_cli.main([*imap.argv, "--dry-run"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "[LINKEDIN-REPLY]" in out
    assert "(dry run — no IMAP move applied, no DB writes)" in out
    assert imap.moves == []
    assert _table_count(imap.db, "unmatched_messages") == 0


def test_own_sent_mail_is_never_triaged(monkeypatch, imap, capsys):
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg(from_address="me@example.com", subject="Re: role"))
    monkeypatch.setattr(
        imap_cli, "is_own_sent_message", lambda from_address, subject: from_address == "me@example.com"
    )

    def no_triage(*a, **k):
        raise AssertionError("own sent mail must not be triaged or matched")

    monkeypatch.setattr(imap_cli, "triage_message", no_triage)
    monkeypatch.setattr(imap_cli, "match_message_to_job", no_triage)

    rc = imap_cli.main(imap.argv)

    assert rc == 0
    assert "skipped 1 message(s) already triaged" in capsys.readouterr().err
    assert imap.moves == []
    assert _table_count(imap.db, "job_leads") == 0


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RuntimeError("boom"), "1 message(s) errored and were left untouched — re-run to retry): 1"),
        (imap_cli.ImapMessageGoneError("uid=1 no longer in 'INBOX'"), "1 message(s) already gone from IMAP"),
    ],
)
def test_linkedin_reply_failure_is_reported_and_the_run_continues(monkeypatch, imap, capsys, error, expected):
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg(from_address="hit-reply@linkedin.com"))

    def fail(*a, **k):
        raise error

    monkeypatch.setattr(imap_cli, "_handle_linkedin_reply", fail)

    rc = imap_cli.main(imap.argv)

    assert rc == 0
    err = capsys.readouterr().err
    assert expected in err
    assert "Processed 0 message(s)" in err
    assert _table_count(imap.db, "processed_messages") == 0


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RuntimeError("scoring broke"), "1 message(s) errored and were left untouched"),
        (imap_cli.ImapMessageGoneError("uid=1 no longer in 'INBOX'"), "1 message(s) already gone from IMAP"),
    ],
)
def test_triage_failure_is_reported_and_nothing_is_stored(monkeypatch, imap, capsys, error, expected):
    monkeypatch.setattr(imap_cli, "match_message_to_job", _unmatched)

    def fail(*a, **k):
        raise error

    monkeypatch.setattr(imap_cli, "triage_message", fail)

    rc = imap_cli.main(imap.argv)

    assert rc == 0
    assert expected in capsys.readouterr().err
    assert imap.moves == []
    assert _table_count(imap.db, "job_leads") == 0
    assert _table_count(imap.db, "processed_messages") == 0


def test_message_gone_at_filing_time_still_keeps_the_stored_triage(monkeypatch, imap, capsys):
    monkeypatch.setattr(imap_cli, "match_message_to_job", _unmatched)
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result())

    def gone(conn, uid, *, from_folder, to_folder):
        raise imap_cli.ImapMessageGoneError("uid=1 no longer in 'INBOX'")

    monkeypatch.setattr(imap_cli, "move_message", gone)

    rc = imap_cli.main(imap.argv)

    assert rc == 0
    assert "triage stored; IMAP source already gone" in capsys.readouterr().err
    conn = connect(imap.db)
    lead = conn.execute("SELECT company, status FROM job_leads").fetchone()
    assert (lead["company"], lead["status"]) == ("Acme", "pursued")
    processed = conn.execute("SELECT outcome FROM processed_messages WHERE message_id = 'imap:<msg-1>'").fetchone()
    assert processed["outcome"] == PURSUE
    conn.close()


def test_digest_with_two_roles_stores_both_without_thread_fields(monkeypatch, imap, capsys):
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg(thread_id="thread-digest"))
    monkeypatch.setattr(imap_cli, "match_message_to_job", _unmatched)
    monkeypatch.setattr(
        imap_cli,
        "triage_message",
        lambda *a, **k: _result(roles=[_role("Software Engineer"), _role("Account Executive", verdict="pass")]),
    )

    rc = imap_cli.main(imap.argv)

    assert rc == 0
    conn = connect(imap.db)
    statuses = {r["title"]: r["status"] for r in conn.execute("SELECT title, status FROM job_leads")}
    assert statuses == {"Software Engineer": "pursued", "Account Executive": "skipped"}
    threads = [r["thread_id"] for r in conn.execute("SELECT thread_id FROM job_conversations")]
    assert len(threads) == 2
    assert not any(threads)
    conn.close()


def test_json_flag_prints_the_results_on_stdout(monkeypatch, imap, capsys):
    monkeypatch.setattr(imap_cli, "match_message_to_job", _unmatched)
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result())
    monkeypatch.setattr(imap_cli, "_print_result", lambda result, *, dry_run: None)

    rc = imap_cli.main([*imap.argv, "--dry-run", "--json"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == [
        {
            "message_id": "imap:<msg-1>",
            "subject": "Software Engineer @ Acme",
            "from": "pat@acme.example",
            "outcome": PURSUE,
            "reason": "test",
            "classifier_label": "single-jd",
            "roles": [
                {
                    "company": "Acme",
                    "title": "Software Engineer",
                    "verdict": "pursue",
                    "match_pct": 80.0,
                    "jd_path": None,
                    "resume_path": None,
                    "cover_letter_path": None,
                    "warnings": [],
                }
            ],
        }
    ]


def test_apple_receipt_check_reads_the_sender_domain():
    assert imap_cli._is_apple_receipt(_msg(from_address="no_reply@email.apple.com")) is True
    assert imap_cli._is_apple_receipt(_msg(from_address="receipts@itunes.com")) is True
    assert imap_cli._is_apple_receipt(_msg(from_address="pat@pineapple.com")) is False
    assert imap_cli._is_apple_receipt(_msg(from_address="not-an-address")) is False
