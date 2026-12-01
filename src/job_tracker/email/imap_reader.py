"""IMAP reader for non-Gmail mailboxes.

Added 2026-07-22 after a real gap: `shawn.becker@spexture.com` — the email
address on Shawn's résumé header — is Hostinger-hosted (plain IMAP), not
Gmail/Google Workspace. Cole Keener (DIRECTV recruiter)'s LinkedIn replies
and direct emails landed there and NOT in `shawnbecker.recruiting@gmail.com`,
which is the only mailbox the Gmail-API-based automation
(`gmail_reader.py`/`gmail_writer.py`) can see. One message was confirmed to
have reached `spexture.com` and never reached the recruiting Gmail account
at all — a genuine, silent delivery gap, not just a processing backlog.

This module mirrors `gmail_reader.py`'s `EmailMessage`-producing interface
closely enough that triage/extraction/comms-match code downstream can
consume either source interchangeably, but stays purely IMAP: no OAuth, no
Gmail labels — just a username/password login (`IMAP4_SSL`) and IMAP folders
as the label/archive equivalent.

Credentials come from the environment (populated from the shared `.env`,
see `job_tracker/__init__.py`'s env loader) — `<PREFIX>_IMAP_HOST/PORT/USER/
PASSWORD`. Never hardcode or log a password; `ImapAccount.from_env` reads it
but nothing in this module ever prints `account.password`.
"""

from __future__ import annotations

import email as email_lib
import imaplib
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message as EmailLibMessage
from email.utils import parseaddr

from job_tracker.email.models import EmailMessage, normalize_rfc_id, rfc_id_list
from job_tracker.htmltext import html_to_text

DEFAULT_PORT = 993
# IMAP SEARCH dates must use English month abbreviations (locale-independent).
_IMAP_MONTHS = (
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
)


class ImapMessageGoneError(RuntimeError):
    """UID is no longer fetchable in the selected mailbox.

    Raised when UID FETCH fails because the message was already expunged/moved
    (or the server rejects the set as invalid). Callers should skip the UID
    without treating it as a transient triage error that must be retried forever.
    """


@dataclass
class ImapAccount:
    host: str
    port: int
    user: str
    password: str  # pragma: allowlist secret

    @classmethod
    def from_env(cls, prefix: str) -> "ImapAccount":
        """`prefix` e.g. "SPEXTURE" reads SPEXTURE_IMAP_HOST/PORT/USER/PASSWORD."""
        host = os.environ.get(f"{prefix}_IMAP_HOST", "")
        port_raw = os.environ.get(f"{prefix}_IMAP_PORT", "") or str(DEFAULT_PORT)
        user = os.environ.get(f"{prefix}_IMAP_USER", "")
        password = os.environ.get(f"{prefix}_IMAP_PASSWORD", "")  # pragma: allowlist secret
        missing = [name for name, value in (("HOST", host), ("USER", user), ("PASSWORD", password)) if not value]
        if missing:
            raise RuntimeError(
                f"Missing {', '.join(f'{prefix}_IMAP_{m}' for m in missing)} in the environment. "
                "Fill these in directly in the shared .env file — never paste a password into chat."
            )
        return cls(host=host, port=int(port_raw), user=user, password=password)  # pragma: allowlist secret

    @classmethod
    def from_env_if_configured(cls, prefix: str) -> "ImapAccount | None":
        """Same as `from_env`, but returns None instead of raising when creds are missing.

        Used by `--personal-mailbox` so an optional iCloud account can be skipped
        (exit 0) instead of HALTing the hourly schedule.
        """
        try:
            return cls.from_env(prefix)
        except RuntimeError:
            return None


def imap_since_criteria(days: int) -> str:
    """IMAP SEARCH `SINCE DD-Mon-YYYY` for mail on/after this many days ago."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, int(days)))
    return f"SINCE {cutoff.day:02d}-{_IMAP_MONTHS[cutoff.month - 1]}-{cutoff.year}"


def connect(account: ImapAccount) -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL(account.host, account.port)
    conn.login(account.user, account.password)
    return conn


def _decode_header_value(value: str | None) -> str:
    if not value:
        return ""
    decoded = ""
    for text, charset in decode_header(value):
        if isinstance(text, bytes):
            decoded += text.decode(charset or "utf-8", errors="replace")
        else:
            decoded += text
    return decoded


def _extract_bodies(msg: EmailLibMessage) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if "attachment" in str(part.get("Content-Disposition") or ""):
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if part.get_content_type() == "text/plain":
                plain_parts.append(text)
            elif part.get_content_type() == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload is not None:
            charset = msg.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)
    return "\n".join(plain_parts), "\n".join(html_parts)


def parse_rfc822_message(raw_bytes: bytes, *, uid: str, folder: str = "INBOX") -> EmailMessage:
    """Convert a raw RFC822 message (as returned by IMAP FETCH) into the same
    `EmailMessage` shape `gmail_reader.parse_gmail_message` produces."""
    msg = email_lib.message_from_bytes(raw_bytes)
    body_plain, body_html = _extract_bodies(msg)
    if not body_plain.strip() and body_html.strip():
        body_plain = html_to_text(body_html)

    _, from_address = parseaddr(_decode_header_value(msg.get("From", "")))
    _, to_address = parseaddr(_decode_header_value(msg.get("To", "")))
    _, reply_to = parseaddr(_decode_header_value(msg.get("Reply-To", "")))
    message_id = (msg.get("Message-Id") or msg.get("Message-ID") or "").strip()
    references = (msg.get("References") or "").split()

    return EmailMessage(
        # Prefixed so these ids never collide with Gmail's hex message ids in
        # shared tables (job_conversations.message_id, processed_messages).
        id=f"imap:{message_id}" if message_id else f"imap-uid:{folder}:{uid}",
        thread_id=f"imap:{references[0]}" if references else (f"imap:{message_id}" if message_id else ""),
        from_address=from_address,
        to_address=to_address,
        subject=_decode_header_value(msg.get("Subject", "")),
        date=msg.get("Date", ""),
        body_plain=body_plain.strip(),
        body_html=body_html.strip(),
        reply_to=reply_to or "",
        label_ids=[folder],
        rfc_message_id=normalize_rfc_id(message_id),
        references=rfc_id_list(msg.get("References") or "", msg.get("In-Reply-To") or ""),
    )


def list_message_uids(
    conn: imaplib.IMAP4_SSL, *, folder: str = "INBOX", criteria: str = "ALL", limit: int | None = None
) -> list[str]:
    """Return stable IMAP UIDs for `criteria` (not sequence numbers).

    Must stay paired with UID FETCH / UID COPY / UID STORE. Plain SEARCH+FETCH
    uses sequence numbers that renumber after every EXPUNGE — which is exactly
    what `move_message` does — and produces Hostinger/Dovecot
    ``Invalid messageset`` errors on later UIDs in the same run.
    """
    status, _ = conn.select(folder)
    if status != "OK":
        raise RuntimeError(f"Failed to select IMAP folder {folder!r}")
    # uid('SEARCH', None, criteria): None is skipped by imaplib._command, so
    # this sends `UID SEARCH <criteria>` (same charset=None pattern as search()).
    status, data = conn.uid("SEARCH", None, criteria)
    if status != "OK" or not data or data[0] is None:
        return []
    uids = [u.decode() if isinstance(u, (bytes, bytearray)) else str(u) for u in data[0].split()]
    uids = [u for u in uids if u and u != "0"]
    if limit:
        uids = uids[-limit:]
    return uids


def _fetch_raw_bytes(data) -> bytes | None:
    """Pull RFC822 bytes out of a UID FETCH response, or None if the UID is gone."""
    if not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _is_invalid_messageset(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "invalid messageset" in text or "invalid message set" in text


def fetch_message(conn: imaplib.IMAP4_SSL, uid: str, *, folder: str = "INBOX") -> EmailMessage:
    """UID FETCH one message. Raises ImapMessageGoneError when the UID is absent."""
    if not uid or uid == "0":
        raise ImapMessageGoneError(f"IMAP uid={uid!r} is not a valid messageset in {folder!r}")
    try:
        status, data = conn.uid("FETCH", uid, "(RFC822)")
    except imaplib.IMAP4.error as exc:
        if _is_invalid_messageset(exc):
            raise ImapMessageGoneError(
                f"IMAP uid={uid} gone or invalid in {folder!r}: {exc}"
            ) from exc
        raise
    raw_bytes = _fetch_raw_bytes(data) if status == "OK" else None
    if raw_bytes is None:
        raise ImapMessageGoneError(f"IMAP uid={uid} no longer in {folder!r} (fetch empty)")
    return parse_rfc822_message(raw_bytes, uid=str(uid), folder=folder)


def fetch_messages(
    account: ImapAccount,
    *,
    folder: str = "INBOX",
    criteria: str = "ALL",
    limit: int | None = None,
) -> list[EmailMessage]:
    """One-shot: connect, list matching uids, fetch each, disconnect."""
    conn = connect(account)
    try:
        uids = list_message_uids(conn, folder=folder, criteria=criteria, limit=limit)
        return [fetch_message(conn, uid, folder=folder) for uid in uids]
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def ensure_folder(conn: imaplib.IMAP4_SSL, folder: str) -> None:
    """Create an IMAP folder (the label equivalent) if it doesn't already exist."""
    try:
        conn.create(folder)
    except imaplib.IMAP4.error:
        pass  # already exists — imaplib has no clean "IF NOT EXISTS", so just swallow


def move_message(conn: imaplib.IMAP4_SSL, uid: str, *, from_folder: str, to_folder: str) -> None:
    """Move a message to another folder — the IMAP equivalent of
    `gmail_writer.label_and_archive`'s label+archive (folder membership
    instead of label ids; leaving INBOX instead of removing the INBOX label).

    Uses UID COPY / UID STORE so sequence-number renumbering after EXPUNGE
    cannot invalidate other UIDs still queued in the same triage run.
    """
    if not uid or uid == "0":
        raise ImapMessageGoneError(f"IMAP uid={uid!r} is not a valid messageset in {from_folder!r}")
    status, _ = conn.select(from_folder)
    if status != "OK":
        raise RuntimeError(f"Failed to select IMAP folder {from_folder!r}")
    ensure_folder(conn, to_folder)
    try:
        copy_status, _ = conn.uid("COPY", uid, to_folder)
    except imaplib.IMAP4.error as exc:
        if _is_invalid_messageset(exc):
            raise ImapMessageGoneError(
                f"IMAP uid={uid} gone before copy from {from_folder!r}: {exc}"
            ) from exc
        raise
    if copy_status != "OK":
        raise RuntimeError(f"Failed to copy uid={uid} from {from_folder!r} to {to_folder!r}")
    try:
        store_status, _ = conn.uid("STORE", uid, "+FLAGS", r"(\Deleted)")
    except imaplib.IMAP4.error as exc:
        if _is_invalid_messageset(exc):
            # Copied successfully; source UID already gone — treat as moved.
            return
        raise
    if store_status != "OK":
        raise RuntimeError(f"Failed to mark uid={uid} deleted in {from_folder!r}")
    conn.expunge()
