"""Tests for triage_recruiter_inbox CLI with Gmail + triage mocked."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.cli import triage_recruiter_inbox as triage_cli
from job_tracker.cli.triage_recruiter_inbox import main as triage_main
from job_tracker.email.models import EmailMessage
from job_tracker.pipeline.llm_apply import EvaluationResult, TwoTierPackageResult
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, record_message_processed, upsert_lead
from job_tracker.pipeline.models import JobContact, JobConversation
from job_tracker.pipeline.triage import MessageTriageResult, RoleOutcome, NEEDS_REVIEW, PURSUE, SKIP
from job_tracker.scoring.scorer import ScoreResult


def _msg(
    mid: str = "msg-1",
    labels: list[str] | None = None,
    *,
    from_address: str = "recruiter@acme.example",
    thread_id: str = "",
    body_plain: str = "We are hiring.",
) -> EmailMessage:
    return EmailMessage(
        id=mid,
        from_address=from_address,
        subject="Software Engineer @ Acme",
        body_plain=body_plain,
        thread_id=thread_id,
        label_ids=labels or ["INBOX"],
    )


def _role(verdict: str = "pursue", resume: Path | None = None) -> RoleOutcome:
    lead = JobLead(
        company="Acme",
        title="Software Engineer",
        source_message_id="msg-1",
        source_label="single-jd",
        jd_text="JD text",
    )
    package = TwoTierPackageResult(
        no_llm_score=ScoreResult(match_pct=80.0, verdict=verdict),
        evaluation=EvaluationResult(verdict=verdict, match_pct=80.0, rationale="ok"),
        resume_path=resume,
        cover_letter_path=resume,
        jd_path=Path("/tmp/Acme/jd.docx") if resume else None,
        full_llm_review_path=Path("/tmp/Acme/review.docx") if resume else None,
        warnings=["w"] if resume else [],
    )
    return RoleOutcome(lead=lead, package=package)


def _result(
    outcome: str = PURSUE,
    *,
    mid: str = "msg-1",
    roles: list[RoleOutcome] | None = None,
    extraction_complete: bool = True,
    extraction_issue: str = "",
) -> MessageTriageResult:
    return MessageTriageResult(
        message_id=mid,
        subject="Software Engineer @ Acme",
        from_address="recruiter@acme.example",
        outcome=outcome,
        reason="test",
        classifier_label="single-jd",
        roles=roles if roles is not None else [_role()],
        extraction_complete=extraction_complete,
        extraction_issue=extraction_issue,
    )


@pytest.fixture()
def mock_gmail(monkeypatch):
    service = SimpleNamespace(name="fake-service")
    monkeypatch.setattr(triage_cli, "default_credentials_path", lambda *a, **k: Path("/tmp/creds.json"))
    monkeypatch.setattr(triage_cli, "default_token_path", lambda *a, **k: Path("/tmp/token.json"))
    monkeypatch.setattr(triage_cli, "get_gmail_service", lambda *a, **k: service)
    monkeypatch.setattr(triage_cli, "get_gmail_service_writable", lambda *a, **k: service)
    return service


def test_triage_no_messages(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: [])
    rc = triage_main(["--dry-run", "--db", str(tmp_path / "leads.db")])
    assert rc == 0
    assert "No messages matched" in capsys.readouterr().err


def test_triage_gmail_quota_on_list_exits_0(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """2026-09-28: classify already deferred on Gmail quota; messages.list
    403'd immediately after and HALTed the hourly schedule. Exit 0 so
    Spexture IMAP + render still run; next hour retries recruiter_job mail."""
    def _boom(*_a, **_k):
        raise triage_cli.GmailQuotaExceeded("rateLimitExceeded")

    monkeypatch.setattr(triage_cli, "list_message_ids", _boom)
    rc = triage_main(["--dry-run", "--db", str(tmp_path / "leads.db")])
    assert rc == 0
    err = capsys.readouterr().err
    assert "no HALT" in err
    assert "triage_recruiter_inbox list" in err


def test_triage_dry_run_prints(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: _result(roles=[_role(resume=Path("/t/r.docx"))]))
    rc = triage_main(["--dry-run", "--db", str(tmp_path / "leads.db"), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[PURSUE]" in out
    assert "dry run" in out
    # JSON payload also printed
    assert '"outcome"' in out


def test_triage_live_labels_and_stores(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    labeled: list[dict] = []

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(
        triage_cli,
        "triage_message",
        lambda *a, **k: _result(roles=[_role(resume=Path("/tmp/r.docx"))]),
    )
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)

    def _label_and_archive(service, message_id, label_id, remove_label_ids=None, archive=True):
        labeled.append(
            {
                "message_id": message_id,
                "label_id": label_id,
                "remove": remove_label_ids,
                "archive": archive,
            }
        )

    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", _label_and_archive)

    rc = triage_main(["--db", str(db), "--newer-than", "3"])
    assert rc == 0
    assert labeled and labeled[0]["archive"] is True
    conn = connect(db)
    row = conn.execute("SELECT company FROM job_leads").fetchone()
    assert row["company"] == "Acme"
    conn.close()
    assert "Processed 1" in capsys.readouterr().err


def test_triage_skips_already_processed(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    conn = connect(db)
    record_message_processed(conn, "msg-1", outcome=SKIP, subject="s", from_address="a@b.com")
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)

    rc = triage_main(["--db", str(db)])
    assert rc == 0
    assert "already triaged" in capsys.readouterr().err


def test_triage_stops_cleanly_when_wall_budget_exhausted(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """Soft wall budget: exit 0 mid-batch; remaining messages stay for next run."""
    triaged: list[str] = []
    clock = {"t": 0.0}

    monkeypatch.setattr(triage_cli.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1", "msg-2", "msg-3"])

    def fetch(service, mid):
        return _msg(mid)

    def triage_message(message, **kwargs):
        triaged.append(message.id)
        clock["t"] += 10.0  # each message burns 10s of wall budget
        return _result(mid=message.id, roles=[_role()])

    monkeypatch.setattr(triage_cli, "fetch_message", fetch)
    monkeypatch.setattr(triage_cli, "triage_message", triage_message)

    rc = triage_main(
        [
            "--dry-run",
            "--db",
            str(tmp_path / "leads.db"),
            "--inbox-batch-message-cap",
            "30",
            "--inbox-batch-wall-budget-secs",
            "15",
        ]
    )
    assert rc == 0
    # msg-1 at t=0, finishes at t=10; msg-2 starts at t=10 (<15), finishes at t=20;
    # msg-3 would start at t=20 (>=15) and must not run.
    assert triaged == ["msg-1", "msg-2"]
    err = capsys.readouterr().err
    assert "inbox_batch_wall_budget_secs" in err
    assert "stopped early" in err


def test_triage_error_continues(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["bad", "good"])
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    def fetch(service, mid):
        if mid == "bad":
            raise RuntimeError("boom")
        return _msg(mid)

    monkeypatch.setattr(triage_cli, "fetch_message", fetch)
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, mid="good", roles=[]))

    rc = triage_main(["--db", str(tmp_path / "leads.db"), "--force"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert "errored" in err


def test_triage_job_digest_incomplete_not_archived(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    labeled: list[bool] = []
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg(labels=["INBOX", "Label_99"]))
    monkeypatch.setattr(
        triage_cli,
        "triage_message",
        lambda *a, **k: _result(
            outcome=NEEDS_REVIEW,
            roles=[],
            extraction_complete=False,
            extraction_issue="truncated",
        ),
    )
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: "Label_99")

    def _la(service, message_id, label_id, remove_label_ids=None, archive=True):
        labeled.append(archive)

    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", _la)

    rc = triage_main(["--db", str(tmp_path / "leads.db")])
    assert rc == 0
    assert labeled == [False]
    assert "left in the inbox" in capsys.readouterr().out


def test_triage_force_since_skips_recent(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    conn = connect(db)
    record_message_processed(
        conn,
        "msg-1",
        outcome=SKIP,
        subject="s",
        from_address="a@b.com",
    )
    # Force processed_at into the future relative to --force-since threshold
    conn.execute(
        "UPDATE processed_messages SET processed_at = ? WHERE message_id = ?",
        ("2026-07-10T00:00:00+00:00", "msg-1"),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)

    rc = triage_main(["--db", str(db), "--force-since", "2026-07-01T00:00:00+00:00"])
    assert rc == 0
    assert "already triaged" in capsys.readouterr().err


def test_default_query_does_not_require_inbox():
    """2026-07-18 fix: `Category/recruiter_job` mail on this account was found

    100% archived (0 of 374 in the inbox), with comms-migration's own
    archive-safeguard for this account verified working correctly via a live
    test — so an `in:inbox`-scoped query was silently losing everything
    already archived by the time this script got to it, no matter the cause.
    """
    assert "in:inbox" not in triage_cli.DEFAULT_QUERY
    assert "label:Category/recruiter_job" in triage_cli.DEFAULT_QUERY


def test_print_result_falls_back_to_no_llm_score_when_evaluation_is_none(capsys):
    """Regression test: a role can reach a PURSUE/SKIP/NEEDS_REVIEW outcome on
    the free rule-based score alone (see triage._effective_verdict) — the
    full LLM `evaluation` only runs once that score clears
    `should_run_llm_review`'s gate. `_print_result` crashed with
    `AttributeError: 'NoneType' object has no attribute 'verdict'` on exactly
    this case (found 2026-07-18 running a backfill triage over previously
    archived mail whose extraction-fallback role never cleared the gate)."""
    role = _role(verdict="pass")
    role.package.evaluation = None
    result = _result(outcome=SKIP, roles=[role])
    triage_cli._print_result(result, dry_run=True)
    out = capsys.readouterr().out
    assert "PASS (80%)" in out


def test_triage_live_run_survives_evaluation_none(monkeypatch, mock_gmail, tmp_path: Path):
    """Regression test: `update_llm_evaluation` unconditionally dereferences
    `evaluation.metrics` — calling it with `evaluation=None` (a role that
    reached its verdict on the free rule-based score alone, see
    triage._effective_verdict) crashed the *entire* batch, not just one
    message, partway through a real 176-message backfill on 2026-07-18.
    upsert_lead() already persists the rule-based verdict, so the fix is to
    skip the update_llm_evaluation call entirely when evaluation is None."""
    db = tmp_path / "leads.db"
    role = _role(verdict="pass")
    role.package.evaluation = None

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, roles=[role]))
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db)])
    assert rc == 0
    conn = connect(db)
    row = conn.execute("SELECT company, status, llm_verdict FROM job_leads").fetchone()
    assert row["company"] == "Acme"
    assert row["status"] == "skipped"
    assert row["llm_verdict"] is None  # never backfilled — no full LLM review ran
    conn.close()


def test_triage_json_output_survives_evaluation_none(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """Regression test: the --json summary block was the *fourth* spot in
    this file with the same `evaluation is None` crash (found 2026-07-18) —
    it only fires with --json, so it slipped past every other fix and blew
    up only after an entire real 176-message batch had already finished
    processing, corrupting nothing but losing the final summary."""
    db = tmp_path / "leads.db"
    role = _role(verdict="pass")
    role.package.evaluation = None

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, roles=[role]))
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("[\n") :])
    assert payload[0]["roles"][0]["verdict"] == "pass"
    assert payload[0]["roles"][0]["match_pct"] == 80.0


def test_default_query_excludes_linked():
    """2026-07-22 fix: once a reply is recorded via the existing-lead
    short-circuit and labeled JobTracker/Linked, it must never be picked up
    again by this script's own query — mirrors the exclusions already in
    place for the three outcome labels."""
    assert "-label:JobTracker/Linked" in triage_cli.DEFAULT_QUERY


def test_default_query_excludes_needs_followup():
    """2026-08-01: parked LinkedIn InMails get JobTracker/NeedsFollowup and
    must not be re-listed forever by the recruiter_job query."""
    assert "-label:JobTracker/NeedsFollowup" in triage_cli.DEFAULT_QUERY


def test_triage_routes_linkedin_inmail_through_scan_not_triage_message(
    monkeypatch, mock_gmail, tmp_path: Path, capsys
):
    """hit-reply@ / inmail-hit-reply@ on Category/recruiter_job must never
    run triage_message (that path stamps NEEDS_REVIEW + empty lead_keys and
    poisons scan_communications)."""
    db = tmp_path / "leads.db"
    scanned: list[str] = []

    def _fake_scan(conn, service, message_id, **kwargs):
        scanned.append(message_id)
        return {
            "message_id": message_id,
            "subject": "Senior Data Engineer @ Boomi",
            "tier": "llm_new_lead",
            "reason": "test",
            "action": "new lead created",
            "job_key": "boomi::senior data engineer",
        }

    def _triage_message_must_not_run(*a, **k):
        raise AssertionError("triage_message must not run for LinkedIn personal-reply senders")

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-li"])
    monkeypatch.setattr(
        triage_cli,
        "fetch_message",
        lambda *a, **k: _msg(
            "msg-li",
            from_address="inmail-hit-reply@linkedin.com",
            body_plain="Boomi is hiring a Senior Data Engineer.",
        ),
    )
    monkeypatch.setattr(triage_cli, "triage_message", _triage_message_must_not_run)
    monkeypatch.setattr(triage_cli, "_scan_linkedin_message", _fake_scan)
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)

    rc = triage_main(["--db", str(db), "--llm-fallback"])
    assert rc == 0
    assert scanned == ["msg-li"]
    err = capsys.readouterr().err
    assert "routed 1 LinkedIn" in err


def test_triage_links_reply_by_thread_id_instead_of_retriaging(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """A reply within an existing tracked lead's thread (e.g. a recruiter
    follow-up with no JD in it) must be recorded as a conversation against
    that lead — not independently classified/scored and risk landing on a
    fresh, unrelated SKIP/NEEDS_REVIEW outcome. Regression test for the real
    DIRECTV/Cole Keener thread that ended up carrying both
    JobTracker/NEEDS_REVIEW and JobTracker/SKIP from two different messages."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="DIRECTV", title="Remote Senior Data Engineer", source_message_id="msg-0", source_label="single-jd")
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    # An earlier message in this same thread already got linked to the lead.
    add_job_conversation(
        conn,
        JobConversation(job_key=job_key, message_id="msg-0", thread_id="thread-cole-directv", direction="inbound"),
    )
    conn.close()

    def _triage_message_should_not_run(*a, **k):
        raise AssertionError("triage_message must not run for a message matched to an existing lead")

    labeled: list[dict] = []
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(
        triage_cli,
        "fetch_message",
        lambda *a, **k: _msg("msg-1", thread_id="thread-cole-directv", body_plain="Thanks so much, talk soon!"),
    )
    monkeypatch.setattr(triage_cli, "triage_message", _triage_message_should_not_run)
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "label_and_archive",
        lambda service, message_id, label_id, remove_label_ids=None, archive=True: labeled.append(
            {"message_id": message_id, "label_id": label_id, "archive": archive}
        ),
    )

    rc = triage_main(["--db", str(db)])
    assert rc == 0

    out = capsys.readouterr().out
    assert "[LINKED]" in out
    assert "thread_id" in out

    assert labeled == [{"message_id": "msg-1", "label_id": "id-JobTracker/Linked", "archive": True}]

    conn = connect(db)
    convo = conn.execute(
        "SELECT job_key, thread_id FROM job_conversations WHERE message_id = 'msg-1'"
    ).fetchone()
    assert convo["job_key"] == job_key
    assert convo["thread_id"] == "thread-cole-directv"
    # The lead itself must be untouched — no fresh verdict/status stamped.
    row = conn.execute("SELECT status, verdict FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    assert row["status"] == "new"
    assert row["verdict"] == lead.verdict
    conn.close()


def test_triage_existing_lead_reply_rejection_advances_status(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """2026-07-22 post-application signal wiring: a rejection reply on an
    already-tracked lead's thread must flip that lead's status to
    'rejected' as part of the existing-lead short-circuit, not just get
    archived as an ordinary linked conversation."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="DIRECTV", title="Remote Senior Data Engineer", source_message_id="msg-0", source_label="single-jd")
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    add_job_conversation(
        conn,
        JobConversation(job_key=job_key, message_id="msg-0", thread_id="thread-rej", direction="inbound"),
    )
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(
        triage_cli,
        "fetch_message",
        lambda *a, **k: _msg(
            "msg-1",
            thread_id="thread-rej",
            body_plain="Unfortunately, we have decided to move forward with other candidates.",
        ),
    )
    monkeypatch.setattr(
        triage_cli, "triage_message", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-triage"))
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db)])
    assert rc == 0
    assert "post-application signal: status -> rejected" in capsys.readouterr().out

    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    assert row["status"] == "rejected"
    conn.close()


def test_triage_links_reply_by_contact_email(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """Same short-circuit, but matched via a sender email already on file as
    a contact for a tracked lead (no shared thread id — e.g. the recruiter
    started a new email thread but it's the same person/role)."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="msg-0", source_label="single-jd")
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    add_job_contact(conn, JobContact(job_key=job_key, email="cole@agency.example", role="recruiter"))
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-2"])
    monkeypatch.setattr(
        triage_cli,
        "fetch_message",
        lambda *a, **k: _msg("msg-2", from_address="cole@agency.example", body_plain="Following up on the role."),
    )
    monkeypatch.setattr(
        triage_cli, "triage_message", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-triage"))
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db)])
    assert rc == 0
    assert "matched an existing job via contact_email" in capsys.readouterr().out

    conn = connect(db)
    convo = conn.execute("SELECT job_key FROM job_conversations WHERE message_id = 'msg-2'").fetchone()
    assert convo["job_key"] == job_key
    conn.close()


def test_triage_link_dry_run_writes_nothing(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="msg-0", source_label="single-jd")
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    add_job_conversation(conn, JobConversation(job_key=job_key, message_id="msg-0", thread_id="thread-xyz", direction="inbound"))
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg("msg-1", thread_id="thread-xyz"))

    rc = triage_main(["--dry-run", "--db", str(db)])
    assert rc == 0
    assert "[LINKED]" in capsys.readouterr().out

    conn = connect(db)
    assert conn.execute("SELECT 1 FROM job_conversations WHERE message_id = 'msg-1'").fetchone() is None
    conn.close()


def test_triage_rejection_fallback_matches_untracked_thread_and_marks_rejected(
    monkeypatch, mock_gmail, tmp_path: Path, capsys
):
    """2026-07-31 fix: a rejection email for a lead with no existing thread/
    contact on file (the common ATS-only case — applied via a web form, no
    prior email correspondence, so the free Tier-1/2 match in the main loop
    fails) must not silently vanish as an ordinary SKIP. Regression test for
    the live incident where Pattern, Solace, Lightspeed DMS, Kiddom, and
    OpenTeams rejections all sat unprocessed because pipeline.triage._decide()
    short-circuits Label.REJECTION straight to SKIP with zero lead-matching —
    fixed via a second, paid LLM-fallback match attempt specifically for
    messages the classifier already labeled 'rejection'."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(
        company="Pattern", title="Senior Software Engineer - Backend", source_message_id="msg-0", source_label="single-jd"
    )
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    conn.execute("UPDATE job_leads SET status = 'applied' WHERE normalized_key = ?", (job_key,))
    conn.commit()
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(
        triage_cli,
        "fetch_message",
        lambda *a, **k: _msg(
            "msg-1",
            from_address="no-reply@hire.lever.co",
            body_plain="Unfortunately, we've decided to move forward with other candidates.",
        ),
    )
    # What the real pipeline.triage._decide() produces for a fresh
    # Label.REJECTION message: SKIP, zero extracted roles, classifier_label
    # "rejection" — the free Tier-1/2 match already failed by the time we get
    # here, hence no roles/lead of its own.
    monkeypatch.setattr(
        triage_cli,
        "triage_message",
        lambda *a, **k: MessageTriageResult(
            message_id="msg-1",
            subject="Senior Software Engineer - Backend @ Pattern",
            from_address="no-reply@hire.lever.co",
            outcome=SKIP,
            reason="classified as rejection: subject/body: move forward with other candidate",
            classifier_label="rejection",
            roles=[],
            extraction_complete=True,
        ),
    )

    def fake_match_message_to_job(conn, message, *, direction="inbound", use_llm_fallback=False, llm_model=None):
        if use_llm_fallback:
            return SimpleNamespace(matched=True, job_key=job_key, tier="llm_company_title", extracted_role=None)
        return SimpleNamespace(matched=False, job_key=None, tier="unmatched")

    monkeypatch.setattr(triage_cli, "match_message_to_job", fake_match_message_to_job)
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db), "--llm-fallback"])
    assert rc == 0
    assert "post-application signal (rejection fallback match): status -> rejected" in capsys.readouterr().out

    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    assert row["status"] == "rejected"
    convo = conn.execute("SELECT job_key FROM job_conversations WHERE message_id = 'msg-1'").fetchone()
    assert convo["job_key"] == job_key
    conn.close()


def test_triage_rejection_fallback_noop_without_llm_fallback_flag(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """Without --llm-fallback, a fresh rejection with no thread/contact match
    stays a plain SKIP — no paid LLM call is made, matching the free-by-
    default behavior everywhere else in this script."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(
        company="Pattern", title="Senior Software Engineer - Backend", source_message_id="msg-0", source_label="single-jd"
    )
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    conn.execute("UPDATE job_leads SET status = 'applied' WHERE normalized_key = ?", (job_key,))
    conn.commit()
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg("msg-1", from_address="no-reply@hire.lever.co"))
    monkeypatch.setattr(
        triage_cli,
        "triage_message",
        lambda *a, **k: MessageTriageResult(
            message_id="msg-1",
            subject="s",
            from_address="no-reply@hire.lever.co",
            outcome=SKIP,
            reason="classified as rejection",
            classifier_label="rejection",
            roles=[],
            extraction_complete=True,
        ),
    )

    def fail_if_llm_fallback_requested(conn, message, *, direction="inbound", use_llm_fallback=False, llm_model=None):
        assert not use_llm_fallback, "must never request the paid LLM fallback without --llm-fallback"
        return SimpleNamespace(matched=False, job_key=None, tier="unmatched")

    monkeypatch.setattr(triage_cli, "match_message_to_job", fail_if_llm_fallback_requested)
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db)])
    assert rc == 0
    assert "post-application signal" not in capsys.readouterr().out

    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    assert row["status"] == "applied"  # untouched
    conn.close()


def test_triage_pass_verdict_advances_skipped(monkeypatch, mock_gmail, tmp_path: Path):
    db = tmp_path / "leads.db"
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(
        triage_cli,
        "triage_message",
        lambda *a, **k: _result(outcome=SKIP, roles=[_role(verdict="pass")]),
    )
    monkeypatch.setattr(
        triage_cli.gmail_writer,
        "get_or_create_label",
        lambda service, label: f"id-{label}",
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db)])
    assert rc == 0
    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads").fetchone()
    assert row["status"] == "skipped"
    conn.close()


def test_triage_pass_verdict_keeps_lead_with_unanswered_personal_message(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """LIFE-8: the role is already a lead a recruiter wrote about on LinkedIn."""
    from job_tracker.pipeline.pending_workflow import PASS_KEPT_NOTE

    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(
        company="Acme",
        title="Software Engineer",
        source_message_id="li-1",
        source_label="linkedin_message",
        jd_text="JD text",
    )
    upsert_lead(conn, lead)
    add_job_contact(conn, JobContact(job_key=lead.normalized_key, name="Pat Example", email="pat@staffing.example"))
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id="li-1",
            channel="linkedin",
            direction="inbound",
            summary="A role you may like",
            body_text="Hi Shawn, I have a role for you. Can we talk this week?",
        ),
    )
    conn.close()

    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["msg-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(
        triage_cli,
        "triage_message",
        lambda *a, **k: _result(outcome=SKIP, roles=[_role(verdict="pass")]),
    )
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: None)

    rc = triage_main(["--db", str(db)])
    assert rc == 0
    assert "kept open as a low match" in capsys.readouterr().out
    conn = connect(db)
    row = conn.execute("SELECT status, notes FROM job_leads").fetchone()
    conn.close()
    assert row["status"] == "new"
    assert PASS_KEPT_NOTE in (row["notes"] or "")


def _self_forward_msg() -> EmailMessage:
    return EmailMessage(
        id="fwd-1",
        from_address="Shawn Becker <scbboston@gmail.com>",
        subject="Fwd: Data Engineer — Salt Lake City",
        body_plain="> Begin forwarded message:\n> From: Alerts <alerts@board.example>\n",
        label_ids=["INBOX"],
    )


def _gmail_writes(monkeypatch) -> list[tuple]:
    writes: list[tuple] = []
    monkeypatch.setattr(triage_cli.gmail_writer, "get_or_create_label", lambda service, label: f"id-{label}")
    monkeypatch.setattr(triage_cli.gmail_writer, "find_label_id", lambda *a, **k: None)
    monkeypatch.setattr(triage_cli.gmail_writer, "label_and_archive", lambda *a, **k: writes.append(a))
    return writes


def test_offline_run_leaves_a_self_forward_for_the_live_run(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    writes = _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["fwd-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _self_forward_msg())
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: pytest.fail("not routed as a digest"))
    monkeypatch.setattr(triage_cli, "triage_self_forward", lambda *a, **k: pytest.fail("needs a live run"))

    assert triage_main(["--db", str(db), "--offline", "--no-generate"]) == 0

    captured = capsys.readouterr()
    assert "[FORWARD]" in captured.out
    assert "1 forward(s) from Shawn left for the next live run" in captured.err
    assert writes == []
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM processed_messages").fetchone()[0] == 0
    conn.close()


def test_live_self_forward_with_a_pass_verdict_stays_open(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    writes = _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["fwd-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _self_forward_msg())
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: pytest.fail("not routed as a digest"))
    pick = _result(outcome=SKIP, mid="fwd-1", roles=[_role(verdict="pass")])
    pick.is_pick = True
    monkeypatch.setattr(triage_cli, "triage_self_forward", lambda *a, **k: pick)

    assert triage_main(["--db", str(db)]) == 0

    assert "kept open: Shawn forwarded this posting himself" in capsys.readouterr().out
    assert len(writes) == 1
    conn = connect(db)
    assert conn.execute("SELECT status FROM job_leads").fetchone()["status"] == "new"
    # The poster is a job board's alerts@ sender, so no contact is stored.
    assert conn.execute("SELECT COUNT(*) FROM job_contacts").fetchone()[0] == 0
    row = conn.execute("SELECT outcome, lead_keys FROM processed_messages WHERE message_id = 'fwd-1'").fetchone()
    assert row["outcome"] == SKIP and "acme::software engineer" in row["lead_keys"]
    conn.close()


def test_unreadable_self_forward_is_reported(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["fwd-1"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _self_forward_msg())

    assert triage_main(["--db", str(db)]) == 0

    assert "[ERROR] fwd-1: self-forward not read: no job listing found" in capsys.readouterr().err
    conn = connect(db)
    row = conn.execute("SELECT outcome FROM processed_messages WHERE message_id = 'fwd-1'").fetchone()
    assert row["outcome"] == NEEDS_REVIEW
    conn.close()


# --- nested forwards and repeat messages from the same poster (ING-1c) ------

_PITCH = (
    "Hi Shawn,\n\nI have a W2 role you may like.\n\nPosition: {title}\nLocation: Remote\n\n"
    "Thanks,\nJane Doe\nTechnical Recruiter\nNorthwind Data Inc.\njane.doe@northwinddata.com\n"
)


def _nested_forward(mid: str, title: str = "Senior Data Engineer") -> EmailMessage:
    body = (
        "---------- Forwarded message ---------\n"
        "From: Shawn Becker <sbecker11@icloud.com>\n"
        f"Subject: Fwd: {title} - remote W2\n\n\n"
        "Begin forwarded message:\n\n"
        "From: Jane Doe <jane.doe@northwinddata.com>\n"
        f"Subject: {title} - remote W2\n\n" + _PITCH.format(title=title)
    )
    return EmailMessage(
        id=mid,
        thread_id=f"t-{mid}",
        from_address="scbboston@gmail.com",
        subject=f"Fwd: Fwd: {title} - remote W2",
        body_plain=body,
        label_ids=["INBOX"],
    )


def _direct(mid: str, title: str) -> EmailMessage:
    return EmailMessage(
        id=mid,
        thread_id=f"t-{mid}",
        from_address="jane.doe@northwinddata.com",
        subject=f"{title} - remote W2",
        body_plain=_PITCH.format(title=title),
        label_ids=["INBOX"],
    )


def _run_messages(monkeypatch, db: Path, messages: list[EmailMessage]) -> None:
    by_id = {m.id: m for m in messages}
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: list(by_id))
    monkeypatch.setattr(triage_cli, "fetch_message", lambda service, mid, **k: by_id[mid])
    assert triage_main(["--db", str(db), "--no-generate"]) == 0


def _first_pick(monkeypatch, mock_gmail, tmp_path: Path) -> tuple[Path, str]:
    """Shawn's first nested forward of Jane's pitch, stored as a scored lead."""
    from job_tracker.pipeline import triage as triage_mod

    db = tmp_path / "leads.db"
    _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_mod, "resolve_jd_text", lambda *a, **k: ("", False, ""))
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: pytest.fail("a pick is not a digest"))
    _run_messages(monkeypatch, db, [_nested_forward("fwd-1")])
    conn = connect(db)
    lead = conn.execute("SELECT normalized_key, company, title, verdict FROM job_leads").fetchone()
    assert (lead["company"], lead["title"]) == ("Northwind Data Inc", "Senior Data Engineer")
    contact = conn.execute("SELECT name, email FROM job_contacts").fetchone()
    assert (contact["name"], contact["email"]) == ("Jane Doe", "jane.doe@northwinddata.com")
    # Shawn has since scored and moved it on; a repeat must not undo that.
    conn.execute(
        "UPDATE job_leads SET status = 'pursued', verdict = 'pursue', match_pct = 88 WHERE normalized_key = ?",
        (lead["normalized_key"],),
    )
    conn.commit()
    conn.close()
    return db, lead["normalized_key"]


def _lead_state(db: Path) -> list[tuple]:
    conn = connect(db)
    rows = [
        tuple(r)
        for r in conn.execute("SELECT normalized_key, status, verdict, match_pct FROM job_leads ORDER BY 1")
    ]
    conn.close()
    return rows


def test_repeat_forward_of_the_same_email_links_without_rescoring(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db, key = _first_pick(monkeypatch, mock_gmail, tmp_path)
    monkeypatch.setattr(triage_cli, "triage_self_forward", lambda *a, **k: pytest.fail("a repeat is not re-scored"))

    _run_messages(monkeypatch, db, [_nested_forward("fwd-2")])

    out = capsys.readouterr().out
    assert "[LINKED]" in out and "self_forward_repeat" in out
    assert _lead_state(db) == [(key, "pursued", "pursue", 88.0)]
    conn = connect(db)
    # The same email twice is one conversation (find_duplicate_inbound).
    assert [r["message_id"] for r in conn.execute("SELECT message_id FROM job_conversations")] == ["fwd-1"]
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(DISTINCT email) FROM job_contacts").fetchone()[0] == 1
    conn.close()


def test_direct_mail_from_the_poster_on_the_same_role_links(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db, key = _first_pick(monkeypatch, mock_gmail, tmp_path)
    follow_up = _direct("direct-1", "Senior Data Engineer")
    follow_up.body_plain = "Hi Shawn, the team can talk Tuesday.\n\nPosition: Senior Data Engineer\n\nJane"
    _run_messages(monkeypatch, db, [follow_up])
    assert "[LINKED]" in capsys.readouterr().out
    assert _lead_state(db) == [(key, "pursued", "pursue", 88.0)]
    conn = connect(db)
    assert [r["message_id"] for r in conn.execute("SELECT message_id FROM job_conversations ORDER BY id")] == [
        "fwd-1",
        "direct-1",
    ]
    conn.close()


def test_the_poster_on_a_different_role_is_a_new_lead(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    db, key = _first_pick(monkeypatch, mock_gmail, tmp_path)
    new_role = _result(
        outcome=NEEDS_REVIEW,
        mid="direct-2",
        roles=[_role(verdict="review")],
    )
    new_role.roles[0].lead.company, new_role.roles[0].lead.title = "Northwind Data Inc", "Staff Platform Engineer"
    routed: list[str] = []
    monkeypatch.setattr(triage_cli, "triage_message", lambda m, **k: routed.append(m.id) or new_role)

    _run_messages(
        monkeypatch,
        db,
        [_direct("direct-2", "Staff Platform Engineer"), _nested_forward("fwd-3", "Staff Platform Engineer")],
    )

    assert routed == ["direct-2"]
    keys = [row[0] for row in _lead_state(db)]
    assert key in keys and "northwind data inc::staff platform engineer" in keys
    assert dict((r[0], r[1:]) for r in _lead_state(db))[key] == ("pursued", "pursue", 88.0)
    out = capsys.readouterr().out
    assert "[LINKED]" in out  # the forward of the new role repeats the direct mail's lead


# --- forwards with no posting are matched or parked (ING-1d) ----------------

_NOTE_FORWARD_BODY = (
    "---------- Forwarded message ---------\n"
    "From: Jane Doe <jane.doe@northwinddata.com>\n"
    "Subject: Checking in\n\n"
    "Hi Shawn, are you free for a quick call this week? I may have something that fits.\n\nJane\n"
)


def _note_forward(mid: str = "fwd-note") -> EmailMessage:
    return EmailMessage(
        id=mid,
        thread_id=f"t-{mid}",
        from_address="Shawn Becker <scbboston@gmail.com>",
        subject="Fwd: Checking in",
        body_plain=_NOTE_FORWARD_BODY,
        label_ids=["INBOX"],
    )


def test_forward_with_no_posting_is_parked_for_clarify(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    from job_tracker.pipeline import triage as triage_mod

    db = tmp_path / "leads.db"
    _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_mod, "resolve_jd_text", lambda *a, **k: pytest.fail("no role to look up"))
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: pytest.fail("a forward is not a digest"))

    _run_messages(monkeypatch, db, [_note_forward()])

    captured = capsys.readouterr()
    assert "[ERROR] fwd-note: self-forward not read: no job listing found" in captured.err
    assert "[UNMATCHED] forward from jane.doe@northwinddata.com parked for Clarify" in captured.out
    conn = connect(db)
    row = conn.execute("SELECT from_address, subject, body_text FROM unmatched_messages").fetchone()
    assert row["from_address"] == "jane.doe@northwinddata.com"
    assert row["subject"] == "Checking in"
    assert "quick call" in row["body_text"] and "Forwarded message" not in row["body_text"]
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 0
    assert conn.execute("SELECT outcome FROM processed_messages").fetchone()["outcome"] == NEEDS_REVIEW
    conn.close()


def test_forwarded_job_alert_with_no_pick_is_not_parked(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    """MAT-9: a digest of job searches names no posting and has nobody to answer."""
    from dataclasses import replace

    from job_tracker.pipeline import triage as triage_mod

    db = tmp_path / "leads.db"
    _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_mod, "resolve_jd_text", lambda *a, **k: pytest.fail("no role to look up"))
    alert = replace(
        _note_forward("fwd-alert"),
        body_plain=(
            "---------- Forwarded message ---------\n"
            "From: Jobcase <email@umail.jobcase.com>\n"
            "Subject: Checking in\n\n"
            "Recommended for Shawn\nTop 10 job searches near Lehi, UT\nView all jobs\n"
        ),
    )

    _run_messages(monkeypatch, db, [alert])

    out = capsys.readouterr().out
    assert "[DIGEST] forwarded job alert from email@umail.jobcase.com not parked (MAT-9)" in out
    assert "parked for Clarify" not in out
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM unmatched_messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 0
    assert conn.execute("SELECT outcome FROM processed_messages").fetchone()["outcome"] == NEEDS_REVIEW
    conn.close()


def test_forward_with_no_posting_from_a_known_contact_links_to_their_lead(
    monkeypatch, mock_gmail, tmp_path: Path, capsys
):
    db, key = _first_pick(monkeypatch, mock_gmail, tmp_path)
    capsys.readouterr()

    _run_messages(monkeypatch, db, [_note_forward()])

    out = capsys.readouterr().out
    assert "[LINKED] Checking in  <jane.doe@northwinddata.com>  (fwd-note)" in out
    assert _lead_state(db) == [(key, "pursued", "pursue", 88.0)]
    conn = connect(db)
    ids = [r["message_id"] for r in conn.execute("SELECT message_id FROM job_conversations ORDER BY id")]
    assert ids == ["fwd-1", "fwd-note"]
    assert conn.execute("SELECT COUNT(*) FROM unmatched_messages").fetchone()[0] == 0
    conn.close()


def test_dry_run_does_not_park_a_forward_with_no_posting(monkeypatch, mock_gmail, tmp_path: Path, capsys):
    from job_tracker.pipeline import triage as triage_mod

    db = tmp_path / "leads.db"
    _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_mod, "resolve_jd_text", lambda *a, **k: pytest.fail("no role to look up"))
    monkeypatch.setattr(triage_cli, "list_message_ids", lambda *a, **k: ["fwd-note"])
    monkeypatch.setattr(triage_cli, "fetch_message", lambda *a, **k: _note_forward())

    assert triage_main(["--db", str(db), "--no-generate", "--dry-run"]) == 0

    assert "parked for Clarify" in capsys.readouterr().out
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM unmatched_messages").fetchone()[0] == 0
    conn.close()


# --- a forwarded alert stores only the picked job's lines (ING-1e) ----------

_ALERT_FORWARD_BODY = "\n".join(
    [
        "Begin forwarded message:",
        "",
        'From: "Indeed" <donotreply@jobalert.indeed.com>',
        "Subject: Staff Engineer at Fanfare Inc. 1 more job in Remote",
        "",
        "Senior Software Engineer <https://www.indeed.com/rc/clk/dl?jk=aaa111&from=ja>",
        "Blockworks",
        "Remote",
        "Staff Engineer <https://www.indeed.com/rc/clk/dl?jk=bbb222&from=ja>",
        "Fanfare Inc.",
        "New York, NY",
        "$144,000 - $237,000 a year",
    ]
)


def _alert_forward(mid: str) -> EmailMessage:
    return EmailMessage(
        id=mid,
        thread_id=f"t-{mid}",
        from_address="Shawn Becker <scbboston@gmail.com>",
        subject="Fwd: Staff Engineer at Fanfare Inc. 1 more job in Remote",
        body_plain=_ALERT_FORWARD_BODY,
        label_ids=["INBOX"],
    )


def test_forwarded_alert_stores_only_the_picked_job_new_and_repeat(monkeypatch, mock_gmail, tmp_path: Path):
    from job_tracker.pipeline import triage as triage_mod

    db = tmp_path / "leads.db"
    _gmail_writes(monkeypatch)
    monkeypatch.setattr(triage_mod, "resolve_jd_text", lambda *a, **k: ("", False, ""))
    monkeypatch.setattr(triage_cli, "triage_message", lambda *a, **k: pytest.fail("a pick is not a digest"))

    _run_messages(monkeypatch, db, [_alert_forward("fwd-a")])
    _run_messages(monkeypatch, db, [_alert_forward("fwd-b")])

    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 1
    bodies = [r["body_text"] for r in conn.execute("SELECT body_text FROM job_conversations ORDER BY id")]
    conn.close()
    assert len(bodies) >= 1
    for body in bodies:
        assert "Title: Staff Engineer" in body and "Company: Fanfare Inc." in body
        assert "Link: https://www.indeed.com/viewjob?jk=bbb222" in body
        assert "Blockworks" not in body
