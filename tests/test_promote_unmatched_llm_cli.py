"""cli/promote_unmatched_llm.py: one LLM reading per parked message, each role becomes a lead.

The LLM is a fake client put where `llm_extract` builds its real one; it
records every call and answers with fixed JSON.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from job_tracker.cli import promote_unmatched_llm as cli
from job_tracker.pipeline import llm_extract
from job_tracker.pipeline.models import UnmatchedMessage
from job_tracker.pipeline.store import (
    connect,
    get_llm_cache,
    get_unmatched_message,
    list_unmatched_messages,
    record_unmatched_message,
)


class _FakeBlock:
    type = "text"

    def __init__(self, text: str):
        self.text = text


class _FakeResponse:
    def __init__(self, text: str):
        self.content = [_FakeBlock(text)]


class _FakeClient:
    def __init__(self, response_text: str = "[]"):
        self.response_text = response_text
        self.calls: list[dict] = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeResponse(self.response_text)


def _roles(*pairs: tuple[str, str, float]) -> str:
    return json.dumps(
        [{"company": c, "title": t, "apply_url": "", "confidence": conf, "excerpt": ""} for c, t, conf in pairs]
    )


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


@pytest.fixture
def llm(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(llm_extract, "_client", lambda: client)
    return client


def _park(db, message_id: str, *, subject: str, days_ago: int = 0) -> None:
    conn = connect(db)
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id=message_id,
            thread_id=f"t-{message_id}",
            direction="inbound",
            from_address="pat@example.com",
            to_address="me@example.com",
            subject=subject,
            body_text="I am working with a client on a backend engineering role.",
            detected_at=(datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
        ),
    )
    conn.close()


def test_dry_run_lists_the_message_without_calling_the_llm(db, llm, capsys):
    _park(db, "imap:one", subject="A backend role")

    assert cli.main(["--db", str(db), "--dry-run"]) == 0

    captured = capsys.readouterr()
    assert "[would extract (dry run)] 'A backend role'  (imap:one)" in captured.out
    assert "1 parked message(s) checked: 0 promoted, 1 not promoted." in captured.err
    assert llm.calls == []
    conn = connect(db)
    assert len(list_unmatched_messages(conn)) == 1
    assert get_llm_cache(conn, "imap:one") is None
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 0
    conn.close()


def test_extracted_role_becomes_a_lead_and_the_message_leaves_the_park(db, llm, capsys):
    _park(db, "imap:one", subject="A backend role")
    llm.response_text = _roles(("Acme", "Backend Software Engineer", 0.8))

    assert cli.main(["--db", str(db), "--llm-extraction-model", "fake-model"]) == 0

    captured = capsys.readouterr()
    key = "acme::backend software engineer"
    assert "[promoted to 1 lead(s)] 'A backend role'  (imap:one)" in captured.out
    assert f"    -> {key}" in captured.out
    assert "1 parked message(s) checked: 1 promoted, 0 not promoted." in captured.err
    assert len(llm.calls) == 1
    assert llm.calls[0]["model"] == "fake-model"
    conn = connect(db)
    assert list_unmatched_messages(conn) == []
    assert get_unmatched_message(conn, "imap:one")["resolved_job_key"] == key
    lead = conn.execute("SELECT company, title FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert (lead["company"], lead["title"]) == ("Acme", "Backend Software Engineer")
    conn.close()


def test_no_usable_role_stays_parked_and_is_not_asked_again(db, llm, capsys):
    _park(db, "imap:one", subject="Hello")
    llm.response_text = "[]"

    assert cli.main(["--db", str(db)]) == 0

    captured = capsys.readouterr()
    assert "[still unmatched (no usable company + title)] 'Hello'  (imap:one)" in captured.out
    assert "    ->" not in captured.out
    assert "1 parked message(s) checked: 0 promoted, 1 not promoted." in captured.err

    # The empty answer is cached, so a second run has nothing eligible.
    assert cli.main(["--db", str(db)]) == 0
    assert "0 parked message(s) checked: 0 promoted, 0 not promoted." in capsys.readouterr().err
    assert len(llm.calls) == 1
    conn = connect(db)
    assert len(list_unmatched_messages(conn)) == 1
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 0
    conn.close()


def test_default_age_window_skips_old_messages_and_all_includes_them(db, llm, capsys):
    _park(db, "imap:old", subject="An older role", days_ago=60)
    _park(db, "imap:new", subject="A newer role", days_ago=1)

    assert cli.main(["--db", str(db), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "(imap:new)" in out
    assert "(imap:old)" not in out

    assert cli.main(["--db", str(db), "--dry-run", "--newer-than", "90"]) == 0
    out = capsys.readouterr().out
    assert "(imap:new)" in out and "(imap:old)" in out

    assert cli.main(["--db", str(db), "--dry-run", "--all"]) == 0
    captured = capsys.readouterr()
    assert "(imap:new)" in captured.out and "(imap:old)" in captured.out
    assert "2 parked message(s) checked" in captured.err
    assert llm.calls == []


def test_limit_caps_the_run_and_all_lifts_the_cap(db, llm, capsys):
    for index in range(3):
        _park(db, f"imap:m{index}", subject=f"Role {index}")

    assert cli.main(["--db", str(db), "--dry-run", "--limit", "2"]) == 0
    assert "2 parked message(s) checked" in capsys.readouterr().err

    assert cli.main(["--db", str(db), "--dry-run", "--limit", "2", "--all"]) == 0
    assert "3 parked message(s) checked" in capsys.readouterr().err


def test_long_subject_is_cut_to_seventy_characters(db, llm, capsys):
    _park(db, "imap:long", subject="S" * 90)

    assert cli.main(["--db", str(db), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert repr("S" * 70) in out
    assert "S" * 71 not in out
