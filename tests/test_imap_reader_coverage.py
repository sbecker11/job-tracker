"""IMAP reader edges: login, multipart and HTML bodies, encoded headers,
and every failure path of list / fetch / move.

`imaplib.IMAP4_SSL` is replaced with a fake. No test opens a connection.
"""

from __future__ import annotations

import imaplib
from email.message import EmailMessage as StdEmailMessage

import pytest

from job_tracker.email import imap_reader
from job_tracker.email.imap_reader import (
    ImapAccount,
    ImapMessageGoneError,
    _decode_header_value,
    _fetch_raw_bytes,
    connect,
    ensure_folder,
    fetch_message,
    fetch_messages,
    list_message_uids,
    move_message,
    parse_rfc822_message,
)

ACCOUNT = ImapAccount(host="imap.example.com", port=993, user="me@example.com", password="not-a-real-one")  # pragma: allowlist secret

_RAW = (
    b"From: Pat Example <pat@example.com>\r\n"
    b"To: me@example.com\r\n"
    b"Subject: Platform Engineer at Acme\r\n"
    b"Message-Id: <one@example.com>\r\n"
    b"In-Reply-To: <zero@example.com>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\n"
    b"Role details inside.\r\n"
)


class _Imap:
    """Fake IMAP4_SSL connection. Each UID command answers from `replies`."""

    def __init__(self, host="", port=0, **replies):
        self.host = host
        self.port = port
        self.replies = replies
        self.calls: list[tuple] = []
        self.logged_in = None
        self.logged_out = False

    def login(self, user, password):
        self.logged_in = (user, password)
        return "OK", [b"logged in"]

    def logout(self):
        self.logged_out = True
        if self.replies.get("logout_error"):
            raise OSError("connection already closed")
        return "BYE", [b""]

    def select(self, folder):
        self.calls.append(("select", folder))
        return self.replies.get("select", "OK"), [b"1"]

    def create(self, folder):
        self.calls.append(("create", folder))
        if self.replies.get("create_error"):
            raise imaplib.IMAP4.error("[ALREADYEXISTS] Mailbox already exists")
        return "OK", [b"created"]

    def expunge(self):
        self.calls.append(("expunge",))
        return "OK", [None]

    def uid(self, command, *args):
        self.calls.append(("uid", command, args))
        reply = self.replies.get(command, ("OK", [None]))
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return reply(*args)
        return reply


def _names(conn: _Imap) -> list[str]:
    return [c[1] if c[0] == "uid" else c[0] for c in conn.calls]


# --- connect -----------------------------------------------------------------


def test_connect_logs_in_with_the_account(monkeypatch):
    made = []

    def factory(host, port):
        conn = _Imap(host, port)
        made.append(conn)
        return conn

    monkeypatch.setattr(imap_reader.imaplib, "IMAP4_SSL", factory)
    conn = connect(ACCOUNT)
    assert conn is made[0]
    assert (conn.host, conn.port) == ("imap.example.com", 993)
    assert conn.logged_in == ("me@example.com", ACCOUNT.password)


def test_from_env_uses_the_default_port_and_if_configured_returns_the_account(monkeypatch):
    monkeypatch.setenv("TESTBOX_IMAP_HOST", "imap.example.com")
    monkeypatch.delenv("TESTBOX_IMAP_PORT", raising=False)
    monkeypatch.setenv("TESTBOX_IMAP_USER", "me@example.com")
    monkeypatch.setenv("TESTBOX_IMAP_PASSWORD", "not-a-real-one")  # pragma: allowlist secret
    account = ImapAccount.from_env_if_configured("TESTBOX")
    assert account is not None
    assert account.port == imap_reader.DEFAULT_PORT
    assert account.host == "imap.example.com"


# --- header and body parsing -------------------------------------------------


def test_encoded_headers_are_decoded():
    assert _decode_header_value("=?utf-8?b?Q2Fmw6kgcm9sZQ==?=") == "Café role"
    assert _decode_header_value("=?iso-8859-1?q?Caf=E9?= role") == "Café role"
    assert _decode_header_value(None) == ""
    assert _decode_header_value("") == ""


def _multipart() -> bytes:
    msg = StdEmailMessage()
    msg["From"] = "=?utf-8?b?UGF0IEV4YW1wbGU=?= <pat@example.com>"
    msg["To"] = "me@example.com"
    msg["Subject"] = "=?utf-8?b?Q2Fmw6kgcm9sZQ==?="
    msg["Message-ID"] = "<multi@example.com>"
    msg.set_content("Plain part of the pitch.")
    msg.add_alternative("<p>HTML part of the <b>pitch</b>.</p>", subtype="html")
    msg.add_attachment(b"binary resume bytes", maintype="application", subtype="octet-stream", filename="jd.bin")
    msg.add_attachment("attached text must be ignored", subtype="plain", filename="notes.txt")
    return msg.as_bytes()


def test_multipart_keeps_plain_and_html_and_skips_attachments():
    message = parse_rfc822_message(_multipart(), uid="3", folder="INBOX.Archive")
    assert message.body_plain == "Plain part of the pitch."
    assert message.body_html == "<p>HTML part of the <b>pitch</b>.</p>"
    assert "attached text" not in message.body_plain
    assert message.subject == "Café role"
    assert message.from_address == "pat@example.com"
    assert message.id == "imap:<multi@example.com>"
    assert message.thread_id == "imap:<multi@example.com>"
    assert message.label_ids == ["INBOX.Archive"]


def test_html_only_message_gets_a_plain_text_rendering():
    raw = (
        b"From: pat@example.com\r\n"
        b"Subject: HTML only\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"\r\n"
        b"<html><body><p>Senior role at <b>Globex</b></p></body></html>\r\n"
    )
    message = parse_rfc822_message(raw, uid="4")
    assert message.body_html.startswith("<html>")
    assert "Senior role at" in message.body_plain
    assert "Globex" in message.body_plain
    assert "<" not in message.body_plain


def test_in_reply_to_is_kept_as_a_reference():
    message = parse_rfc822_message(_RAW, uid="1")
    assert message.rfc_message_id
    assert any("zero@example.com" in ref for ref in message.references)


# --- list_message_uids -------------------------------------------------------


def test_list_uids_fails_loudly_when_the_folder_cannot_be_selected():
    conn = _Imap(select="NO")
    with pytest.raises(RuntimeError, match="Failed to select IMAP folder 'INBOX.Missing'"):
        list_message_uids(conn, folder="INBOX.Missing")
    assert _names(conn) == ["select"]


@pytest.mark.parametrize("reply", [("NO", [b"1 2"]), ("OK", []), ("OK", [None])])
def test_list_uids_is_empty_when_the_search_fails_or_returns_nothing(reply):
    conn = _Imap(SEARCH=reply)
    assert list_message_uids(conn, criteria="SINCE 01-Jan-2026") == []
    assert conn.calls[-1] == ("uid", "SEARCH", (None, "SINCE 01-Jan-2026"))


def test_list_uids_accepts_text_replies():
    conn = _Imap(SEARCH=("OK", ["7 8"]))
    assert list_message_uids(conn) == ["7", "8"]


# --- fetch -------------------------------------------------------------------


def test_fetch_raw_bytes_finds_the_message_tuple_or_none():
    assert _fetch_raw_bytes(None) is None
    assert _fetch_raw_bytes([]) is None
    assert _fetch_raw_bytes([b")", None]) is None
    assert _fetch_raw_bytes([b"junk", (b"1 (RFC822 {5}", bytearray(b"hello")), b")"]) == b"hello"


@pytest.mark.parametrize("uid", ["", "0"])
def test_fetch_refuses_an_empty_or_zero_uid_without_asking_the_server(uid):
    conn = _Imap()
    with pytest.raises(ImapMessageGoneError, match="not a valid messageset"):
        fetch_message(conn, uid, folder="INBOX")
    assert conn.calls == []


def test_fetch_reraises_other_imap_errors():
    conn = _Imap(FETCH=imaplib.IMAP4.error("FETCH command error: BAD [b'Server busy']"))
    with pytest.raises(imaplib.IMAP4.error, match="Server busy"):
        fetch_message(conn, "5")


def test_fetch_with_a_failed_status_means_the_message_is_gone():
    conn = _Imap(FETCH=("NO", [(b"1 (RFC822 {n}", _RAW)]))
    with pytest.raises(ImapMessageGoneError, match="no longer in 'INBOX'"):
        fetch_message(conn, "5")


def _patch_connect(monkeypatch, conn: _Imap) -> None:
    monkeypatch.setattr(imap_reader.imaplib, "IMAP4_SSL", lambda host, port: conn)


def test_fetch_messages_lists_fetches_and_logs_out(monkeypatch):
    conn = _Imap(SEARCH=("OK", [b"4 5 6"]), FETCH=lambda uid, _spec: ("OK", [(b"x", _RAW)]))
    _patch_connect(monkeypatch, conn)

    messages = fetch_messages(ACCOUNT, folder="INBOX.Sent", criteria="ALL", limit=2)

    assert [m.subject for m in messages] == ["Platform Engineer at Acme"] * 2
    assert [m.label_ids for m in messages] == [["INBOX.Sent"]] * 2
    fetched = [c[2][0] for c in conn.calls if c[0] == "uid" and c[1] == "FETCH"]
    assert fetched == ["5", "6"]
    assert conn.logged_in == ("me@example.com", ACCOUNT.password)
    assert conn.logged_out is True


def test_fetch_messages_logs_out_even_when_a_fetch_fails_and_logout_errors(monkeypatch):
    conn = _Imap(SEARCH=("OK", [b"9"]), FETCH=("OK", [None]), logout_error=True)
    _patch_connect(monkeypatch, conn)
    with pytest.raises(ImapMessageGoneError):
        fetch_messages(ACCOUNT)
    assert conn.logged_out is True


# --- ensure_folder / move_message --------------------------------------------


def test_ensure_folder_ignores_an_existing_folder():
    conn = _Imap(create_error=True)
    assert ensure_folder(conn, "INBOX.JobTracker.SKIP") is None
    assert conn.calls == [("create", "INBOX.JobTracker.SKIP")]


@pytest.mark.parametrize("uid", ["", "0"])
def test_move_refuses_an_empty_or_zero_uid(uid):
    conn = _Imap()
    with pytest.raises(ImapMessageGoneError, match="not a valid messageset in 'INBOX'"):
        move_message(conn, uid, from_folder="INBOX", to_folder="INBOX.Done")
    assert conn.calls == []


def test_move_fails_when_the_source_folder_cannot_be_selected():
    conn = _Imap(select="NO")
    with pytest.raises(RuntimeError, match="Failed to select IMAP folder 'INBOX'"):
        move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done")
    assert _names(conn) == ["select"]


def test_move_reports_gone_when_the_copy_hits_an_invalid_messageset():
    conn = _Imap(COPY=imaplib.IMAP4.error("COPY command error: BAD [b'Invalid messageset']"))
    with pytest.raises(ImapMessageGoneError, match="gone before copy from 'INBOX'"):
        move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done")
    assert "STORE" not in _names(conn)
    assert "expunge" not in _names(conn)


def test_move_reraises_other_copy_errors():
    conn = _Imap(COPY=imaplib.IMAP4.error("COPY command error: BAD [b'Quota exceeded']"))
    with pytest.raises(imaplib.IMAP4.error, match="Quota exceeded"):
        move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done")


def test_move_fails_when_the_copy_is_refused_and_leaves_the_source_alone():
    conn = _Imap(COPY=("NO", [b"denied"]))
    with pytest.raises(RuntimeError, match="Failed to copy uid=5 from 'INBOX' to 'INBOX.Done'"):
        move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done")
    assert "STORE" not in _names(conn)


def test_move_counts_as_done_when_the_source_vanished_after_the_copy():
    conn = _Imap(STORE=imaplib.IMAP4.error("STORE command error: BAD [b'Invalid message set']"))
    assert move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done") is None
    assert _names(conn) == ["select", "create", "COPY", "STORE"]


def test_move_reraises_other_store_errors():
    conn = _Imap(STORE=imaplib.IMAP4.error("STORE command error: BAD [b'Read-only mailbox']"))
    with pytest.raises(imaplib.IMAP4.error, match="Read-only mailbox"):
        move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done")
    assert "expunge" not in _names(conn)


def test_move_fails_when_the_delete_flag_is_refused_and_does_not_expunge():
    conn = _Imap(STORE=("NO", [b"denied"]))
    with pytest.raises(RuntimeError, match="Failed to mark uid=5 deleted in 'INBOX'"):
        move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done")
    assert "expunge" not in _names(conn)


def test_move_copies_flags_deleted_and_expunges_in_order():
    conn = _Imap()
    move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.Done")
    assert _names(conn) == ["select", "create", "COPY", "STORE", "expunge"]
    assert conn.calls[2] == ("uid", "COPY", ("5", "INBOX.Done"))
    assert conn.calls[3] == ("uid", "STORE", ("5", "+FLAGS", r"(\Deleted)"))
