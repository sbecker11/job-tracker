"""cli/scan_rejection_backlog.py: find rejections that never moved their lead to rejected.

Gmail is a fake: the service is a marker object, and the message list and
each message come from a dict in the test.
"""

from __future__ import annotations

import json

import pytest

from job_tracker.cli import scan_rejection_backlog as cli
from job_tracker.email.models import EmailMessage
from job_tracker.pipeline.comms_match import MatchOutcome
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import (
    add_job_conversation,
    connect,
    get_lead_status,
    list_job_conversations,
    record_message_processed,
    upsert_lead,
)

REJECTION_BODY = "Unfortunately, we are not moving forward with your candidacy at this time."


class _FakeGmail:
    def __init__(self, messages: list[EmailMessage]):
        self.messages = {m.id: m for m in messages}
        self.service = object()
        self.service_calls: list[tuple] = []
        self.list_calls: list[dict] = []
        self.fetched: list[str] = []

    def get_gmail_service(self, credentials_path, token_path, *, account=None):
        self.service_calls.append((credentials_path, token_path, account))
        return self.service

    def list_message_ids(self, service, *, query, limit=None):
        assert service is self.service
        self.list_calls.append({"query": query, "limit": limit})
        return list(self.messages)

    def fetch_message(self, service, message_id):
        assert service is self.service
        self.fetched.append(message_id)
        return self.messages[message_id]


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "leads.db"
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return path


def _install(monkeypatch, messages: list[EmailMessage]) -> _FakeGmail:
    fake = _FakeGmail(messages)
    monkeypatch.setattr(cli, "get_gmail_service", fake.get_gmail_service)
    monkeypatch.setattr(cli, "list_message_ids", fake.list_message_ids)
    monkeypatch.setattr(cli, "fetch_message", fake.fetch_message)
    return fake


def _args(db, tmp_path, *extra: str) -> list[str]:
    return [
        "--db",
        str(db),
        "--credentials",
        str(tmp_path / "credentials.json"),
        "--token",
        str(tmp_path / "token.json"),
        "--no-llm-fallback",
        *extra,
    ]


def _lead_on_thread(db, *, company: str, title: str, thread: str, status: str = "applied") -> str:
    conn = connect(db)
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"src-{thread}",
        source_label="recruiter_job",
        jd_text="python aws",
        status=status,
    )
    upsert_lead(conn, lead)
    key = lead.normalized_key
    add_job_conversation(
        conn,
        JobConversation(
            job_key=key,
            message_id=f"first-{thread}",
            channel="email",
            direction="inbound",
            summary="Thanks for applying",
            thread_id=thread,
            body_text="We received your application.",
        ),
    )
    conn.close()
    return key


def _rejection(message_id: str, thread: str, *, subject: str = "Update on your application") -> EmailMessage:
    return EmailMessage(
        id=message_id,
        from_address="careers@example.com",
        subject=subject,
        body_plain=REJECTION_BODY,
        thread_id=thread,
        rfc_message_id=f"<{message_id}@example.com>",
    )


def test_apply_without_yes_is_refused_before_gmail_is_opened(db, tmp_path, monkeypatch, capsys):
    fake = _install(monkeypatch, [])

    assert cli.main(_args(db, tmp_path, "--apply")) == 2

    assert "Refusing --apply without --yes" in capsys.readouterr().err
    assert fake.service_calls == []
    assert not db.exists()


def test_no_messages_reports_and_adds_the_age_filter_to_the_query(db, tmp_path, monkeypatch, capsys):
    fake = _install(monkeypatch, [])

    assert cli.main(_args(db, tmp_path, "--limit", "7")) == 0

    assert "No messages matched." in capsys.readouterr().err
    assert fake.service_calls == [(tmp_path / "credentials.json", tmp_path / "token.json", None)]
    assert fake.list_calls == [{"query": f"{cli.DEFAULT_QUERY} newer_than:90d", "limit": 7}]
    assert not db.exists()


def test_newer_than_zero_leaves_the_query_alone(db, tmp_path, monkeypatch):
    fake = _install(monkeypatch, [])

    assert cli.main(_args(db, tmp_path, "--query", "label:Example", "--newer-than", "0")) == 0

    assert fake.list_calls == [{"query": "label:Example", "limit": 100}]


def test_dry_run_lists_only_matched_rejections_and_writes_nothing(db, tmp_path, monkeypatch, capsys):
    acme = _lead_on_thread(db, company="Acme", title="Data Engineer", thread="t-acme")
    globex = _lead_on_thread(db, company="Globex", title="Platform Engineer", thread="t-globex", status="rejected")
    fake = _install(
        monkeypatch,
        [
            EmailMessage(
                id="g-chat",
                from_address="pat@example.com",
                subject="Quick question",
                body_plain="Are you free for a call on Tuesday?",
                thread_id="t-acme",
            ),
            _rejection("g-rej-acme", "t-acme"),
            _rejection("g-rej-globex", "t-globex"),
            _rejection("g-rej-nobody", "t-unknown"),
        ],
    )

    assert cli.main(_args(db, tmp_path)) == 0

    out = capsys.readouterr().out
    assert "Found 1 rejection(s) worth advancing to rejected:" in out
    assert f"{acme}  [applied]  unprocessed  via thread_id" in out
    assert "Update on your application" in out
    assert globex not in out
    assert "applied:" not in out
    assert "Preview only. Apply with:" in out
    assert fake.fetched == ["g-chat", "g-rej-acme", "g-rej-globex", "g-rej-nobody"]

    conn = connect(db)
    assert get_lead_status(conn, acme) == "applied"
    assert [c["message_id"] for c in list_job_conversations(conn, acme)] == ["first-t-acme"]
    conn.close()


def test_apply_marks_the_lead_rejected_and_logs_the_message(db, tmp_path, monkeypatch, capsys):
    acme = _lead_on_thread(db, company="Acme", title="Data Engineer", thread="t-acme")
    _install(monkeypatch, [_rejection("g-rej-acme", "t-acme")])

    assert cli.main(_args(db, tmp_path, "--apply", "--yes")) == 0

    out = capsys.readouterr().out
    assert "Found 1 rejection(s) worth advancing to rejected:" in out
    assert "applied: status -> rejected (was 'applied')" in out
    assert "Preview only" not in out

    conn = connect(db)
    lead = conn.execute(
        "SELECT status, rejected_at, rejection_source, rejection_message_id, rejection_email_text "
        "FROM job_leads WHERE normalized_key = ?",
        (acme,),
    ).fetchone()
    assert lead["status"] == "rejected"
    assert lead["rejected_at"]
    assert lead["rejection_source"] == "email"
    assert lead["rejection_message_id"] == "g-rej-acme"
    assert "not moving forward" in lead["rejection_email_text"]
    logged = [c for c in list_job_conversations(conn, acme) if c["message_id"] == "g-rej-acme"]
    assert len(logged) == 1
    assert logged[0]["direction"] == "inbound"
    assert logged[0]["channel"] == "email"
    assert logged[0]["summary"] == "Update on your application"
    assert logged[0]["thread_id"] == "t-acme"
    conn.close()


def test_a_second_apply_run_finds_nothing_left_to_do(db, tmp_path, monkeypatch, capsys):
    acme = _lead_on_thread(db, company="Acme", title="Data Engineer", thread="t-acme")
    _install(monkeypatch, [_rejection("g-rej-acme", "t-acme")])
    assert cli.main(_args(db, tmp_path, "--apply", "--yes")) == 0
    capsys.readouterr()

    assert cli.main(_args(db, tmp_path, "--apply", "--yes")) == 0

    out = capsys.readouterr().out
    assert "Found 0 rejection(s) worth advancing to rejected:" in out
    assert "Preview only" not in out
    conn = connect(db)
    assert len([c for c in list_job_conversations(conn, acme) if c["message_id"] == "g-rej-acme"]) == 1
    conn.close()


def test_json_output_describes_each_proposal(db, tmp_path, monkeypatch, capsys):
    acme = _lead_on_thread(db, company="Acme", title="Data Engineer", thread="t-acme", status="package_generated")
    _install(monkeypatch, [_rejection("g-rej-acme", "t-acme", subject="Your application to Acme")])

    assert cli.main(_args(db, tmp_path, "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["proposed"] == 1
    item = payload["items"][0]
    assert item["messageId"] == "g-rej-acme"
    assert item["subject"] == "Your application to Acme"
    assert item["from"] == "careers@example.com"
    assert item["jobKey"] == acme
    assert item["matchTier"] == "thread_id"
    assert item["statusBefore"] == "package_generated"
    assert item["alreadyProcessed"] is False
    assert any("not moving forward" in reason for reason in item["classifierReasons"])
    assert "action" not in item

    conn = connect(db)
    assert get_lead_status(conn, acme) == "package_generated"
    conn.close()


@pytest.mark.parametrize(("flags", "expected"), [((), True), (("--no-llm-fallback",), False)])
def test_llm_fallback_flag_reaches_the_matcher(db, tmp_path, monkeypatch, capsys, flags, expected):
    _install(monkeypatch, [_rejection("g-rej-nobody", "t-unknown")])
    seen: list[dict] = []

    def fake_match(conn, message, *, direction, use_llm_fallback):
        seen.append({"id": message.id, "direction": direction, "use_llm_fallback": use_llm_fallback})
        return MatchOutcome(None, "unmatched", "fake")

    monkeypatch.setattr(cli, "match_message_to_job", fake_match)
    argv = ["--db", str(db), "--credentials", str(tmp_path / "c.json"), "--token", str(tmp_path / "t.json"), *flags]

    assert cli.main(argv) == 0

    assert seen == [{"id": "g-rej-nobody", "direction": "inbound", "use_llm_fallback": expected}]
    assert "Found 0 rejection(s)" in capsys.readouterr().out


def _mark_processed(db, message_id: str, lead_keys: list[str]) -> None:
    conn = connect(db)
    record_message_processed(conn, message_id, outcome="SKIP", lead_keys=lead_keys, label_applied="JobTracker/SKIP")
    conn.close()


def test_a_rejection_triage_already_linked_advances_that_lead(db, tmp_path, monkeypatch, capsys):
    # Triage stores processed_messages.lead_keys as a JSON list. The mail is on
    # a thread no lead knows, so only the stored link can find the lead.
    acme = _lead_on_thread(db, company="Acme", title="Data Engineer", thread="t-acme")
    _mark_processed(db, "g-rej-acme", [acme])
    _install(monkeypatch, [_rejection("g-rej-acme", "t-other")])

    assert cli.main(_args(db, tmp_path, "--apply", "--yes")) == 0

    out = capsys.readouterr().out
    assert f"{acme}  [applied]  processed  via processed_lead_keys" in out
    conn = connect(db)
    assert get_lead_status(conn, acme) == "rejected"
    assert [c["message_id"] for c in list_job_conversations(conn, acme)] == ["first-t-acme", "g-rej-acme"]
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE job_key != ?", (acme,)).fetchone()[0] == 0
    conn.close()


def test_a_rejection_triage_skipped_without_a_lead_is_still_matched(db, tmp_path, monkeypatch, capsys):
    # The case the scan exists for: mail archived as SKIP before any lead match
    # ran is recorded with an empty list, and must go through the matcher.
    acme = _lead_on_thread(db, company="Acme", title="Data Engineer", thread="t-acme")
    _mark_processed(db, "g-rej-acme", [])
    _install(monkeypatch, [_rejection("g-rej-acme", "t-acme")])

    assert cli.main(_args(db, tmp_path, "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [(i["jobKey"], i["matchTier"], i["alreadyProcessed"]) for i in payload["items"]] == [
        (acme, "thread_id", True)
    ]


def test_an_unreadable_stored_link_falls_back_to_the_matcher(db, tmp_path, monkeypatch, capsys):
    acme = _lead_on_thread(db, company="Acme", title="Data Engineer", thread="t-acme")
    _mark_processed(db, "g-rej-acme", [])
    conn = connect(db)
    conn.execute("UPDATE processed_messages SET lead_keys = 'not json' WHERE message_id = 'g-rej-acme'")
    conn.commit()
    conn.close()
    _install(monkeypatch, [_rejection("g-rej-acme", "t-acme")])

    assert cli.main(_args(db, tmp_path, "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [(i["jobKey"], i["matchTier"]) for i in payload["items"]] == [(acme, "thread_id")]
