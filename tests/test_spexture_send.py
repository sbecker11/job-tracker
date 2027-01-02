"""Sending a reply from the Spexture mailbox (pipeline/spexture_send.py).

No test talks to a mail server: SMTP and IMAP are fakes that record what
they were given.
"""

from __future__ import annotations

import json
import smtplib
import sqlite3
from pathlib import Path

import pytest

from job_tracker.email.imap_reader import ImapAccount
from job_tracker.pipeline import spexture_send as ss
from job_tracker.pipeline.logged_send import LoggedSendError
from job_tracker.pipeline.models import JobConversation, JobLead, normalize_key
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead

ACCOUNT = ImapAccount(host="imap.example.test", port=993, user="shawn.becker@spexture.com", password="pw")  # pragma: allowlist secret
TO = "pat@globex.example"
BODY = "Hi Pat,\n\nHappy to talk this week.\n\nBest,\nShawn"


class FakeSmtp:
    made: list["FakeSmtp"] = []
    refuse: dict = {}
    fail: Exception | None = None

    def __init__(self, host, port, timeout=None):
        self.where, self.logins, self.messages, self.rcpts, self.closed = (host, port), [], [], [], False
        FakeSmtp.made.append(self)

    def login(self, user, password):
        self.logins.append((user, password))

    def send_message(self, msg):
        if FakeSmtp.fail:
            raise FakeSmtp.fail
        self.messages.append(msg.as_string())
        self.rcpts.append((msg["To"], msg["Bcc"]))
        return FakeSmtp.refuse

    def quit(self):
        self.closed = True
        raise smtplib.SMTPServerDisconnected("gone")


class FakeImap:
    def __init__(self, status="OK"):
        self.status, self.appended, self.logged_out = status, [], False

    def append(self, folder, flags, when, raw):
        self.appended.append((folder, flags, raw))
        return self.status, [b""]

    def logout(self):
        self.logged_out = True


@pytest.fixture(autouse=True)
def _clean():
    FakeSmtp.made, FakeSmtp.refuse, FakeSmtp.fail = [], {}, None
    ss._recent.clear()
    yield
    ss._recent.clear()


def _send(imap=None, **kw):
    imap = imap or FakeImap()
    result = ss.send_email(
        kw.pop("to", TO), kw.pop("subject", "Re: Data Engineer"), kw.pop("body", BODY),
        account=ACCOUNT, smtp=FakeSmtp, connect=lambda account: imap, **kw,
    )  # fmt: skip
    return result, imap


def test_sends_from_the_spexture_address_with_a_blind_copy_and_files_a_sent_copy():
    result, imap = _send()

    (server,) = FakeSmtp.made
    assert server.where == ("smtp.example.test", 465)
    assert server.logins == [("shawn.becker@spexture.com", "pw")]
    assert server.rcpts == [(TO, "shawnbecker.recruiting@gmail.com")]
    assert "From: Shawn Becker <shawn.becker@spexture.com>" in server.messages[0]
    assert server.closed
    assert result == {"from": "shawn.becker@spexture.com", "to": TO, "attached": [], "filed": True}
    folder, flags, raw = imap.appended[0]
    assert (folder, flags) == ("INBOX.Sent", "(\\Seen)")
    assert b"Bcc:" not in raw and b"Happy to talk this week." in raw
    assert imap.logged_out


def test_mail_server_can_be_overridden(monkeypatch):
    monkeypatch.setenv("SPEXTURE_SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("SPEXTURE_SMTP_PORT", "2465")

    assert ss.smtp_endpoint(ACCOUNT) == ("mail.example.test", 2465)


def test_attachments_and_reply_reference_go_into_the_message(tmp_path):
    resume = tmp_path / "Shawn_Becker_Resume_Globex.docx"
    resume.write_bytes(b"docx bytes")
    odd = tmp_path / "notes.zzunknown"
    odd.write_bytes(b"x")

    result, _ = _send(attachments=[resume, odd], in_reply_to="<abc@globex.example>")

    sent = FakeSmtp.made[0].messages[0]
    assert "In-Reply-To: <abc@globex.example>" in sent and "References: <abc@globex.example>" in sent
    assert 'filename="Shawn_Becker_Resume_Globex.docx"' in sent
    assert "application/octet-stream" in sent
    assert result["attached"] == ["Shawn_Becker_Resume_Globex.docx", "notes.zzunknown"]


@pytest.mark.parametrize(
    ("kw", "error"),
    [
        ({"to": "pat@globex.example, other@x.example"}, "not one email address"),
        ({"to": "shawn.becker@spexture.com"}, "one of your own addresses"),
        ({"to": "scbboston@gmail.com"}, "one of your own addresses"),
        ({"subject": "  "}, "needs a subject"),
        ({"body": " \n"}, "Write the message first"),
        ({"body": "x" * (ss.MAX_BODY_CHARS + 1)}, "too long"),
    ],
)
def test_refuses_a_message_that_should_not_go(kw, error):
    with pytest.raises(ss.SendEmailError, match=error):
        _send(**kw)
    assert FakeSmtp.made == []


def test_refuses_the_same_message_for_a_week_but_not_later():
    start = 1000.0
    clock = iter([start, start + 10, start + ss.REPEAT_WINDOW_SECONDS + 1, start + ss.SENT_RECORD_SECONDS + 1])
    _send(clock=lambda: next(clock))

    with pytest.raises(ss.SendEmailError, match="a moment ago"):
        _send(clock=lambda: next(clock))
    # LOG-8: past the two minutes, the record on disk still refuses it.
    with pytest.raises(ss.SendEmailError, match="already sent to that address \\("):
        _send(clock=lambda: next(clock))
    _send(clock=lambda: next(clock))

    assert len(FakeSmtp.made) == 2


def test_the_record_survives_a_restart_and_ignores_subject_and_spacing():
    _send()
    ss._recent.clear()  # the page's server restarted: nothing in memory
    spaced = "  " + BODY.replace(" ", "   ") + "\n"
    with pytest.raises(ss.SendEmailError, match="It was not sent again"):
        ss.send_email(TO.upper(), "A different subject", spaced, account=ACCOUNT, smtp=FakeSmtp, connect=lambda a: FakeImap())
    assert len(FakeSmtp.made) == 1
    # A different message to the same person still goes.
    ss.send_email(TO, "Re: Data Engineer", BODY + " One more thing.", account=ACCOUNT, smtp=FakeSmtp, connect=lambda a: FakeImap())
    assert len(FakeSmtp.made) == 2


def test_a_failed_send_is_not_recorded_and_a_bad_record_file_is_ignored():
    FakeSmtp.fail = smtplib.SMTPDataError(550, b"rejected")
    with pytest.raises(ss.SendEmailError, match="did not accept"):
        _send()
    assert not ss.SENT_RECORD_PATH.exists()

    FakeSmtp.fail = None
    ss.SENT_RECORD_PATH.write_text("not json", encoding="utf-8")
    _send()
    rows = json.loads(ss.SENT_RECORD_PATH.read_text(encoding="utf-8"))
    assert len(rows) == 1 and set(rows[0]) == {"fp", "at"}
    ss.SENT_RECORD_PATH.write_text('{"a": 1}', encoding="utf-8")
    assert ss._load_record(0.0) == []


def test_a_record_that_cannot_be_written_does_not_stop_the_send(monkeypatch):
    monkeypatch.setattr(ss, "SENT_RECORD_PATH", ss.SENT_RECORD_PATH.parent / "missing-dir-file" / "x" / "r.json")
    monkeypatch.setattr(Path, "mkdir", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    result, _ = _send()
    assert result["to"] == TO


def test_a_missing_mailbox_login_is_explained(monkeypatch):
    monkeypatch.setattr(ss.ImapAccount, "from_env_if_configured", classmethod(lambda cls, prefix: None))

    with pytest.raises(ss.SendEmailError, match="SPEXTURE_IMAP"):
        ss.send_email(TO, "Re: role", BODY, smtp=FakeSmtp)


def test_a_mail_server_error_means_not_sent_and_can_be_retried():
    FakeSmtp.fail = smtplib.SMTPDataError(550, b"rejected")
    with pytest.raises(ss.SendEmailError, match="did not accept"):
        _send()

    FakeSmtp.fail = None
    _send()  # not counted as a repeat: the first one never went


def test_a_refused_recipient_means_not_sent_and_can_be_retried():
    FakeSmtp.refuse = {TO: (550, b"no such user")}

    with pytest.raises(ss.SendEmailError, match=f"refused {TO}"):
        _send()

    FakeSmtp.refuse = {}
    _send()  # not counted as a repeat


def test_a_refused_blind_copy_is_still_a_sent_message():
    FakeSmtp.refuse = {"shawnbecker.recruiting@gmail.com": (452, b"too many recipients")}

    result, imap = _send()

    # The recruiter has it: report it sent, file it, and refuse a second copy.
    assert result["warning"] == "The mail server refused the copy to shawnbecker.recruiting@gmail.com."
    assert result["filed"] is True and len(imap.appended) == 1
    with pytest.raises(ss.SendEmailError, match="already sent"):
        _send()


def test_an_identical_request_arriving_while_the_first_is_going_out_is_refused():
    second = []

    class SlowSmtp(FakeSmtp):
        def send_message(self, msg):
            # A second click lands while this one is still talking to the server.
            with pytest.raises(ss.SendEmailError, match="already sent"):
                ss.send_email(TO, "Re: Data Engineer", BODY, account=ACCOUNT, smtp=FakeSmtp, connect=lambda a: FakeImap())
            second.append("refused")
            return super().send_message(msg)

    ss.send_email(TO, "Re: Data Engineer", BODY, account=ACCOUNT, smtp=SlowSmtp, connect=lambda a: FakeImap())

    assert second == ["refused"] and len(FakeSmtp.made) == 1


@pytest.mark.parametrize("imap", [FakeImap(status="NO"), None])
def test_a_sent_copy_that_cannot_be_filed_does_not_undo_the_send(imap):
    def connect_(account):
        if imap is None:
            raise OSError("IMAP is down")
        return imap

    result = ss.send_email(TO, "Re: role", BODY, account=ACCOUNT, smtp=FakeSmtp, connect=connect_)

    assert result["filed"] is False and len(FakeSmtp.made) == 1


@pytest.mark.parametrize(
    ("origin", "host", "allowed"),
    [
        # The page, under each address it is served at.
        ("http://127.0.0.1:3174", "127.0.0.1:3174", True),
        ("http://localhost:3174", "localhost:3174", True),
        ("http://mini1.local:3174", "mini1.local:3174", True),
        ("http://MINI1:3174", "mini1:3174", True),
        ("http://studio.local:3174", "studio.local:3174", True),  # this machine's own name
        ("http://mini1.local", "mini1.local", True),  # through the port-80 redirect
        ("http://192.168.1.20:3174", "192.168.1.20:3174", True),  # by address from another Mac
        ("http://[::1]:3174", "[::1]:3174", True),
        ("http://extra.example:3174", "extra.example:3174", True),
        ("http://lan.example:3174", "lan.example:3174", True),
        # Another page on this machine: posting to the page's server, or straight to the API.
        ("http://localhost:8080", "localhost:3174", False),
        ("http://127.0.0.1:5000", "127.0.0.1:3175", False),
        ("http://mini1:9999", "mini1:3174", False),
        # A foreign name pointed at this machine.
        ("http://evil.example:3175", "evil.example:3175", False),
        ("https://evil.example", "127.0.0.1:3175", False),
        ("file://localhost/x.html", "localhost", False),
        ("http://localhost:3174", None, False),
        ("null", "127.0.0.1:3175", False),
        ("", "127.0.0.1:3175", False),
        (None, "127.0.0.1:3175", False),
    ],
)
def test_only_the_page_itself_may_ask_for_a_send(monkeypatch, origin, host, allowed):
    monkeypatch.setattr(ss.socket, "gethostname", lambda: "studio.local")
    monkeypatch.setenv("PENDING_ACTIONS_ORIGIN_HOSTS", "extra.example")
    monkeypatch.setenv("PENDING_ACTIONS_UI_ALLOWED_HOSTS", "lan.example")

    assert ss.page_origin_allowed(origin, host) is allowed


# --- apply_send_email: one Send click -----------------------------------------


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "leads.db"
    conn = connect(path)
    upsert_lead(conn, JobLead(company="Globex", title="Data Engineer", source_message_id="s-globex", source_label="email"))
    for when, rfc, channel in (
        ("2026-12-01T10:00:00+00:00", "old@globex.example", "email"),
        ("2026-12-05T10:00:00+00:00", "<new@globex.example>", "email"),
        ("2026-12-06T10:00:00+00:00", "<li@linkedin.example>", "linkedin"),
    ):
        add_job_conversation(
            conn,
            JobConversation(
                job_key=normalize_key("Globex", "Data Engineer"), message_id=f"in-{rfc}", channel=channel,
                direction="inbound", summary="hi", occurred_at=when, body_text="hi", rfc_message_id=rfc,
            ),  # fmt: skip
        )
    conn.commit()
    conn.close()
    return path


def _recorder():
    calls = []

    def send(to, subject, body, **kw):
        calls.append({"to": to, "subject": subject, "body": body, **kw})
        return {"from": "shawn.becker@spexture.com", "to": to, "attached": [p.name for p in kw["attachments"]], "filed": True}

    return calls, send


def test_send_click_sends_then_logs_and_threads_under_the_newest_email(db):
    calls, send = _recorder()
    logged = []
    fields = {"to": TO, "subject": "Re: Data Engineer", "body": BODY, "log": {"scheme": "leadstatus", "key": "globex::data engineer"}}

    result = ss.apply_send_email(db, fields, send=send, log=lambda d, f: logged.append(f) or "logged ok")

    assert calls[0]["in_reply_to"] == "<new@globex.example>" and calls[0]["attachments"] == []
    assert logged == [fields["log"]]
    assert result["logged"] is True and result["detail"] == "logged ok"


def test_a_page_send_is_logged_as_email_whatever_route_the_card_showed(db):
    _, send = _recorder()
    logged = []
    for log in ({"scheme": "leadstatus", "key": "globex::data engineer", "sent_channel": "linkedin"},
                {"scheme": "decline", "key": "globex::data engineer", "channel": "linkedin"}):  # fmt: skip
        ss.apply_send_email(db, {"to": TO, "subject": "s", "body": BODY, "log": log}, send=send, log=lambda d, f: logged.append(f))

    assert logged[0]["sent_channel"] == "email" and "channel" not in logged[0]
    assert logged[1]["channel"] == "email" and "sent_channel" not in logged[1]


def test_send_click_without_a_lead_sends_with_no_reference_and_no_log(db):
    calls, send = _recorder()

    result = ss.apply_send_email(db, {"to": TO, "subject": "Hello", "body": BODY}, send=send)

    assert calls[0]["in_reply_to"] == "" and result["logged"] is False and "logError" not in result


def test_a_lead_with_no_usable_message_id_sends_without_a_reference(db):
    conn = connect(db)
    conn.execute("UPDATE job_conversations SET rfc_message_id = 'not an id' WHERE channel = 'email'")
    conn.commit()
    conn.close()
    calls, send = _recorder()

    ss.apply_send_email(db, {"to": TO, "subject": "Re", "body": BODY, "log": {"key": "globex::data engineer"}}, send=send, log=lambda d, f: "")

    assert calls[0]["in_reply_to"] == ""


def test_a_bare_message_id_gets_its_brackets(db):
    conn = connect(db)
    conn.execute("DELETE FROM job_conversations WHERE rfc_message_id = '<new@globex.example>'")
    conn.commit()
    conn.close()

    assert ss._reply_reference(db, "globex::data engineer") == "<old@globex.example>"


def test_a_sent_message_that_cannot_be_logged_says_so(db):
    _, send = _recorder()

    def log(d, f):
        raise LoggedSendError("Message sent needs a lead and a status.")

    result = ss.apply_send_email(db, {"to": TO, "subject": "Re", "body": BODY, "log": {"scheme": "leadstatus"}}, send=send, log=log)

    assert result["logged"] is False and result["logError"] == "Message sent needs a lead and a status."


def test_a_sent_message_whose_log_crashes_is_still_reported_as_sent(db):
    _, send = _recorder()

    def log(d, f):
        raise sqlite3.OperationalError("database is locked")

    result = ss.apply_send_email(db, {"to": TO, "subject": "Re", "body": BODY, "log": {"scheme": "leadstatus"}}, send=send, log=log)

    assert result["to"] == TO and result["logged"] is False
    assert result["logError"] == "OperationalError: database is locked"


def test_a_database_that_cannot_be_read_does_not_stop_the_send(db, monkeypatch):
    calls, send = _recorder()

    def locked(path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ss, "db_connect", locked)

    ss.apply_send_email(db, {"to": TO, "subject": "Re", "body": BODY, "log": {"key": "globex::data engineer"}}, send=send, log=lambda d, f: "")

    assert calls[0]["in_reply_to"] == ""


def test_send_click_attaches_the_package(db, tmp_path, monkeypatch):
    resume = tmp_path / "Shawn_Becker_Resume_Globex.docx"
    resume.write_bytes(b"x")
    monkeypatch.setattr(ss, "package_attachments", lambda folder: [resume])
    calls, send = _recorder()

    result = ss.apply_send_email(db, {"to": TO, "subject": "Re", "body": BODY, "attach_folder": str(tmp_path)}, send=send)

    assert calls[0]["attachments"] == [resume] and result["attached"] == [resume.name]


@pytest.mark.parametrize(
    ("found", "error"),
    [([], "no résumé or cover letter"), (ValueError("not a package folder"), "Could not attach the résumé: not a package folder")],
)
def test_send_click_stops_when_the_package_cannot_be_attached(db, monkeypatch, found, error):
    def attachments(folder):
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(ss, "package_attachments", attachments)
    calls, send = _recorder()

    with pytest.raises(ss.SendEmailError, match=error):
        ss.apply_send_email(db, {"to": TO, "subject": "Re", "body": BODY, "attach_folder": "/x"}, send=send)
    assert calls == []


def test_send_click_rejects_a_log_that_is_not_fields(db):
    with pytest.raises(ss.SendEmailError, match="Send the message fields"):
        ss.apply_send_email(db, {"to": TO, "subject": "Re", "body": BODY, "log": "leadstatus"})
