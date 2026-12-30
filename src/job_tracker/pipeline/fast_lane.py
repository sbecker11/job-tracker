"""Fast lane: tell Shawn at once when a recruiter's personal message arrives.

REQUIREMENTS ALERT-1. The 3-minute tick already notices new mail, but its
notification only shows on mini1's screen. This sends one email per waiting
recruiter message to Shawn's own reminder address, so it reaches his phone:
the lead in a line, the fit read, the recruiter's message, the reply draft
when one is ready, and how to answer.

REQUIREMENTS ALERT-3. A lead whose recruiter is waiting does not wait for the
hourly cycle: `review_keys` names the ones still owed a full review so the
tick runs it at once, and the alert is held a few minutes for the draft.

It writes to nobody but Shawn, and it never touches the lead: no status
change, no conversation row. What it has already told him about is kept in a
small state file, so a message is announced once.
"""

from __future__ import annotations

import json
import os
import smtplib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

from job_tracker.email.imap_reader import ImapAccount
from job_tracker.pipeline import llm_reply
from job_tracker.pipeline.jd_review_summary import jd_review_summary
from job_tracker.pipeline.pending_workflow import (
    _sort_time,
    clean_message_body_for_display,
    unanswered_personal_message,
)
from job_tracker.pipeline.spexture_send import build_message, smtp_endpoint
from job_tracker.pipeline.store import list_leads_awaiting_full_llm_review, recruiter_contacts

LOCAL_TZ = ZoneInfo("America/Denver")
BUSINESS_DAYS = range(0, 5)  # Monday to Friday
BUSINESS_START_HOUR = 8
BUSINESS_END_HOUR = 18
# A message older than this is no longer "just arrived"; the page and the
# reminders own it from here.
LOOKBACK_HOURS = 48
MAX_ALERTS_PER_RUN = 5
MAX_MESSAGE_CHARS = 1500
# How long an alert waits for the tick to finish the reply draft. After this
# it goes out without one: some cards never get a draft.
DRAFT_WAIT_MINUTES = 10
# A lead's full review is tried this many times from the tick; after that the
# hourly cycle owns it, so a review that keeps failing is not paid for every
# three minutes.
MAX_REVIEW_ATTEMPTS = 2
MAX_REVIEWS_PER_RUN = 1
PAGE_URL = "http://127.0.0.1:3174/"
_REMINDER_ENV = Path(__file__).resolve().parents[4] / "recruiting-automation" / ".env"


@dataclass(frozen=True)
class Alert:
    job_key: str
    message_at: str
    subject: str
    body: str
    has_draft: bool = False


def in_business_hours(now: datetime) -> bool:
    local = now.astimezone(LOCAL_TZ)
    return local.weekday() in BUSINESS_DAYS and BUSINESS_START_HOUR <= local.hour < BUSINESS_END_HOUR


def reminder_address(env_file: Path | None = None) -> str:
    """Shawn's own address for reminders: REMINDER_EMAIL in the environment,
    else in recruiting-automation's .env. Empty when neither has it."""
    env_file = env_file or _REMINDER_ENV
    value = os.environ.get("REMINDER_EMAIL", "").strip()
    if not value and env_file.is_file():
        value = (dotenv_values(env_file).get("REMINDER_EMAIL") or "").strip()
    return value


def _fit_line(review: dict | None) -> str:
    if not review or review.get("source") == "none":
        return "Fit: not reviewed yet (no job description on file)."
    kind = "full review" if review["source"] == "llm" else "rule score only, full review pending"
    line = f"Fit: {review.get('verdict') or 'unknown'}, {review.get('matchPct', 0):g}% ({kind})."
    concerns = [c["check"] for c in review.get("concerns") or []]
    if concerns:
        line += "\nTo confirm: " + "; ".join(concerns)
    if review.get("summary"):
        line += f"\nRole: {review['summary']}"
    return line


def reply_draft(conn: sqlite3.Connection, job_key: str, message_at: str) -> str:
    """The AI-written reply for this lead's card (DRAFT-11), when it was
    written after the message it answers. Empty when there is none yet."""
    try:
        row = conn.execute(
            "SELECT draft, created_at FROM llm_reply_drafts WHERE card_id = ?",
            (llm_reply._card_id({"normalizedKey": job_key}),),
        ).fetchone()
    except sqlite3.OperationalError:  # no draft has ever been stored
        return ""
    if row is None or _sort_time(row["created_at"]) < _sort_time(message_at):
        return ""
    return (row["draft"] or "").strip()


def build_alert(conn: sqlite3.Connection, job_key: str) -> Alert | None:
    """The alert for this lead's unanswered personal message, or None when
    there is none, or the full review already said to pass on the role."""
    message = unanswered_personal_message(conn, job_key)
    if message is None:
        return None
    review = jd_review_summary(conn, job_key)
    if review and review.get("source") == "llm" and review.get("verdict") == "pass":
        return None
    lead = conn.execute("SELECT company, title FROM job_leads WHERE normalized_key = ?", (job_key,)).fetchone()
    company, title = (lead["company"] or job_key), (lead["title"] or "")
    contacts = recruiter_contacts(conn, job_key)
    recruiter = (contacts[0]["name"] or "").strip() if contacts else ""
    channel = (message["channel"] or "").strip().lower() or "message"
    text = clean_message_body_for_display(message["body_text"] or message["summary"] or "").strip()
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[: MAX_MESSAGE_CHARS - 1].rstrip() + "…"
    how = (
        "Reply on LinkedIn, then log it on the page with Message sent?."
        if channel == "linkedin"
        else "Reply from the page: open the lead, edit the draft, Send message."
    )
    message_at = message["occurred_at"] or ""
    draft = reply_draft(conn, job_key, message_at)
    parts = [
        f"{recruiter or 'A recruiter'} wrote by {channel} about {title or 'a role'} at {company}.",
        _fit_line(review),
        f"Their message:\n{text or '(no text stored)'}",
    ]
    if draft:
        parts.append(f"Draft reply (not sent; read it before you use it):\n{draft}")
    parts.append(f"{how}\n{PAGE_URL} (on mini1), find: {company}")
    subject = f"Recruiter waiting: {company} — {title}".rstrip(" —")
    return Alert(job_key, message_at, subject, "\n\n".join(parts), has_draft=bool(draft))


def pending_alerts(
    conn: sqlite3.Connection, state: dict, *, now: datetime, hold_for_draft: bool = False
) -> list[Alert]:
    """Alerts for personal messages that arrived in the last LOOKBACK_HOURS
    and have not been announced, oldest first. With `hold_for_draft`, an
    alert with no reply draft is left out until its message is
    DRAFT_WAIT_MINUTES old, so the tick has time to write the draft."""
    since = (now - timedelta(hours=LOOKBACK_HOURS)).isoformat()
    keys = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT c.job_key FROM job_conversations c JOIN job_leads l ON l.normalized_key = c.job_key "
            "WHERE c.direction = 'inbound' AND c.occurred_at >= ? AND l.deleted_at IS NULL",
            (since,),
        )
    ]
    cutoff = now - timedelta(hours=LOOKBACK_HOURS)
    alerts = []
    for key in keys:
        alert = build_alert(conn, key)
        if alert is None or state.get(key) == alert.message_at or _sort_time(alert.message_at) < cutoff:
            continue
        if hold_for_draft and not alert.has_draft:
            if now - _sort_time(alert.message_at) < timedelta(minutes=DRAFT_WAIT_MINUTES):
                continue
        alerts.append(alert)
    return sorted(alerts, key=lambda a: _sort_time(a.message_at))


def review_keys(
    conn: sqlite3.Connection, alert_state: dict, attempts: dict, *, now: datetime, gate_pct: float
) -> list[str]:
    """Leads with an unannounced recruiter message that are still owed a
    full review (the hourly sweep's own test), oldest message first, at most
    MAX_REVIEWS_PER_RUN. A lead already tried MAX_REVIEW_ATTEMPTS times is
    left to the hourly cycle."""
    awaiting = {row["normalized_key"] for row in list_leads_awaiting_full_llm_review(conn, gate_pct)}
    keys = [
        a.job_key
        for a in pending_alerts(conn, alert_state, now=now)
        if a.job_key in awaiting and int(attempts.get(a.job_key) or 0) < MAX_REVIEW_ATTEMPTS
    ]
    return keys[:MAX_REVIEWS_PER_RUN]


def send_alert(alert: Alert, *, to: str, account: ImapAccount, smtp=smtplib.SMTP_SSL) -> None:
    host, port = smtp_endpoint(account)
    msg = build_message(sender=account.user, to=to, subject=alert.subject, body=alert.body, bcc="")
    with smtp(host, port, timeout=30) as client:
        client.login(account.user, account.password)
        client.send_message(msg)


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def run(
    conn: sqlite3.Connection,
    state_path: Path,
    *,
    now: datetime | None = None,
    to: str | None = None,
    account: ImapAccount | None = None,
    send=send_alert,
    hold_for_draft: bool | None = None,
) -> list[str]:
    """Send what is pending and remember it. Returns the lines to log.
    Outside business hours nothing is sent and nothing is marked, so a
    message that arrives overnight is announced at 08:00."""
    now = now or datetime.now(timezone.utc)
    if not in_business_hours(now):
        return ["fast lane: outside business hours, nothing sent"]
    to = reminder_address() if to is None else to
    if not to:
        return ["fast lane: REMINDER_EMAIL is not set, nothing sent"]
    state = load_state(state_path)
    if hold_for_draft is None:
        hold_for_draft = llm_reply.enabled()
    alerts = pending_alerts(conn, state, now=now, hold_for_draft=hold_for_draft)
    if not alerts:
        return []
    account = account or ImapAccount.from_env("SPEXTURE")
    lines = []
    for alert in alerts[:MAX_ALERTS_PER_RUN]:
        try:
            send(alert, to=to, account=account)
        except (OSError, smtplib.SMTPException) as exc:
            lines.append(f"fast lane: could not send for {alert.job_key}: {type(exc).__name__}")
            continue
        state[alert.job_key] = alert.message_at
        lines.append(f"fast lane: alerted {alert.job_key}")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return lines
