"""The quoted thread under a reply (REQUIREMENTS DRAFT-12, added 2027-01-01).

A reply written on the Pending Actions page starts with what a mail app would
put there, so it reads like a normal reply. Shawn can delete it in the message
box before sending.

- **Email:** the recruiter's message, quoted in full under an attribution line
  ("On Wed, Dec 30, 2026 at 5:40 PM MST, Stephanie Cunningham <s@x.com>
  wrote:"), each line starting with "> ". Their email usually quotes the
  earlier back-and-forth already, so this carries the whole thread. Tracking
  links, LinkedIn chrome and invisible padding are removed first.
- **LinkedIn:** LinkedIn shows the whole conversation beside the reply, so
  the reply carries only an indented list of the thread's messages, newest
  first, each as sender and time ("> Stephanie Cunningham — Wed, Dec 30, 2026
  at 5:40 PM MST"), never their text (Shawn's call, 2027-01-01). A reply the
  pipeline only inferred (TURN-6) has no real time and is left out.

Only when the newest message on the lead is theirs: a follow-up after Shawn
wrote last gets nothing. Times are Mountain time, Shawn's zone.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_LOCAL_TZ = ZoneInfo("America/Denver")
# Leaves room under spexture_send.MAX_BODY_CHARS (20,000) for Shawn's own text.
MAX_QUOTED_CHARS = 12_000
_DRAFT_FIELDS = ("draftReply", "followupDraft", "templateDraft")
_RELAY_DOMAINS = ("linkedin.com",)
MAX_LISTED_MESSAGES = 20
YOU = "Shawn Becker"


def _parse(value: str) -> datetime | None:
    try:
        when = datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def format_when(value: str) -> str:
    """"Wed, Dec 30, 2026 at 5:40 PM MST" in Mountain time; "" when unreadable."""
    when = _parse(value)
    if when is None:
        return ""
    local = when.astimezone(_LOCAL_TZ)
    hour = local.strftime("%I").lstrip("0")
    return f"{local:%a, %b} {local.day}, {local.year} at {hour}:{local:%M %p %Z}"


def quote_lines(text: str) -> str:
    """Prefix every line with "> " (a blank line gets a bare ">")."""
    return "\n".join(f"> {line}" if line.strip() else ">" for line in text.splitlines())


def _person_address(email: str) -> str:
    email = (email or "").strip()
    if "@" not in email or email.lower().endswith(_RELAY_DOMAINS) or "reply.linkedin" in email.lower():
        return ""
    return email


def _replied_to(conn: sqlite3.Connection, job_key: str, message_id: str = ""):
    """The recruiter's message a reply on this lead answers, or None when
    Shawn wrote last or they never wrote."""
    from job_tracker.pipeline.pending_workflow import personal_recruiter_messages
    from job_tracker.pipeline.store import list_job_conversations

    convs = list(list_job_conversations(conn, job_key))
    human = personal_recruiter_messages(conn, job_key, convs)
    if not human:
        return None
    epoch = datetime.min.replace(tzinfo=timezone.utc)

    def at(row) -> datetime:
        return _parse(row["occurred_at"] or "") or epoch

    newest_in = max(human, key=at)
    newest_out = max((c for c in convs if c["direction"] == "outbound"), key=at, default=None)
    if newest_out is not None and at(newest_out) >= at(newest_in):
        return None
    if message_id:
        for row in human:
            if row["message_id"] == message_id:
                return row
    return newest_in


def reply_quote(
    conn: sqlite3.Connection,
    job_key: str,
    *,
    channel: str,
    sender_name: str = "",
    sender_email: str = "",
    message_id: str = "",
) -> str:
    """The block that goes under Shawn's reply on this lead, or ""."""
    if not job_key or channel not in ("email", "linkedin"):
        return ""
    row = _replied_to(conn, job_key, message_id)
    if row is None:
        return ""
    when = format_when(row["occurred_at"] or "")
    name = (sender_name or "").strip()
    if channel == "linkedin":
        return _linkedin_history(conn, job_key, fallback_name=name)

    from job_tracker.cli.export_communications import clean_body_for_quote

    text = clean_body_for_quote(row["body_text"] or "", summary=row["summary"] or "")
    if not text:
        return ""
    if len(text) > MAX_QUOTED_CHARS:
        text = text[:MAX_QUOTED_CHARS].rstrip() + "\n[…]"
    address = _person_address(sender_email)
    who = f"{name} <{address}>" if name and address else (name or address or "they")
    head = f"On {when}, {who} wrote:" if when else f"{who} wrote:"
    return f"{head}\n{quote_lines(text)}"


def _linkedin_history(conn: sqlite3.Connection, job_key: str, *, fallback_name: str) -> str:
    """"In reply to:" and one indented "sender — time" line per message."""
    from job_tracker.pipeline.pending_workflow import personal_recruiter_messages
    from job_tracker.pipeline.store import INFERRED_REPLY_PREFIX, list_job_conversations

    convs = list(list_job_conversations(conn, job_key))
    human = {c["id"] for c in personal_recruiter_messages(conn, job_key, convs)}
    names = {
        r["id"]: (r["name"] or "").strip()
        for r in conn.execute(
            "SELECT c.id, k.name FROM job_conversations c JOIN job_contacts k ON k.id = c.contact_id WHERE c.job_key = ?",
            (job_key,),
        )
    }
    entries = []
    for c in convs:
        when = _parse(c["occurred_at"] or "")
        if when is None:
            continue
        if c["direction"] == "outbound":
            if (c["message_id"] or "").startswith(INFERRED_REPLY_PREFIX):
                continue
            who = YOU
        elif c["id"] in human:
            who = names.get(c["id"]) or fallback_name or "Recruiter"
        else:
            continue
        entries.append((when, who, c["occurred_at"]))
    entries.sort(key=lambda e: e[0], reverse=True)
    lines = [f"> {who} — {format_when(raw)}" for _, who, raw in entries[:MAX_LISTED_MESSAGES]]
    return "In reply to:\n" + "\n".join(lines) if lines else ""


def _with_quote(text: str, quote: str) -> str:
    if not text or not quote or quote in text:
        return text
    return f"{text.rstrip()}\n\n{quote}"


def attach_reply_quote(item: dict, conn: sqlite3.Connection) -> None:
    """Put the quote under every reply draft on this card, once. Sets
    `replyQuote` so the page can offer it for text Shawn writes himself."""
    key = item.get("normalizedKey") or ""
    channel = ((item.get("replyPlan") or {}).get("channel") or item.get("channel") or "").strip()
    try:
        quote = reply_quote(
            conn,
            key,
            channel=channel,
            sender_name=item.get("recruiterName") or "",
            sender_email="" if item.get("emailIsLinkedInRelay") else item.get("recruiterEmail") or "",
            message_id=item.get("messageId") or "",
        )
    except sqlite3.Error:
        quote = ""  # a busy database must not stop the page; the draft just has no quote
    item["replyQuote"] = quote
    if not quote:
        return
    for field in _DRAFT_FIELDS:
        if item.get(field):
            item[field] = _with_quote(item[field], quote)
    for option in item.get("followupOptions") or []:
        if isinstance(option, dict) and option.get("text"):
            option["text"] = _with_quote(option["text"], quote)
