"""Send a recruiter reply from shawn.becker@spexture.com, straight from the page.

The Pending Actions page used to open a Gmail compose window for an email
reply. Spexture mail is hosted at Hostinger, not Google, so that window
belonged to another account and the reply went out from the wrong address
(found 2026-12-23). This module sends the reply through Spexture's own mail
server instead, so the From address is always the one on the résumé.

One send does four things, in this order:

1. sends the message (blind copy to the recruiting mailbox, as before, so the
   Sent scan still sees it);
2. files a copy in the Spexture mailbox's Sent folder (best effort);
3. logs it on the lead through the same path as a Message sent? click;
4. reports what happened, so the page never says "sent" for a message that
   was not accepted by the mail server.

The mailbox login is the one the tracker already uses to read Spexture mail
(``SPEXTURE_IMAP_*`` in the shared .env). ``SPEXTURE_SMTP_HOST`` /
``SPEXTURE_SMTP_PORT`` override the mail server; by default it is the IMAP
host with ``imap.`` replaced by ``smtp.``, port 465.
"""

from __future__ import annotations

import hashlib
import imaplib
import ipaddress
import json
import mimetypes
import os
import re
import smtplib
import socket
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from urllib.parse import urlparse

from job_tracker.email.imap_reader import ImapAccount
from job_tracker.email.imap_reader import connect as imap_connect
from job_tracker.pipeline.logged_send import LoggedSendError, apply_logged_send
from job_tracker.pipeline.reply_continuity import RECRUITING_GMAIL_USER
from job_tracker.pipeline.reveal_package import package_attachments
from job_tracker.pipeline.store import connect as db_connect

FROM_NAME = "Shawn Becker"
SENT_FOLDER = "INBOX.Sent"
MAX_BODY_CHARS = 20_000
# The same message to the same person within this many seconds is a double
# click or a retry of a request that did go through: refuse it.
REPEAT_WINDOW_SECONDS = 120
# LOG-8: every message that went is recorded on disk, so the same text to the
# same person is refused for a week, across restarts of the page's server.
SENT_RECORD_PATH = Path(__file__).resolve().parents[3] / "var" / "spexture_sent_record.json"
SENT_RECORD_SECONDS = 7 * 86400

_ADDRESS_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_OWN_ADDRESS_RE = re.compile(r"(?i)@spexture\.com$|^shawnbecker\.recruiting@|^scbboston@|^sbecker@alum\.mit\.edu$")

_recent: dict[tuple[str, str, str], float] = {}
_recent_lock = threading.Lock()


class SendEmailError(ValueError):
    """The message was not sent. The text is safe to show in the page."""


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def page_origin_allowed(origin: str | None, host_header: str | None) -> bool:
    """True when a request comes from the Pending Actions page itself.

    The API listens on this machine only, but any web page open in the browser
    can still post to it, and a page from anywhere else must never be able to
    send mail as Shawn. Two tests, both required:

    1. Same origin: the Origin header's host and port equal the Host header.
       The page reaches the API through its own server, which passes Host on
       unchanged, so only the page's own address matches. A page on another
       port of this machine does not, whether it posts here or to the page's
       server. A request with no Origin header is refused.
    2. A name we serve under: an IP address, or one of this machine's names
       (the same list the page's server accepts, ``PENDING_ACTIONS_UI_ALLOWED_HOSTS``
       included). This stops a foreign name pointed at this machine.
    """
    parsed = urlparse(origin or "")
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme not in {"http", "https"}:
        return False
    if parsed.netloc.lower() != (host_header or "").strip().lower():
        return False
    if _is_ip(host):
        return True
    name = socket.gethostname().lower()
    short = name.split(".")[0]
    allowed = {"localhost", "mini1", "mini1.local", name, short, f"{short}.local"}
    for var in ("PENDING_ACTIONS_UI_ALLOWED_HOSTS", "PENDING_ACTIONS_ORIGIN_HOSTS"):
        allowed |= {h.strip().lower() for h in os.environ.get(var, "").split(",") if h.strip()}
    return host in allowed


def smtp_endpoint(account: ImapAccount) -> tuple[str, int]:
    host = os.environ.get("SPEXTURE_SMTP_HOST", "") or re.sub(r"^imap\.", "smtp.", account.host)
    return host, int(os.environ.get("SPEXTURE_SMTP_PORT", "") or 465)


def build_message(
    *,
    sender: str,
    to: str,
    subject: str,
    body: str,
    bcc: str = RECRUITING_GMAIL_USER,
    attachments: list[Path] | None = None,
    in_reply_to: str = "",
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"{FROM_NAME} <{sender}>"
    msg["To"] = to
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    for path in attachments or []:
        kind, _ = mimetypes.guess_type(path.name)
        maintype, _, subtype = (kind or "application/octet-stream").partition("/")
        msg.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name)
    return msg


def _checked(to: str, subject: str, body: str) -> tuple[str, str, str]:
    to, subject = to.strip(), " ".join(subject.split())
    if not _ADDRESS_RE.match(to):
        raise SendEmailError("That is not one email address.")
    if _OWN_ADDRESS_RE.search(to):
        raise SendEmailError("That is one of your own addresses, not the recruiter's.")
    if not subject:
        raise SendEmailError("The message needs a subject.")
    if not body.strip():
        raise SendEmailError("Write the message first.")
    if len(body) > MAX_BODY_CHARS:
        raise SendEmailError("The message is too long to send from the page.")
    return to, subject, body


def _fingerprint(to: str, body: str) -> str:
    """The same words to the same person, whatever the subject or spacing."""
    text = " ".join(body.split()).lower()
    return hashlib.sha256(f"{to.lower()}\n{text}".encode()).hexdigest()


def _load_record(now: float) -> list[dict]:
    try:
        rows = json.loads(SENT_RECORD_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict) and now - float(r.get("at") or 0) <= SENT_RECORD_SECONDS]


def _recorded_at(to: str, body: str, now: float) -> float | None:
    fp = _fingerprint(to, body)
    for row in _load_record(now):
        if row.get("fp") == fp:
            return float(row["at"])
    return None


def _record_sent(to: str, body: str, now: float) -> None:
    """Keep this send on disk (LOG-8). A failure to write never un-sends it."""
    rows = _load_record(now)
    rows.append({"fp": _fingerprint(to, body), "at": now})
    try:
        SENT_RECORD_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SENT_RECORD_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows), encoding="utf-8")
        tmp.replace(SENT_RECORD_PATH)
    except OSError:
        pass


def _claim(key: tuple[str, str, str], now: float) -> None:
    """Reserve this message before sending, so a second identical request that
    arrives while the first is still going out is refused too, and refuse one
    already sent to this person in the last week (LOG-8)."""
    with _recent_lock:
        for old, at in list(_recent.items()):
            if now - at > REPEAT_WINDOW_SECONDS:
                del _recent[old]
        if key in _recent:
            raise SendEmailError("This exact message was already sent to that address a moment ago.")
        when = _recorded_at(key[0], key[2], now)
        if when is not None:
            stamp = time.strftime("%a %b %-d at %-I:%M %p", time.localtime(when))
            raise SendEmailError(f"This message was already sent to that address ({stamp}). It was not sent again.")
        _recent[key] = now


def _release(key: tuple[str, str, str]) -> None:
    with _recent_lock:
        _recent.pop(key, None)


def _file_in_sent(account: ImapAccount, msg: EmailMessage, *, connect=imap_connect) -> bool:
    """Put a copy in the mailbox's Sent folder. A failure here does not undo the send."""
    try:
        conn = connect(account)
        try:
            status, _ = conn.append(SENT_FOLDER, "(\\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        finally:
            conn.logout()
    except Exception:
        return False
    return status == "OK"


def send_email(
    to: str,
    subject: str,
    body: str,
    *,
    attachments: list[Path] | None = None,
    in_reply_to: str = "",
    account: ImapAccount | None = None,
    smtp=smtplib.SMTP_SSL,
    connect=imap_connect,
    clock=time.time,
) -> dict:
    """Send one message from the Spexture mailbox. Raises SendEmailError when it did not go."""
    to, subject, body = _checked(to, subject, body)
    if account is None:
        account = ImapAccount.from_env_if_configured("SPEXTURE")
    if account is None:
        raise SendEmailError("The Spexture mailbox login is not set up on this machine (SPEXTURE_IMAP_* in .env).")
    key = (to.lower(), subject, body)
    now = clock()
    _claim(key, now)
    msg = build_message(
        sender=account.user, to=to, subject=subject, body=body, attachments=attachments, in_reply_to=in_reply_to
    )
    host, port = smtp_endpoint(account)
    try:
        server = smtp(host, port, timeout=30)
        try:
            server.login(account.user, account.password)
            refused = server.send_message(msg)
        finally:
            try:
                server.quit()
            except smtplib.SMTPException:
                pass
    except (smtplib.SMTPException, OSError) as exc:
        _release(key)
        raise SendEmailError(f"The mail server did not accept the message: {exc}") from exc
    if any(r.lower() == to.lower() for r in refused):
        _release(key)
        raise SendEmailError(f"The mail server refused {to}.")
    _record_sent(to, body, now)
    del msg["Bcc"]  # the filed copy shows what the recipient got
    result = {
        "from": account.user,
        "to": to,
        "attached": [p.name for p in attachments or []],
        "filed": _file_in_sent(account, msg, connect=connect),
    }
    if refused:
        # The recruiter got it; only the blind copy was turned away. It is sent.
        result["warning"] = f"The mail server refused the copy to {', '.join(sorted(refused))}."
    return result


def _reply_reference(db: Path, job_key: str) -> str:
    """Message-ID of the newest email this lead's recruiter sent, so the reply threads under it."""
    if not job_key:
        return ""
    try:
        conn = db_connect(db)
        try:
            row = conn.execute(
                "SELECT rfc_message_id FROM job_conversations WHERE job_key = ? AND direction = 'inbound' "
                "AND channel = 'email' AND COALESCE(rfc_message_id, '') <> '' ORDER BY occurred_at DESC LIMIT 1",
                (job_key,),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return ""  # a busy database must not stop the send; it just will not thread
    ref = (row[0] if row else "").strip()
    if "@" not in ref or any(c.isspace() for c in ref):
        return ""
    return ref if ref.startswith("<") else f"<{ref}>"


def apply_send_email(db: Path, fields: dict, *, send=send_email, log=apply_logged_send) -> dict:
    """One Send click from the page: send, then log on the lead.

    ``fields``: ``to``, ``subject``, ``body``; optional ``attach_folder`` (the
    lead's package folder: its résumé and cover letter are attached) and
    ``log`` (the same fields a Message sent? click posts).
    """
    log_fields = fields.get("log")
    if log_fields is not None and not isinstance(log_fields, dict):
        raise SendEmailError("Send the message fields.")
    attachments: list[Path] = []
    folder = str(fields.get("attach_folder") or "").strip()
    if folder:
        try:
            attachments = package_attachments(Path(folder))
        except ValueError as exc:
            raise SendEmailError(f"Could not attach the résumé: {exc}.") from exc
        if not attachments:
            raise SendEmailError("That lead's folder has no résumé or cover letter to attach.")
    job_key = str((log_fields or {}).get("key") or "").strip()
    result = send(
        str(fields.get("to") or ""),
        str(fields.get("subject") or ""),
        str(fields.get("body") or ""),
        attachments=attachments,
        in_reply_to=_reply_reference(db, job_key),
    )
    result["logged"] = False
    if log_fields:
        # It went by email whatever route the card showed first.
        log_fields = {**log_fields, **{k: "email" for k in ("sent_channel", "channel") if k in log_fields}}
        try:
            result["detail"] = log(db, log_fields)
            result["logged"] = True
        except LoggedSendError as exc:
            result["logError"] = str(exc)
        except Exception as exc:
            # The mail has gone. Whatever stopped the log (a busy database, say),
            # the page must hear "sent, not logged", never silence.
            result["logError"] = f"{type(exc).__name__}: {exc}"
    return result
