"""Tests for triage_imap_inbox CLI with IMAP + triage mocked."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.cli import triage_imap_inbox as imap_cli
from job_tracker.cli.triage_imap_inbox import main as imap_main
from job_tracker.email.models import EmailMessage, ExtractedRole
from job_tracker.pipeline.comms_match import MatchOutcome
from job_tracker.pipeline.llm_apply import EvaluationResult, TwoTierPackageResult
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, upsert_lead
from job_tracker.pipeline.models import JobContact, JobConversation
from job_tracker.pipeline.triage import MessageTriageResult, RoleOutcome, NEEDS_REVIEW, PURSUE, SKIP
from job_tracker.scoring.scorer import ScoreResult


def _msg(
    mid: str = "imap:<msg-1>",
    *,
    from_address: str = "recruiter@acme.example",
    thread_id: str = "",
    subject: str = "Software Engineer @ Acme",
    body_plain: str = "We are hiring.",
) -> EmailMessage:
    return EmailMessage(
        id=mid,
        from_address=from_address,
        subject=subject,
        body_plain=body_plain,
        thread_id=thread_id,
        label_ids=["INBOX"],
    )


def _role(verdict: str = "pursue", resume: Path | None = None) -> RoleOutcome:
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="imap:<msg-1>", source_label="single-jd", jd_text="JD text")
    package = TwoTierPackageResult(
        no_llm_score=ScoreResult(match_pct=80.0, verdict=verdict),
        evaluation=EvaluationResult(verdict=verdict, match_pct=80.0, rationale="ok"),
        resume_path=resume,
        cover_letter_path=resume,
        jd_path=Path("/tmp/Acme/jd.docx") if resume else None,
        full_llm_review_path=Path("/tmp/Acme/review.docx") if resume else None,
        warnings=[],
    )
    return RoleOutcome(lead=lead, package=package)


def _result(outcome: str = PURSUE, *, mid: str = "imap:<msg-1>", roles: list[RoleOutcome] | None = None) -> MessageTriageResult:
    return MessageTriageResult(
        message_id=mid,
        subject="Software Engineer @ Acme",
        from_address="recruiter@acme.example",
        outcome=outcome,
        reason="test",
        classifier_label="single-jd",
        roles=roles if roles is not None else [_role()],
        extraction_complete=True,
        extraction_issue="",
    )


@pytest.fixture()
def mock_imap(monkeypatch):
    fake_conn = SimpleNamespace(name="fake-imap-conn", logout=lambda: None)
    monkeypatch.setattr(
        imap_cli,
        "ImapAccount",
        SimpleNamespace(
            from_env=lambda prefix: SimpleNamespace(host="h", port=993, user="u", password="p"),  # pragma: allowlist secret
            from_env_if_configured=lambda prefix: SimpleNamespace(host="h", port=993, user="u", password="p"),  # pragma: allowlist secret
        ),
    )
    monkeypatch.setattr(imap_cli, "connect", lambda account: fake_conn)
    monkeypatch.setattr(imap_cli, "ensure_folder", lambda conn, folder: None)
    moves: list[dict] = []
    monkeypatch.setattr(
        imap_cli,
        "move_message",
        lambda conn, uid, *, from_folder, to_folder: moves.append({"uid": uid, "from": from_folder, "to": to_folder}),
    )
    return SimpleNamespace(conn=fake_conn, moves=moves)


def test_triage_imap_no_messages(monkeypatch, mock_imap, tmp_path: Path, capsys):
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: [])
    rc = imap_main(["--dry-run", "--db", str(tmp_path / "leads.db")])
    assert rc == 0
    assert "No messages" in capsys.readouterr().err


def test_triage_imap_dry_run_prints_and_writes_nothing(monkeypatch, mock_imap, tmp_path: Path, capsys):
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(roles=[_role(resume=Path("/t/r.docx"))]))

    rc = imap_main(["--dry-run", "--db", str(tmp_path / "leads.db")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[PURSUE]" in out
    assert "dry run" in out
    assert mock_imap.moves == []


def test_triage_imap_live_moves_and_stores(monkeypatch, mock_imap, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(roles=[_role(resume=Path("/tmp/r.docx"))]))

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    assert mock_imap.moves == [{"uid": "1", "from": "INBOX", "to": "INBOX.JobTracker.PURSUE"}]
    conn = connect(db)
    row = conn.execute("SELECT company FROM job_leads").fetchone()
    assert row["company"] == "Acme"
    conn.close()
    assert "Processed 1" in capsys.readouterr().err


def test_triage_imap_files_linkedin_notifications_without_llm(monkeypatch, mock_imap, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(
        imap_cli,
        "fetch_message",
        lambda *a, **k: _msg(from_address="messages-noreply@linkedin.com", subject="Your full LinkedIn data archive is ready!"),
    )

    def no_triage(*a, **k):
        raise AssertionError("LinkedIn notifications must not reach triage")

    monkeypatch.setattr(imap_cli, "triage_message", no_triage)
    monkeypatch.setattr(imap_cli, "match_message_to_job", no_triage)

    assert imap_main(["--db", str(db), "--llm-fallback"]) == 0
    assert mock_imap.moves == [{"uid": "1", "from": "INBOX", "to": "INBOX.JobTracker.SKIP"}]
    conn = connect(db)
    assert conn.execute("SELECT outcome FROM processed_messages").fetchone()["outcome"] == "PLATFORM_NOISE"
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 0
    conn.close()
    assert "LinkedIn notification" in capsys.readouterr().err


def test_triage_imap_skips_already_seen(monkeypatch, mock_imap, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="imap:<msg-1>", source_label="single-jd")
    upsert_lead(conn, lead)
    add_job_conversation(conn, JobConversation(job_key=lead.normalized_key, message_id="imap:<msg-1>", direction="inbound"))
    conn.close()

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg())

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    assert "already triaged" in capsys.readouterr().err
    assert mock_imap.moves == []


def test_triage_imap_links_reply_by_thread_id(monkeypatch, mock_imap, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="DIRECTV", title="Remote Senior Data Engineer", source_message_id="imap:<msg-0>", source_label="single-jd")
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    add_job_conversation(conn, JobConversation(job_key=job_key, message_id="imap:<msg-0>", thread_id="thread-cole", direction="inbound"))
    conn.close()

    def _triage_should_not_run(*a, **k):
        raise AssertionError("triage_message must not run for a message matched to an existing lead")

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg("imap:<msg-1>", thread_id="thread-cole", body_plain="Thanks, talk soon!"))
    monkeypatch.setattr(imap_cli, "triage_message", _triage_should_not_run)

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[LINKED]" in out
    assert mock_imap.moves == [{"uid": "1", "from": "INBOX", "to": "INBOX.JobTracker.Linked"}]

    conn = connect(db)
    convo = conn.execute("SELECT job_key FROM job_conversations WHERE message_id = 'imap:<msg-1>'").fetchone()
    assert convo["job_key"] == job_key
    conn.close()


def test_triage_imap_existing_lead_interview_invite_advances_status(monkeypatch, mock_imap, tmp_path: Path, capsys):
    """2026-07-22 post-application signal wiring: an interview invite on an
    already-tracked lead's thread must advance that lead to 'interviewing'."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="imap:<msg-0>", source_label="single-jd", status="applied")
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    add_job_conversation(conn, JobConversation(job_key=job_key, message_id="imap:<msg-0>", thread_id="thread-int", direction="inbound"))
    conn.close()

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(
        imap_cli,
        "fetch_message",
        lambda *a, **k: _msg(
            "imap:<msg-1>", thread_id="thread-int", body_plain="We'd like to schedule an interview with you next week."
        ),
    )
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-triage")))

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    assert "post-application signal: status -> interviewing" in capsys.readouterr().out

    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    assert row["status"] == "interviewing"
    conn.close()


def test_triage_imap_rejection_fallback_matches_untracked_thread_and_marks_rejected(
    monkeypatch, mock_imap, tmp_path: Path, capsys
):
    """2026-07-31 fix, mirroring triage_recruiter_inbox.py's identical bug: a
    rejection email with no existing thread/contact on file must not
    silently vanish as an ordinary SKIP just because it arrived via IMAP
    (shawn.becker@spexture.com) instead of Gmail."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(
        company="Pattern",
        title="Senior Software Engineer - Backend",
        source_message_id="imap:<msg-0>",
        source_label="single-jd",
    )
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    conn.execute("UPDATE job_leads SET status = 'applied' WHERE normalized_key = ?", (job_key,))
    conn.commit()
    conn.close()

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(
        imap_cli,
        "fetch_message",
        lambda *a, **k: _msg(
            "imap:<msg-1>",
            from_address="no-reply@hire.lever.co",
            body_plain="Unfortunately, we've decided to move forward with other candidates.",
        ),
    )
    monkeypatch.setattr(
        imap_cli,
        "triage_message",
        lambda *a, **k: MessageTriageResult(
            message_id="imap:<msg-1>",
            subject="Senior Software Engineer - Backend @ Pattern",
            from_address="no-reply@hire.lever.co",
            outcome=SKIP,
            reason="classified as rejection",
            classifier_label="rejection",
            roles=[],
            extraction_complete=True,
        ),
    )

    def fake_match_message_to_job(conn, message, *, direction="inbound", use_llm_fallback=False, llm_model=None):
        if use_llm_fallback:
            return MatchOutcome(job_key, "llm_company_title", "matched")
        return MatchOutcome(None, "unmatched", "no match")

    monkeypatch.setattr(imap_cli, "match_message_to_job", fake_match_message_to_job)

    rc = imap_main(["--db", str(db), "--llm-fallback"])
    assert rc == 0
    assert "post-application signal (rejection fallback match): status -> rejected" in capsys.readouterr().out

    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    assert row["status"] == "rejected"
    convo = conn.execute("SELECT job_key FROM job_conversations WHERE message_id = 'imap:<msg-1>'").fetchone()
    assert convo["job_key"] == job_key
    conn.close()


def test_triage_imap_rejection_fallback_noop_without_llm_fallback_flag(monkeypatch, mock_imap, tmp_path: Path, capsys):
    """Without --llm-fallback, a fresh rejection with no thread/contact match
    stays a plain SKIP — no paid LLM call is made."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(
        company="Pattern",
        title="Senior Software Engineer - Backend",
        source_message_id="imap:<msg-0>",
        source_label="single-jd",
    )
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    conn.execute("UPDATE job_leads SET status = 'applied' WHERE normalized_key = ?", (job_key,))
    conn.commit()
    conn.close()

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg("imap:<msg-1>", from_address="no-reply@hire.lever.co"))
    monkeypatch.setattr(
        imap_cli,
        "triage_message",
        lambda *a, **k: MessageTriageResult(
            message_id="imap:<msg-1>",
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
        return MatchOutcome(None, "unmatched", "no match")

    monkeypatch.setattr(imap_cli, "match_message_to_job", fail_if_llm_fallback_requested)

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    assert "post-application signal" not in capsys.readouterr().out

    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    assert row["status"] == "applied"
    conn.close()


def test_triage_imap_linkedin_reply_matched_existing_lead(monkeypatch, mock_imap, tmp_path: Path, capsys):
    """hit-reply@linkedin.com mail with a thread/contact match is handled by
    the LinkedIn-reply branch, not the generic classify()/triage_message()
    path — see module docstring's "Two branches" section."""
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="imap:<msg-0>", source_label="single-jd")
    upsert_lead(conn, lead)
    job_key = lead.normalized_key
    add_job_contact(conn, JobContact(job_key=job_key, email="cole@agency.example", role="recruiter"))
    conn.close()

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(
        imap_cli,
        "fetch_message",
        lambda *a, **k: _msg("imap:<msg-1>", from_address="hit-reply@linkedin.com", body_plain="Cole: following up on the role."),
    )

    def _match(conn, message, *, direction, use_llm_fallback=False, llm_model=None):
        return MatchOutcome(job_key, "contact_email", "matched")

    monkeypatch.setattr(imap_cli, "match_message_to_job", _match)
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not classify a LinkedIn reply generically")))

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[LINKEDIN-REPLY]" in out
    assert mock_imap.moves == [{"uid": "1", "from": "INBOX", "to": "INBOX.JobTracker.Linked"}]

    conn = connect(db)
    convo = conn.execute("SELECT job_key FROM job_conversations WHERE message_id = 'imap:<msg-1>'").fetchone()
    assert convo["job_key"] == job_key
    conn.close()


def test_triage_imap_linkedin_reply_unmatched_parks_in_needs_followup(monkeypatch, mock_imap, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(
        imap_cli,
        "fetch_message",
        lambda *a, **k: _msg("imap:<msg-1>", from_address="inmail-hit-reply@linkedin.com", body_plain="Someone replied."),
    )

    def _match(conn, message, *, direction, use_llm_fallback=False, llm_model=None):
        return MatchOutcome(None, "unmatched", "no match")

    monkeypatch.setattr(imap_cli, "match_message_to_job", _match)

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    assert mock_imap.moves == [{"uid": "1", "from": "INBOX", "to": "INBOX.JobTracker.NeedsFollowup"}]

    conn = connect(db)
    row = conn.execute("SELECT 1 FROM unmatched_messages WHERE message_id = 'imap:<msg-1>'").fetchone()
    assert row is not None
    conn.close()


def test_triage_imap_linkedin_reply_new_lead_candidate_creates_stub(monkeypatch, mock_imap, tmp_path: Path, capsys):
    db = tmp_path / "leads.db"

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(
        imap_cli,
        "fetch_message",
        lambda *a, **k: _msg("imap:<msg-1>", from_address="hit-reply@linkedin.com", body_plain="AI Engineer role at Clevanoo, remote."),
    )

    role = ExtractedRole(company="Clevanoo", title="AI Engineer", confidence=0.9, snippet="AI Engineer role at Clevanoo, remote.")

    def _match(conn, message, *, direction, use_llm_fallback=False, llm_model=None):
        return MatchOutcome(None, "llm_new_lead", "new lead", extracted_role=role)

    monkeypatch.setattr(imap_cli, "match_message_to_job", _match)

    rc = imap_main(["--db", str(db)])
    assert rc == 0
    assert mock_imap.moves == [{"uid": "1", "from": "INBOX", "to": "INBOX.JobTracker.Linked"}]

    conn = connect(db)
    row = conn.execute("SELECT company, title FROM job_leads WHERE company = 'Clevanoo'").fetchone()
    assert row is not None
    assert row["title"] == "AI Engineer"
    conn.close()


def test_triage_imap_error_continues(monkeypatch, mock_imap, tmp_path: Path, capsys):
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["bad", "good"])

    def fetch(conn, uid, *, folder):
        if uid == "bad":
            raise RuntimeError("boom")
        return _msg("imap:<good>")

    monkeypatch.setattr(imap_cli, "fetch_message", fetch)
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, mid="imap:<good>", roles=[]))

    rc = imap_main(["--db", str(tmp_path / "leads.db"), "--force"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert "errored" in err


def test_triage_imap_gone_uid_skipped_without_retry_list(monkeypatch, mock_imap, tmp_path: Path, capsys):
    """Regression: Invalid messageset / already-expunged UIDs must not join the
    forever-retry errored list (Check Inbox Now / triage_imap_now noise)."""
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["gone", "good"])

    def fetch(conn, uid, *, folder):
        if uid == "gone":
            raise imap_cli.ImapMessageGoneError("IMAP uid=gone no longer in 'INBOX'")
        return _msg("imap:<good>")

    monkeypatch.setattr(imap_cli, "fetch_message", fetch)
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, mid="imap:<good>", roles=[]))

    rc = imap_main(["--db", str(tmp_path / "leads.db"), "--force"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "[GONE]" in err
    assert "already gone" in err
    assert "errored" not in err
    assert mock_imap.moves == [{"uid": "good", "from": "INBOX", "to": "INBOX.JobTracker.SKIP"}]


def test_triage_imap_gone_during_file_keeps_triage_and_skips_retry(
    monkeypatch, mock_imap, tmp_path: Path, capsys
):
    """Fetch+triage succeed, but IMAP source is gone at move time → [GONE], not errored."""
    db = tmp_path / "leads.db"
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["vanished"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg("imap:<vanished>"))
    monkeypatch.setattr(
        imap_cli,
        "triage_message",
        lambda *a, **k: _result(outcome=SKIP, mid="imap:<vanished>", roles=[]),
    )

    def boom_move(conn, uid, *, from_folder, to_folder):
        raise imap_cli.ImapMessageGoneError(f"IMAP uid={uid} gone before copy from {from_folder!r}")

    monkeypatch.setattr(imap_cli, "move_message", boom_move)

    rc = imap_main(["--db", str(db), "--force"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "[GONE]" in err
    assert "triage stored" in err
    assert "errored" not in err

    conn = connect(db)
    row = conn.execute(
        "SELECT outcome FROM processed_messages WHERE message_id = ?",
        ("imap:<vanished>",),
    ).fetchone()
    conn.close()
    assert row is not None
    assert row["outcome"] == SKIP


def test_personal_mailbox_and_newer_than_are_recognized(monkeypatch, mock_imap, tmp_path: Path):
    """Regression: run_cycle.sh passed these flags and argparse exited 2, HALTing the schedule."""
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: [])
    rc = imap_main(
        [
            "--imap-prefix",
            "ICLOUD",
            "--personal-mailbox",
            "--newer-than",
            "14",
            "--llm-fallback",
            "--inbox-batch-message-cap",
            "30",
            "--inbox-batch-wall-budget-secs",
            "600",
            "--db",
            str(tmp_path / "leads.db"),
            "--dry-run",
        ]
    )
    assert rc == 0


def test_personal_mailbox_skips_when_unconfigured(monkeypatch, capsys):
    monkeypatch.setattr(
        imap_cli,
        "ImapAccount",
        SimpleNamespace(
            from_env_if_configured=lambda prefix: None,
            from_env=lambda prefix: (_ for _ in ()).throw(AssertionError("must not require credentials")),
        ),
    )
    connected: list = []
    monkeypatch.setattr(imap_cli, "connect", lambda account: connected.append(account))
    rc = imap_main(["--personal-mailbox", "--imap-prefix", "ICLOUD", "--newer-than", "14"])
    assert rc == 0
    assert connected == []
    assert "not configured" in capsys.readouterr().err


def test_newer_than_uses_imap_since_criteria(monkeypatch, mock_imap, tmp_path: Path):
    seen: dict = {}

    def list_uids(*a, **k):
        seen.update(k)
        return []

    monkeypatch.setattr(imap_cli, "list_message_uids", list_uids)
    rc = imap_main(["--dry-run", "--db", str(tmp_path / "leads.db"), "--newer-than", "14"])
    assert rc == 0
    assert str(seen.get("criteria") or "").startswith("SINCE ")


def test_personal_mailbox_does_not_move_mail(monkeypatch, mock_imap, tmp_path: Path):
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(roles=[_role(resume=Path("/tmp/r.docx"))]))

    rc = imap_main(["--db", str(tmp_path / "leads.db"), "--personal-mailbox"])
    assert rc == 0
    assert mock_imap.moves == []


def test_personal_mailbox_skips_apple_receipts(monkeypatch, mock_imap, tmp_path: Path):
    def _triage(*a, **k):
        raise AssertionError("must not triage Apple receipts")

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(
        imap_cli,
        "fetch_message",
        lambda *a, **k: _msg(from_address="no_reply@email.apple.com"),
    )
    monkeypatch.setattr(imap_cli, "triage_message", _triage)

    rc = imap_main(["--db", str(tmp_path / "leads.db"), "--personal-mailbox"])
    assert rc == 0
    assert mock_imap.moves == []


def test_triage_imap_pass_verdict_advances_skipped(monkeypatch, mock_imap, tmp_path: Path):
    db = tmp_path / "leads.db"
    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, roles=[_role(verdict="pass")]))

    assert imap_main(["--db", str(db)]) == 0
    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads").fetchone()
    conn.close()
    assert row["status"] == "skipped"


def test_triage_imap_pass_verdict_keeps_lead_with_unanswered_personal_message(
    monkeypatch, mock_imap, tmp_path: Path, capsys
):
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

    monkeypatch.setattr(imap_cli, "list_message_uids", lambda *a, **k: ["1"])
    monkeypatch.setattr(imap_cli, "fetch_message", lambda *a, **k: _msg())
    monkeypatch.setattr(imap_cli, "triage_message", lambda *a, **k: _result(outcome=SKIP, roles=[_role(verdict="pass")]))

    assert imap_main(["--db", str(db)]) == 0
    assert "kept open as a low match" in capsys.readouterr().out
    conn = connect(db)
    row = conn.execute("SELECT status, notes FROM job_leads").fetchone()
    conn.close()
    assert row["status"] == "new"
    assert PASS_KEPT_NOTE in (row["notes"] or "")
