"""Message sent? clicks: the argument list built per scheme, and the two
schemes the first test file does not reach (recordreply, declinelead).

Every database is under tmp_path. The detached card refresh the CLIs start
for the real database is replaced with a recorder.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from job_tracker.pipeline import logged_send
from job_tracker.pipeline.logged_send import LoggedSendError, _argv, _main, apply_logged_send
from job_tracker.pipeline.models import JobContact, JobLead, UnmatchedMessage
from job_tracker.pipeline.store import add_job_contact, connect, record_unmatched_message, upsert_lead

DB = Path("/nowhere/leads.db")


@pytest.fixture
def refreshes(monkeypatch):
    """Record card-refresh requests instead of starting a background script."""
    import job_tracker.cli.decline_lead as decline_cli
    import job_tracker.cli.record_unmatched_reply as reply_cli
    import job_tracker.cli.set_lead_status as status_cli

    calls: list[tuple] = []

    def record(db_path, job_key, *, message_id=""):
        calls.append((Path(db_path), job_key, message_id))

    for module in (decline_cli, reply_cli, status_cli):
        if hasattr(module, "spawn_card_refresh"):
            monkeypatch.setattr(module, "spawn_card_refresh", record)
    return calls


def _park(db: Path, message_id: str = "imap:<pitch-1@example.com>") -> None:
    conn = connect(db)
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id=message_id,
            from_address="pat@example.com",
            subject="Platform Engineer opening",
            body_text="Hello,\nOur client needs a platform engineer.\n\nBest regards,\nPat Example",
            direction="inbound",
        ),
    )
    conn.close()


# --- _argv: leadstatus -------------------------------------------------------


def test_leadstatus_argv_carries_reason_channel_and_message():
    argv = _argv(
        DB,
        "leadstatus",
        {
            "key": " acme::engineer ",
            "status": "following_up",
            "reason": "nudged",
            "sent_channel": "email",
            "sent_message": "Hello Pat",
        },
    )
    assert argv == [
        "--db", str(DB), "--key", "acme::engineer", "--status", "following_up",
        "--reason", "nudged", "--sent-channel", "email", "--sent-message", "Hello Pat",
    ]


def test_leadstatus_argv_without_optional_fields_is_key_and_status_only():
    assert _argv(DB, "leadstatus", {"key": "acme::engineer", "status": "applied"}) == [
        "--db", str(DB), "--key", "acme::engineer", "--status", "applied",
    ]


@pytest.mark.parametrize("fields", [{"key": "acme::engineer"}, {"status": "applied"}, {}])
def test_leadstatus_needs_a_lead_and_a_status(fields):
    with pytest.raises(LoggedSendError, match="needs a lead and a status"):
        _argv(DB, "leadstatus", fields)


@pytest.mark.parametrize("extra", [{"sent_channel": "email"}, {"sent_message": "Hello Pat"}])
def test_leadstatus_needs_channel_and_text_together(extra):
    with pytest.raises(LoggedSendError, match="both the channel and the text"):
        _argv(DB, "leadstatus", {"key": "acme::engineer", "status": "applied", **extra})


def test_fill_reply_argv_puts_the_text_on_that_row():
    argv = _argv(
        DB, "leadstatus", {"key": "acme::engineer", "fill_reply": "17", "sent_message": "Thanks, Pat."}
    )
    assert argv == [
        "--db", str(DB), "--key", "acme::engineer", "--fill-reply", "17", "--sent-message", "Thanks, Pat.",
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {"key": "", "fill_reply": "17", "sent_message": "text"},
        {"key": "acme::engineer", "fill_reply": "seventeen", "sent_message": "text"},
        {"key": "acme::engineer", "fill_reply": "17", "sent_message": "  "},
    ],
)
def test_fill_reply_needs_key_numeric_row_and_text(fields):
    with pytest.raises(LoggedSendError, match="Paste the text of your reply first"):
        _argv(DB, "leadstatus", fields)


# --- _argv: recordreply ------------------------------------------------------


def test_recordreply_argv_defaults_the_channel_to_linkedin():
    argv = _argv(DB, "recordreply", {"message_id": "m-1", "text": "On it."})
    assert argv == ["--db", str(DB), "--message-id", "m-1", "--text", "On it.", "--channel", "linkedin"]


def test_recordreply_argv_passes_channel_and_contact_name():
    argv = _argv(
        DB, "recordreply", {"message_id": "m-1", "text": "On it.", "channel": "email", "name": "Pat Example"}
    )
    assert argv[-4:] == ["--channel", "email", "--contact-name", "Pat Example"]


@pytest.mark.parametrize("fields", [{"message_id": "m-1"}, {"text": "On it."}])
def test_recordreply_needs_their_message_and_the_reply(fields):
    with pytest.raises(LoggedSendError, match="recruiter's message and your reply"):
        _argv(DB, "recordreply", fields)


# --- _argv: declinelead ------------------------------------------------------


def test_declinelead_argv_by_key_with_every_optional_field():
    argv = _argv(
        DB,
        "declinelead",
        {
            "reason": "rate_too_low",
            "key": "acme::engineer",
            "message_id": "ignored-when-key-is-set",
            "note": "below floor",
            "channel": "email",
            "letter_text": "No thank you.",
            "company": "Acme",
            "title": "Engineer",
            "contact_name": "Pat Example",
            "letter": "0",
        },
    )
    assert argv == [
        "--db", str(DB), "--reason", "rate_too_low", "--key", "acme::engineer",
        "--note", "below floor", "--channel", "email", "--letter-text", "No thank you.",
        "--company", "Acme", "--title", "Engineer", "--contact-name", "Pat Example", "--no-letter",
    ]


def test_declinelead_argv_by_message_id_keeps_the_letter():
    argv = _argv(DB, "declinelead", {"reason": "location", "message_id": "m-9", "letter": "1"})
    assert argv == ["--db", str(DB), "--reason", "location", "--message-id", "m-9"]


def test_declinelead_needs_a_reason_and_a_lead():
    with pytest.raises(LoggedSendError, match="needs a reason"):
        _argv(DB, "declinelead", {"key": "acme::engineer"})
    with pytest.raises(LoggedSendError, match="needs a lead"):
        _argv(DB, "declinelead", {"reason": "location"})


# --- scheme dispatch ---------------------------------------------------------


def test_unknown_scheme_has_no_api():
    with pytest.raises(LoggedSendError, match="has no API"):
        _argv(DB, "mailto", {"key": "acme::engineer"})
    with pytest.raises(LoggedSendError, match="has no API"):
        _main("mailto")
    with pytest.raises(LoggedSendError, match="has no API"):
        apply_logged_send(DB, {"scheme": "mailto"})


def test_each_scheme_runs_its_own_cli():
    from job_tracker.cli.decline_lead import main as decline_main
    from job_tracker.cli.record_unmatched_reply import main as reply_main
    from job_tracker.cli.set_lead_status import main as status_main

    assert _main("leadstatus") is status_main
    assert _main("recordreply") is reply_main
    assert _main("declinelead") is decline_main


def test_scheme_is_trimmed_and_lowercased_before_dispatch(monkeypatch):
    seen = {}

    def fake_main(argv):
        seen["argv"] = argv
        print("logged")
        return 0

    monkeypatch.setattr(logged_send, "_main", lambda scheme: seen.setdefault("scheme", scheme) and fake_main)
    out = apply_logged_send(DB, {"scheme": "  RecordReply ", "message_id": "m-1", "text": "On it."})
    assert out == "logged"
    assert seen["scheme"] == "recordreply"
    assert seen["argv"][:4] == ["--db", str(DB), "--message-id", "m-1"]


def test_failure_message_is_the_last_stderr_line_else_stdout_else_exit_code(monkeypatch):
    import sys

    def loud(_argv):
        print("progress line")
        print("first problem\nthe real problem", file=sys.stderr)
        return 4

    def stdout_only(_argv):
        print("only stdout explains it")
        return 3

    def silent(_argv):
        return 7

    fields = {"scheme": "recordreply", "message_id": "m-1", "text": "On it."}
    for fake, expected in (
        (loud, "the real problem"),
        (stdout_only, "only stdout explains it"),
        (silent, r"Could not log the message \(exit 7\)\."),
    ):
        monkeypatch.setattr(logged_send, "_main", lambda _scheme, fake=fake: fake)
        with pytest.raises(LoggedSendError, match=expected):
            apply_logged_send(DB, fields)


def test_system_exit_from_the_cli_becomes_a_logged_send_error(monkeypatch):
    def exits_with_text(_argv):
        raise SystemExit("bad arguments")

    monkeypatch.setattr(logged_send, "_main", lambda _scheme: exits_with_text)
    with pytest.raises(LoggedSendError, match=r"exit 1"):
        apply_logged_send(DB, {"scheme": "recordreply", "message_id": "m-1", "text": "On it."})


# --- end to end against a temp database --------------------------------------


def test_recordreply_logs_the_reply_on_a_stub_lead(tmp_path: Path, refreshes):
    db = tmp_path / "leads.db"
    _park(db)

    detail = apply_logged_send(
        db,
        {
            "scheme": "recordreply",
            "message_id": "imap:<pitch-1@example.com>",
            "text": "Pat, yes, please send the description.",
            "name": "Pat Example",
        },
    )
    assert detail.startswith("Recorded reply on ")

    conn = connect(db)
    lead = conn.execute("SELECT normalized_key, company, title FROM job_leads").fetchone()
    out = conn.execute(
        "SELECT channel, body_text FROM job_conversations WHERE job_key = ? AND direction = 'outbound'",
        (lead["normalized_key"],),
    ).fetchone()
    resolved = conn.execute(
        "SELECT resolved_job_key FROM unmatched_messages WHERE message_id = ?",
        ("imap:<pitch-1@example.com>",),
    ).fetchone()
    conn.close()
    assert lead["company"] == "End-client TBD via Pat Example"
    assert lead["title"] == "Role TBD"
    assert out["channel"] == "linkedin"
    assert out["body_text"] == "Pat, yes, please send the description."
    assert resolved["resolved_job_key"] == lead["normalized_key"]
    assert refreshes == [(db, lead["normalized_key"], "imap:<pitch-1@example.com>")]


def test_recordreply_reports_an_unknown_message(tmp_path: Path, refreshes):
    db = tmp_path / "leads.db"
    connect(db).close()
    with pytest.raises(LoggedSendError, match="No unmatched_messages row"):
        apply_logged_send(db, {"scheme": "recordreply", "message_id": "absent", "text": "On it."})
    assert refreshes == []


def test_declinelead_skips_the_lead_and_logs_the_letter(tmp_path: Path, refreshes):
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Globex", title="Platform Engineer", source_message_id="m-1", source_label="single-jd")
    upsert_lead(conn, lead)
    add_job_contact(conn, JobContact(job_key=lead.normalized_key, name="Pat Example", email="pat@example.com"))
    conn.close()

    detail = apply_logged_send(
        db,
        {
            "scheme": "declinelead",
            "key": lead.normalized_key,
            "reason": "rate_too_low",
            "channel": "email",
            "letter_text": "Pat, thank you, but I will pass on this one.",
        },
    )
    assert "-> skipped (declined: rate_too_low)" in detail

    conn = connect(db)
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (lead.normalized_key,)).fetchone()
    letter = conn.execute(
        "SELECT channel, direction, body_text FROM job_conversations WHERE job_key = ?", (lead.normalized_key,)
    ).fetchone()
    conn.close()
    assert row["status"] == "skipped"
    assert letter["direction"] == "outbound"
    assert letter["channel"] == "email"
    assert letter["body_text"] == "Pat, thank you, but I will pass on this one."
    assert refreshes == [(db, lead.normalized_key, "")]


def test_declinelead_without_a_letter_logs_no_message(tmp_path: Path, refreshes):
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Globex", title="Platform Engineer", source_message_id="m-1", source_label="single-jd")
    upsert_lead(conn, lead)
    conn.close()

    apply_logged_send(
        db, {"scheme": "declinelead", "key": lead.normalized_key, "reason": "location", "letter": "0"}
    )

    conn = connect(db)
    status = conn.execute("SELECT status FROM job_leads").fetchone()["status"]
    sent = conn.execute("SELECT COUNT(*) AS n FROM job_conversations WHERE direction = 'outbound'").fetchone()["n"]
    conn.close()
    assert status == "skipped"
    assert sent == 0


def test_declinelead_by_message_id_closes_the_parked_pitch(tmp_path: Path, refreshes):
    db = tmp_path / "leads.db"
    _park(db, "m-parked")

    detail = apply_logged_send(
        db,
        {
            "scheme": "declinelead",
            "message_id": "m-parked",
            "reason": "rate_too_low",
            "company": "Initech",
            "title": "Platform Engineer",
            "contact_name": "Pat Example",
        },
    )
    assert "skipped (declined: rate_too_low)" in detail

    conn = connect(db)
    lead = conn.execute("SELECT normalized_key, company, title, status FROM job_leads").fetchone()
    parked = conn.execute("SELECT resolved_job_key FROM unmatched_messages").fetchone()
    conn.close()
    assert (lead["company"], lead["title"], lead["status"]) == ("Initech", "Platform Engineer", "skipped")
    assert parked["resolved_job_key"] == lead["normalized_key"]
    assert refreshes == [(db, lead["normalized_key"], "m-parked")]


def test_declinelead_with_an_unknown_reason_reports_the_cli_usage_error(tmp_path: Path, refreshes):
    """argparse exits with SystemExit(2); the page gets its last stderr line."""
    db = tmp_path / "leads.db"
    connect(db).close()
    with pytest.raises(LoggedSendError, match="invalid choice"):
        apply_logged_send(db, {"scheme": "declinelead", "key": "acme::engineer", "reason": "no_such_reason"})
    assert refreshes == []


def test_declinelead_reports_a_missing_database(tmp_path: Path, refreshes):
    with pytest.raises(LoggedSendError, match="No leads DB found"):
        apply_logged_send(
            tmp_path / "absent.db", {"scheme": "declinelead", "key": "acme::engineer", "reason": "location"}
        )
    assert not (tmp_path / "absent.db").exists()
