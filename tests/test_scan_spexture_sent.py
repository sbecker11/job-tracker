"""Replies sent straight from the Spexture mailbox are logged (REQUIREMENTS LOG-7)."""

from __future__ import annotations

import json
from email.message import EmailMessage as MimeMessage
from pathlib import Path

import pytest

from job_tracker.cli import scan_spexture_sent as sss
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, upsert_lead

KEY = "acme::engineer"


def _raw(msg_id: str, to: str, subject: str, body: str, date: str = "Fri, 01 Jan 2027 20:00:00 +0000") -> bytes:
    m = MimeMessage()
    m["From"] = "shawn.becker@spexture.com"
    m["To"] = to
    m["Subject"] = subject
    m["Date"] = date
    m["Message-ID"] = msg_id
    m.set_content(body)
    return m.as_bytes()


class FakeImap:
    def __init__(self, messages: dict[str, bytes], *, list_lines=None, list_status="OK"):
        self.messages = messages
        self.list_lines = list_lines if list_lines is not None else [b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"']
        self.list_status = list_status
        self.logged_out = False

    def list(self):
        return self.list_status, self.list_lines

    def select(self, folder):
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [" ".join(self.messages).encode()]
        uid = args[0]
        raw = self.messages.get(uid)
        return ("OK", [(b"1 (RFC822 {1}", raw)]) if raw else ("OK", [None])

    def logout(self):
        self.logged_out = True


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "leads.db"
    conn = connect(path)
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Recruiter", email="pat@acme.com", role="recruiter"))
    conn.commit()
    conn.close()
    return path


def _outbound(conn):
    return conn.execute(
        "SELECT message_id, occurred_at FROM job_conversations WHERE job_key = ? AND direction = 'outbound'", (KEY,)
    ).fetchall()


def test_reply_to_a_known_recruiter_is_logged_once(db: Path, tmp_path: Path):
    imap = FakeImap({"7": _raw("<a1@spexture.com>", "pat@acme.com", "RE: Engineer", "Hi Pat,\n\nYes, interested.\n\nBest,\nShawn")})
    conn = connect(db)
    seen: list[str] = []
    results = sss.scan_sent_folder(conn, imap, folder="INBOX.Sent", newer_than_days=3, limit=10, seen=seen, output_root=tmp_path)
    assert [r["action"] for r in results] == ["linked"]
    rows = _outbound(conn)
    assert [r["message_id"] for r in rows] == ["imap:<a1@spexture.com>"]
    assert rows[0]["occurred_at"] == "2027-01-01T20:00:00+00:00"
    assert seen == ["imap:<a1@spexture.com>"]
    again = sss.scan_sent_folder(conn, imap, folder="INBOX.Sent", newer_than_days=3, limit=10, seen=seen, output_root=tmp_path)
    assert again == [] and len(_outbound(conn)) == 1


def test_mail_to_strangers_is_left_alone_and_retried(db: Path, tmp_path: Path):
    imap = FakeImap({"8": _raw("<b2@spexture.com>", "friend@example.org", "Dinner", "See you at 7")})
    conn = connect(db)
    seen: list[str] = []
    results = sss.scan_sent_folder(conn, imap, folder="INBOX.Sent", newer_than_days=3, limit=10, seen=seen, output_root=tmp_path)
    assert results[0]["action"].startswith("deferred")
    assert seen == [] and _outbound(conn) == []


def test_a_reply_already_logged_from_the_page_is_not_doubled(db: Path, tmp_path: Path):
    conn = connect(db)
    body = "Hi Pat,\n\nThanks for the details on the Engineer role. Happy to talk this week.\n\nBest,\nShawn"
    add_job_conversation(
        conn,
        JobConversation(job_key=KEY, message_id="1a2d2db4211a8c6a", channel="email", direction="outbound",
                        summary="RE: Engineer", body_text="RE: Engineer Hi Pat, Thanks for the...\n" + body,
                        occurred_at="2027-01-01T20:00:03+00:00"),
    )
    conn.commit()
    imap = FakeImap({"9": _raw("<c3@spexture.com>", "pat@acme.com", "RE: Engineer", body)})
    seen: list[str] = []
    sss.scan_sent_folder(conn, imap, folder="INBOX.Sent", newer_than_days=3, limit=10, seen=seen, output_root=tmp_path)
    assert [r["message_id"] for r in _outbound(conn)] == ["1a2d2db4211a8c6a"]
    assert seen == ["imap:<c3@spexture.com>"]


def test_dry_run_writes_nothing(db: Path, tmp_path: Path):
    imap = FakeImap({"7": _raw("<a1@spexture.com>", "pat@acme.com", "RE: Engineer", "Hi Pat")})
    conn = connect(db)
    seen: list[str] = []
    results = sss.scan_sent_folder(conn, imap, folder="INBOX.Sent", newer_than_days=0, limit=None, seen=seen, dry_run=True, output_root=tmp_path)
    assert results[0]["action"] == "skipped (dry run)" and seen == [] and _outbound(conn) == []


def test_unreadable_messages_are_skipped(db: Path, tmp_path: Path, monkeypatch):
    imap = FakeImap({"1": b"", "2": b""})
    calls = iter([sss.ImapMessageGoneError("gone"), RuntimeError("boom")])

    def fake_fetch(conn, uid, folder):
        raise next(calls)

    monkeypatch.setattr(sss, "fetch_message", fake_fetch)
    conn = connect(db)
    assert sss.scan_sent_folder(conn, imap, folder="INBOX.Sent", newer_than_days=3, limit=10, seen=[]) == []


@pytest.mark.parametrize(
    ("fake", "expected"),
    [
        (FakeImap({}), "INBOX.Sent"),
        (FakeImap({}, list_lines=[b'(\\HasNoChildren) "." "INBOX"', b'(\\Sent) "/" "Sent Messages"']), "Sent Messages"),
        (FakeImap({}, list_lines=[b'(\\HasNoChildren) "." INBOX']), "INBOX.Sent"),
        (FakeImap({}, list_status="NO"), "INBOX.Sent"),
    ],
)
def test_find_sent_folder(fake, expected):
    assert sss.find_sent_folder(fake) == expected


def test_find_sent_folder_survives_a_list_error():
    class Broken(FakeImap):
        def list(self):
            raise OSError("down")

    assert sss.find_sent_folder(Broken({})) == "INBOX.Sent"


def test_seen_file_round_trip_and_bad_files(tmp_path: Path):
    path = tmp_path / "var" / "seen.json"
    assert sss.load_seen(path) == []
    sss.save_seen(path, [f"id{i}" for i in range(sss._SEEN_CAP + 5)])
    loaded = sss.load_seen(path)
    assert len(loaded) == sss._SEEN_CAP and loaded[-1] == f"id{sss._SEEN_CAP + 4}"
    path.write_text("{not json", encoding="utf-8")
    assert sss.load_seen(path) == []
    path.write_text(json.dumps({"a": 1}), encoding="utf-8")
    assert sss.load_seen(path) == []


def test_main_skips_when_not_configured(monkeypatch, capsys):
    monkeypatch.setattr(sss.ImapAccount, "from_env_if_configured", classmethod(lambda cls, prefix: None))
    assert sss.main([]) == 0
    assert "not configured" in capsys.readouterr().err


def test_main_survives_an_unreachable_server(monkeypatch, capsys):
    monkeypatch.setattr(sss.ImapAccount, "from_env_if_configured", classmethod(lambda cls, prefix: object()))

    def refuse(account):
        raise OSError("no route")

    monkeypatch.setattr(sss, "connect", refuse)
    assert sss.main([]) == 0
    assert "Could not reach" in capsys.readouterr().err


def test_main_logs_and_saves_seen(db: Path, tmp_path: Path, monkeypatch, capsys):
    imap = FakeImap({"7": _raw("<a1@spexture.com>", "pat@acme.com", "RE: Engineer", "Hi Pat,\n\nYes.\n\nBest,\nShawn")})
    monkeypatch.setattr(sss.ImapAccount, "from_env_if_configured", classmethod(lambda cls, prefix: object()))
    monkeypatch.setattr(sss, "connect", lambda account: imap)
    seen_file = tmp_path / "seen.json"
    args = ["--db", str(db), "--seen-file", str(seen_file), "--output-root", str(tmp_path)]
    assert sss.main(args) == 0
    assert "1 logged" in capsys.readouterr().err
    assert json.loads(seen_file.read_text()) == ["imap:<a1@spexture.com>"] and imap.logged_out
    assert sss.main(args + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_main_survives_a_scan_error(db: Path, tmp_path: Path, monkeypatch, capsys):
    imap = FakeImap({})
    monkeypatch.setattr(sss.ImapAccount, "from_env_if_configured", classmethod(lambda cls, prefix: object()))
    monkeypatch.setattr(sss, "connect", lambda account: imap)

    def boom(*a, **k):
        raise RuntimeError("select failed")

    monkeypatch.setattr(sss, "scan_sent_folder", boom)
    assert sss.main(["--db", str(db), "--seen-file", str(tmp_path / "s.json"), "--folder", "X"]) == 0
    assert "stopped" in capsys.readouterr().err
