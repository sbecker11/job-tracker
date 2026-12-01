"""Tests for the plain-IMAP reader (job_tracker.email.imap_reader)."""

from __future__ import annotations

import imaplib

import pytest

from job_tracker.email.imap_reader import (
    ImapAccount,
    ImapMessageGoneError,
    fetch_message,
    imap_since_criteria,
    list_message_uids,
    move_message,
    parse_rfc822_message,
)


def test_imap_account_from_env_reads_prefixed_vars(monkeypatch):
    monkeypatch.setenv("SPEXTURE_IMAP_HOST", "imap.hostinger.com")
    monkeypatch.setenv("SPEXTURE_IMAP_PORT", "993")
    monkeypatch.setenv("SPEXTURE_IMAP_USER", "shawn.becker@spexture.com")
    monkeypatch.setenv("SPEXTURE_IMAP_PASSWORD", "secret")

    account = ImapAccount.from_env("SPEXTURE")
    assert account.host == "imap.hostinger.com"
    assert account.port == 993
    assert account.user == "shawn.becker@spexture.com"
    assert account.password == "secret"  # pragma: allowlist secret


def test_imap_account_from_env_missing_raises(monkeypatch):
    monkeypatch.delenv("SPEXTURE_IMAP_HOST", raising=False)
    monkeypatch.delenv("SPEXTURE_IMAP_USER", raising=False)
    monkeypatch.delenv("SPEXTURE_IMAP_PASSWORD", raising=False)

    with pytest.raises(RuntimeError, match="SPEXTURE_IMAP"):
        ImapAccount.from_env("SPEXTURE")


def test_from_env_if_configured_returns_none_when_missing(monkeypatch):
    monkeypatch.delenv("ICLOUD_IMAP_HOST", raising=False)
    monkeypatch.delenv("ICLOUD_IMAP_USER", raising=False)
    monkeypatch.delenv("ICLOUD_IMAP_PASSWORD", raising=False)
    assert ImapAccount.from_env_if_configured("ICLOUD") is None


def test_imap_since_criteria_uses_english_month():
    crit = imap_since_criteria(14)
    assert crit.startswith("SINCE ")
    month = crit.split("-")[1]
    assert month in {
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    }


_RAW_PLAIN_MESSAGE = (
    b"From: Cole Keener <cole@crbworkforce.com>\r\n"
    b"To: shawn.becker@spexture.com\r\n"
    b"Subject: Remote Senior Data Engineer - DIRECTV\r\n"
    b"Message-Id: <abc123@crbworkforce.com>\r\n"
    b"References: <parent-thread@crbworkforce.com>\r\n"
    b"Date: Tue, 22 Jul 2026 10:00:00 -0600\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\n"
    b"Here's the JD, let me know if you're interested.\r\n"
)


def test_parse_rfc822_message_maps_fields_and_namespaces_id():
    message = parse_rfc822_message(_RAW_PLAIN_MESSAGE, uid="42", folder="INBOX")
    assert message.id == "imap:<abc123@crbworkforce.com>"
    assert message.thread_id == "imap:<parent-thread@crbworkforce.com>"
    assert message.from_address == "cole@crbworkforce.com"
    assert message.to_address == "shawn.becker@spexture.com"
    assert message.subject == "Remote Senior Data Engineer - DIRECTV"
    assert "let me know if you're interested" in message.body_plain
    assert message.label_ids == ["INBOX"]
    assert message.reply_to == ""


def test_parse_rfc822_captures_linkedin_reply_to():
    raw = (
        b"From: Deven Mehta <hit-reply@linkedin.com>\r\n"
        b"To: shawn.becker@spexture.com\r\n"
        b"Reply-To: a971f516-ea0f-42bf-a315-bdb8d949c45f@reply.linkedin.com\r\n"
        b"Subject: Message replied: AWS AI Engineer\r\n"
        b"Message-Id: <li-1@linkedin.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Please send resume.\r\n"
    )
    message = parse_rfc822_message(raw, uid="9", folder="INBOX")
    assert message.reply_to == "a971f516-ea0f-42bf-a315-bdb8d949c45f@reply.linkedin.com"


def test_parse_rfc822_message_falls_back_to_uid_when_no_message_id():
    raw = (
        b"From: someone@example.com\r\n"
        b"To: shawn.becker@spexture.com\r\n"
        b"Subject: No Message-Id here\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Body text.\r\n"
    )
    message = parse_rfc822_message(raw, uid="7", folder="INBOX")
    assert message.id == "imap-uid:INBOX:7"
    assert message.thread_id == ""


def test_parse_rfc822_message_never_collides_with_gmail_hex_ids():
    """IMAP ids are always prefixed `imap:`/`imap-uid:` — see module
    docstring — so they can never collide with Gmail's hex message ids in
    the shared `processed_messages`/`job_conversations` tables."""
    message = parse_rfc822_message(_RAW_PLAIN_MESSAGE, uid="1", folder="INBOX")
    assert message.id.startswith("imap:")


class _FakeImap:
    """Minimal IMAP stub that records UID vs sequence-number commands."""

    def __init__(self, *, uids=b"5 6 7", fetch_payload=_RAW_PLAIN_MESSAGE, fetch_error=None):
        self.uids = uids
        self.fetch_payload = fetch_payload
        self.fetch_error = fetch_error
        self.calls: list[tuple] = []

    def select(self, folder):
        self.calls.append(("select", folder))
        return "OK", [b"3"]

    def search(self, *args):
        self.calls.append(("search", args))
        raise AssertionError("sequence-number SEARCH must not be used")

    def fetch(self, *args):
        self.calls.append(("fetch", args))
        raise AssertionError("sequence-number FETCH must not be used")

    def copy(self, *args):
        self.calls.append(("copy", args))
        raise AssertionError("sequence-number COPY must not be used")

    def store(self, *args):
        self.calls.append(("store", args))
        raise AssertionError("sequence-number STORE must not be used")

    def uid(self, command, *args):
        command = command.upper()
        self.calls.append(("uid", command, args))
        if command == "SEARCH":
            return "OK", [self.uids]
        if command == "FETCH":
            if self.fetch_error is not None:
                raise self.fetch_error
            if self.fetch_payload is None:
                return "OK", [None]
            return "OK", [(b"1 (UID 5 RFC822 {n}", self.fetch_payload)]
        if command == "COPY":
            return "OK", [None]
        if command == "STORE":
            return "OK", [None]
        raise AssertionError(f"unexpected UID command {command}")

    def create(self, folder):
        self.calls.append(("create", folder))
        return "OK", [b"Completed"]

    def expunge(self):
        self.calls.append(("expunge",))
        return "OK", [None]


def test_list_message_uids_uses_uid_search_not_sequence_search():
    conn = _FakeImap(uids=b"101 102 103")
    assert list_message_uids(conn, folder="INBOX", criteria="ALL") == ["101", "102", "103"]
    assert any(c[0] == "uid" and c[1] == "SEARCH" for c in conn.calls)
    assert not any(c[0] == "search" for c in conn.calls)


def test_list_message_uids_drops_zero_and_applies_limit():
    conn = _FakeImap(uids=b"0 10 11 12")
    assert list_message_uids(conn, limit=2) == ["11", "12"]


def test_fetch_message_uses_uid_fetch():
    conn = _FakeImap()
    message = fetch_message(conn, "5", folder="INBOX")
    assert message.from_address == "cole@crbworkforce.com"
    assert any(c[0] == "uid" and c[1] == "FETCH" and c[2][0] == "5" for c in conn.calls)
    assert not any(c[0] == "fetch" for c in conn.calls)


def test_fetch_message_invalid_messageset_is_gone_not_retryable():
    conn = _FakeImap(
        fetch_error=imaplib.IMAP4.error(
            "FETCH command error: BAD [b'Error in IMAP command FETCH: Invalid messageset (0.001 + 0.000 secs).']"
        )
    )
    with pytest.raises(ImapMessageGoneError, match="uid=5"):
        fetch_message(conn, "5", folder="INBOX")


def test_fetch_message_empty_uid_fetch_is_gone():
    conn = _FakeImap(fetch_payload=None)
    with pytest.raises(ImapMessageGoneError, match="no longer"):
        fetch_message(conn, "99", folder="INBOX")


def test_move_message_uses_uid_copy_and_store():
    conn = _FakeImap()
    move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.JobTracker.SKIP")
    assert any(c[0] == "uid" and c[1] == "COPY" and c[2][0] == "5" for c in conn.calls)
    assert any(c[0] == "uid" and c[1] == "STORE" and c[2][0] == "5" for c in conn.calls)
    assert ("expunge",) in conn.calls
    assert not any(c[0] in {"copy", "store", "fetch", "search"} for c in conn.calls)


class _ExpungeRenumberMailbox:
    """Hostinger/Dovecot-shaped stub: sequence numbers renumber after EXPUNGE; UIDs do not.

    Reproduces the PR #6 bug: SEARCH returns seq 1..N, mid-run move+EXPUNGE invalidates
    later seq numbers → ``Invalid messageset``, while the same messages stay reachable by UID.
    """

    def __init__(self, uids: list[int]):
        # mailbox order = ascending sequence; values are stable UIDs
        self._uids = list(uids)
        self.deleted: set[int] = set()
        self.calls: list[tuple] = []

    def select(self, folder):
        self.calls.append(("select", folder))
        return "OK", [str(len(self._uids)).encode()]

    def search(self, charset, *criteria):
        self.calls.append(("search", charset, criteria))
        seqs = b" ".join(str(i).encode() for i in range(1, len(self._uids) + 1))
        return "OK", [seqs]

    def fetch(self, messageset, parts):
        self.calls.append(("fetch", messageset, parts))
        try:
            seq = int(messageset)
        except (TypeError, ValueError) as exc:
            raise imaplib.IMAP4.error(
                "FETCH command error: BAD [b'Error in IMAP command FETCH: Invalid messageset']"
            ) from exc
        if seq < 1 or seq > len(self._uids):
            raise imaplib.IMAP4.error(
                "FETCH command error: BAD [b'Error in IMAP command FETCH: Invalid messageset "
                "(0.001 + 0.000 secs).']"
            )
        uid = self._uids[seq - 1]
        return "OK", [(f"{seq} (RFC822 {{n}}".encode(), _RAW_PLAIN_MESSAGE)]

    def uid(self, command, *args):
        command = command.upper()
        self.calls.append(("uid", command, args))
        if command == "SEARCH":
            payload = b" ".join(str(u).encode() for u in self._uids)
            return "OK", [payload]
        if command == "FETCH":
            uid = int(args[0])
            if uid not in self._uids:
                raise imaplib.IMAP4.error(
                    "FETCH command error: BAD [b'Error in IMAP command FETCH: Invalid messageset "
                    "(0.001 + 0.000 secs).']"
                )
            return "OK", [(f"1 (UID {uid} RFC822 {{n}}".encode(), _RAW_PLAIN_MESSAGE)]
        if command == "COPY":
            uid = int(args[0])
            if uid not in self._uids:
                raise imaplib.IMAP4.error(
                    "COPY command error: BAD [b'Error in IMAP command COPY: Invalid messageset']"
                )
            return "OK", [None]
        if command == "STORE":
            uid = int(args[0])
            if uid not in self._uids:
                raise imaplib.IMAP4.error(
                    "STORE command error: BAD [b'Error in IMAP command STORE: Invalid messageset']"
                )
            self.deleted.add(uid)
            return "OK", [None]
        raise AssertionError(f"unexpected UID command {command}")

    def create(self, folder):
        self.calls.append(("create", folder))
        return "OK", [b"Completed"]

    def expunge(self):
        self.calls.append(("expunge",))
        self._uids = [u for u in self._uids if u not in self.deleted]
        self.deleted.clear()
        return "OK", [None]


def test_sequence_fetch_after_expunge_fails_while_uid_path_succeeds():
    """Classic Hostinger failure: seq snapshot goes stale after EXPUNGE; UIDs stay valid."""
    mailbox = _ExpungeRenumberMailbox([101, 102, 103])

    # Pre-fix mistaken path: SEARCH returns sequence numbers 1 2 3.
    status, data = mailbox.search(None, "ALL")
    assert status == "OK"
    seq_snapshot = data[0].split()
    assert seq_snapshot == [b"1", b"2", b"3"]

    # Mid-run move of the first message EXPUNGEs it → sequences renumber.
    move_message(mailbox, "101", from_folder="INBOX", to_folder="INBOX.JobTracker.SKIP")
    assert mailbox._uids == [102, 103]

    # Stale sequence "3" from the original SEARCH is now Invalid messageset.
    with pytest.raises(imaplib.IMAP4.error, match="Invalid messageset"):
        mailbox.fetch(seq_snapshot[2].decode(), "(RFC822)")

    # UID path (what list_message_uids + fetch_message use) still reaches remaining mail.
    remaining = list_message_uids(mailbox, folder="INBOX", criteria="ALL")
    assert remaining == ["102", "103"]
    for uid in remaining:
        message = fetch_message(mailbox, uid, folder="INBOX")
        assert message.from_address == "cole@crbworkforce.com"


def test_mid_run_move_expunge_does_not_break_later_uid_fetches():
    """Triage loop shape: move+EXPUNGE uid 101, then still UID-FETCH 102/103."""
    mailbox = _ExpungeRenumberMailbox([101, 102, 103])
    uids = list_message_uids(mailbox, folder="INBOX")
    assert uids == ["101", "102", "103"]

    move_message(mailbox, uids[0], from_folder="INBOX", to_folder="INBOX.JobTracker.PURSUE")
    later = [fetch_message(mailbox, uid, folder="INBOX") for uid in uids[1:]]
    assert [m.id for m in later] == ["imap:<abc123@crbworkforce.com>", "imap:<abc123@crbworkforce.com>"]
    assert not any(c[0] in {"search", "fetch", "copy", "store"} for c in mailbox.calls)


def test_fetch_message_rejects_zero_and_empty_uid():
    conn = _FakeImap()
    with pytest.raises(ImapMessageGoneError, match="not a valid messageset"):
        fetch_message(conn, "0", folder="INBOX")
    with pytest.raises(ImapMessageGoneError, match="not a valid messageset"):
        fetch_message(conn, "", folder="INBOX")


def test_fetch_message_non_messageset_imap_error_propagates():
    conn = _FakeImap(fetch_error=imaplib.IMAP4.error("FETCH command error: BAD [b'Server busy']"))
    with pytest.raises(imaplib.IMAP4.error, match="Server busy"):
        fetch_message(conn, "5", folder="INBOX")


def test_move_message_invalid_messageset_on_copy_is_gone():
    conn = _FakeImap(
        fetch_error=None,
    )
    # Override uid COPY to raise Invalid messageset (gone before copy).
    original_uid = conn.uid

    def uid(command, *args):
        if command.upper() == "COPY":
            raise imaplib.IMAP4.error(
                "COPY command error: BAD [b'Error in IMAP command COPY: Invalid messageset']"
            )
        return original_uid(command, *args)

    conn.uid = uid  # type: ignore[method-assign]
    with pytest.raises(ImapMessageGoneError, match="gone before copy"):
        move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.JobTracker.SKIP")


def test_move_message_store_invalid_messageset_after_copy_is_ok():
    """Copied OK but source UID already gone on STORE — treat as successfully moved."""
    conn = _FakeImap()
    original_uid = conn.uid

    def uid(command, *args):
        if command.upper() == "STORE":
            raise imaplib.IMAP4.error(
                "STORE command error: BAD [b'Error in IMAP command STORE: Invalid messageset']"
            )
        return original_uid(command, *args)

    conn.uid = uid  # type: ignore[method-assign]
    move_message(conn, "5", from_folder="INBOX", to_folder="INBOX.JobTracker.SKIP")
    assert ("expunge",) not in conn.calls


def test_move_message_rejects_zero_uid():
    conn = _FakeImap()
    with pytest.raises(ImapMessageGoneError, match="not a valid messageset"):
        move_message(conn, "0", from_folder="INBOX", to_folder="INBOX.JobTracker.SKIP")
