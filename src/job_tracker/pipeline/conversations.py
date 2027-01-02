"""Conversations view: every recruiter thread, both sides, in one place.

`conversation_threads` is the one owner of "which leads are a conversation
and what was said on them" (REQUIREMENTS CONV-1, §12). The Pending Actions
page reads it through the local API (`GET /api/conversations`), so a message
logged from the page shows in its thread on the next read, without waiting
for the page data to be regenerated.

Nothing here reads or sends on linkedin.com. A LinkedIn message is written
and logged in the page; Shawn pastes and sends it in LinkedIn himself.
"""

from __future__ import annotations

import sqlite3

from job_tracker.pipeline.jd_review_summary import jd_review_summary
from job_tracker.pipeline.pending_workflow import (
    _card_channel,
    _gmail_api_id_for_conversations,
    _human_inbound_conversations,
    _is_automated_sender,
    _is_status_note,
    _recruiter_contact,
    _send_route_fields,
    _sort_time,
    _thread_url_for_lead,
    clean_message_body_for_display,
    personal_recruiter_messages,
    unanswered_personal_message,
)
from job_tracker.pipeline.qualifying_reply import SIGNATURE, greeting_line
from job_tracker.pipeline.reply_continuity import recruiting_gmail_message_url
from job_tracker.pipeline.reply_plan import reply_plan
from job_tracker.pipeline.store import INFERRED_REPLY_PREFIX, list_job_conversations

_LEAD_COLUMNS = "normalized_key, company, title, status, source_label"
YOU = "You"


class FillReplyError(ValueError):
    """The pasted text could not be stored. The message is safe to show in the page."""


def is_textless_inferred_reply(conv) -> bool:
    """A reply inferred from LinkedIn's "Message replied" notice (TURN-6) whose
    text was never recorded."""
    return (conv["message_id"] or "").startswith(INFERRED_REPLY_PREFIX) and not (conv["body_text"] or "").strip()


def _thread_rows(convs: list) -> list:
    """The rows a thread shows, oldest first: every message Shawn sent, every
    human inbound (digests and auto-acknowledgements stay out), and call or
    meeting notes. Times are compared as parsed datetimes (TURN-3)."""
    human = {c["id"] for c in _human_inbound_conversations(convs)}
    rows = [c for c in convs if (c["direction"] or "") != "inbound" or c["id"] in human]
    return sorted(rows, key=lambda c: (_sort_time(c["occurred_at"]), c["id"]))


def _direction(conv) -> str:
    direction = (conv["direction"] or "").strip().lower()
    if direction == "outbound":
        return "outbound"
    if direction == "inbound" and not _is_status_note(conv):
        return "inbound"
    return "note"


def _contacts(conn: sqlite3.Connection, job_key: str) -> dict[int, dict]:
    """The lead's contacts by id: a display name (never an address) and the email."""
    contacts: dict[int, dict] = {}
    for r in conn.execute("SELECT id, name, email FROM job_contacts WHERE job_key = ?", (job_key,)):
        name = (r["name"] or "").strip()
        contacts[r["id"]] = {"name": "" if "@" in name else name, "email": (r["email"] or "").strip()}
    return contacts


def _is_automated(conv, contacts: dict[int, dict]) -> bool:
    """An inbound row from a job-alert or no-reply sender. It stays in the
    thread, but it is not the recruiter speaking."""
    if _direction(conv) != "inbound":
        return False
    return _is_automated_sender((contacts.get(conv["contact_id"]) or {}).get("email", ""))


def _message(conv, contacts: dict[int, dict], recruiter: str) -> dict:
    direction = _direction(conv)
    missing = is_textless_inferred_reply(conv)
    automated = _is_automated(conv, contacts)
    if direction == "outbound":
        sender = YOU
    elif direction == "inbound" and not automated:
        sender = (contacts.get(conv["contact_id"]) or {}).get("name") or recruiter
    else:
        sender = ""
    return {
        "id": conv["id"],
        "at": conv["occurred_at"] or "",
        "direction": direction,
        "channel": (conv["channel"] or "").strip().lower() or "other",
        "from": sender,
        "summary": "" if missing else (conv["summary"] or ""),
        "body": clean_message_body_for_display(conv["body_text"] or ""),
        "automated": automated,
        "textMissing": missing,
    }


def _thread(conn: sqlite3.Connection, lead, convs: list, *, with_messages: bool, always: bool) -> dict | None:
    key = lead["normalized_key"]
    has_conversation = any((c["direction"] or "") == "outbound" for c in convs) or bool(
        personal_recruiter_messages(conn, key, convs)
    )
    if not has_conversation and not always:
        return None
    rows = _thread_rows(convs) if has_conversation else []
    contacts = _contacts(conn, key)
    spoken = [c for c in rows if _direction(c) != "note" and not _is_automated(c, contacts)]
    newest = spoken[-1] if spoken else None
    recruiter, email, _phone, email_is_li_relay = _recruiter_contact(conn, key)
    thread_url = _thread_url_for_lead(convs, conn, key)
    thread = {
        "normalizedKey": key,
        "company": lead["company"] or "",
        "title": lead["title"] or "",
        "status": lead["status"] or "",
        "contactName": recruiter,
        "channel": _card_channel(
            thread_url=thread_url,
            source_label=lead["source_label"] or "",
            email=email,
            email_is_li_relay=email_is_li_relay,
        ),
        "newestAt": (newest["occurred_at"] or "") if newest is not None else "",
        "newestDirection": _direction(newest) if newest is not None else "",
        "unanswered": unanswered_personal_message(conn, key, convs) is not None,
        "messageCount": len(spoken),
        "textMissingCount": sum(1 for c in rows if is_textless_inferred_reply(c)),
        "hasConversation": has_conversation,
    }
    if with_messages:
        thread["messages"] = [_message(c, contacts, recruiter) for c in rows]
    return thread


def conversation_threads(
    conn: sqlite3.Connection, *, job_key: str | None = None, with_messages: bool = True
) -> list[dict]:
    """One thread per non-deleted lead that has a human conversation, newest
    message first. The one owner of the Conversations view (CONV-1).

    A lead is a conversation when Shawn sent something on it, or a recruiter
    sent a personal message (`personal_recruiter_messages`, LIFE-8). Each
    thread carries the lead key, company, title, status, the recruiter's name
    (CON-6), the reply channel (ROUTE-7), the newest message's time and
    direction, whether a personal message is unanswered (LIFE-8), and how
    many inferred LinkedIn replies still have no text (TURN-6). With
    `with_messages`, it also carries every message in both directions across
    all channels, oldest first. Mail from a job-alert or no-reply sender is
    listed and marked automated; it does not count as the newest message.

    `job_key`: only that lead, and it is returned even when nothing has been
    said yet, so Shawn can start the conversation himself.
    """
    if job_key is not None:
        leads = conn.execute(
            f"SELECT {_LEAD_COLUMNS} FROM job_leads WHERE normalized_key = ? AND deleted_at IS NULL",
            (job_key,),
        ).fetchall()
    else:
        leads = conn.execute(
            f"SELECT {_LEAD_COLUMNS} FROM job_leads WHERE deleted_at IS NULL AND normalized_key IN "
            "(SELECT job_key FROM job_conversations)"
        ).fetchall()
    threads = []
    for lead in leads:
        convs = list(list_job_conversations(conn, lead["normalized_key"]))
        thread = _thread(conn, lead, convs, with_messages=with_messages, always=job_key is not None)
        if thread is not None:
            threads.append(thread)
    threads.sort(key=lambda t: _sort_time(t["newestAt"] or None), reverse=True)
    return threads


def thread_compose(conn: sqlite3.Connection, job_key: str) -> dict:
    """What the page needs to write on one thread: the reply plan (ROUTE-1,
    the same `reply_plan` every card uses) and a starting message with the
    greeting (DRAFT-1) and sign-off (DRAFT-5). Works for a lead with no card."""
    lead = conn.execute(
        f"SELECT {_LEAD_COLUMNS} FROM job_leads WHERE normalized_key = ? AND deleted_at IS NULL", (job_key,)
    ).fetchone()
    if lead is None:
        return {}
    convs = list(list_job_conversations(conn, job_key))
    recruiter, email, phone, email_is_li_relay = _recruiter_contact(conn, job_key)
    thread_url = _thread_url_for_lead(convs, conn, job_key)
    received = sorted(_human_inbound_conversations(convs), key=lambda c: _sort_time(c["occurred_at"]))
    their_message = clean_message_body_for_display(received[-1]["body_text"] or "") if received else ""
    item = {
        "company": lead["company"] or "",
        "title": lead["title"] or "",
        "normalizedKey": job_key,
        "channel": _card_channel(
            thread_url=thread_url,
            source_label=lead["source_label"] or "",
            email=email,
            email_is_li_relay=email_is_li_relay,
        ),
        "recruiterName": recruiter,
        "recruiterEmail": email,
        "recruiterPhone": phone,
        "emailIsLinkedInRelay": email_is_li_relay,
        "threadUrl": thread_url,
        "gmailUrl": recruiting_gmail_message_url(_gmail_api_id_for_conversations(convs)),
        "messageBody": their_message,
    }
    item.update(_send_route_fields(conn, job_key))
    from job_tracker.pipeline.reply_quote import attach_reply_quote

    item["replyPlan"] = reply_plan(item)
    item["draftReply"] = f"{greeting_line(recruiter)}\n\n\n\n{SIGNATURE}"
    attach_reply_quote(item, conn)  # DRAFT-12
    return {
        "replyPlan": item["replyPlan"],
        "draft": item["draftReply"],
        "theirMessage": their_message,
        "jdReview": jd_review_summary(conn, job_key),
    }


def fill_inferred_reply(conn: sqlite3.Connection, job_key: str, conversation_id: int, text: str) -> int:
    """Store the text Shawn pastes for an inferred LinkedIn reply (TURN-6) on
    that same row, so the thread reads whole and no second outbound row
    appears. The row keeps its id, its `inferred-reply:` message id and its
    time; the wait clock is left alone, because the recruiter has already
    answered this message. Returns the row id."""
    body = (text or "").strip()
    if not body:
        raise FillReplyError("Paste the text of your reply first.")
    row = conn.execute(
        "SELECT id, message_id, body_text FROM job_conversations "
        "WHERE id = ? AND job_key = ? AND direction = 'outbound'",
        (conversation_id, job_key),
    ).fetchone()
    if row is None or not (row["message_id"] or "").startswith(INFERRED_REPLY_PREFIX):
        raise FillReplyError("That message is not an inferred LinkedIn reply.")
    if (row["body_text"] or "").strip():
        raise FillReplyError("That reply already has its text.")
    conn.execute(
        "UPDATE job_conversations SET body_text = ?, summary = ? WHERE id = ?",
        (body, "You replied on LinkedIn (text pasted in afterwards)", conversation_id),
    )
    conn.commit()
    return row["id"]
