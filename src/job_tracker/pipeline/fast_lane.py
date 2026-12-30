"""Fast lane: tell Shawn at once when a recruiter's personal message arrives.

REQUIREMENTS ALERT-1. The 3-minute tick already notices new mail, but its
notification only shows on mini1's screen. This sends one email per waiting
recruiter message to Shawn's own reminder address, so it reaches his phone:
the lead in a line, the fit read, the recruiter's message and how to answer.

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
from job_tracker.pipeline.jd_review_summary import jd_review_summary
from job_tracker.pipeline.pending_workflow import (
    _sort_time,
    clean_message_body_for_display,
    unanswered_personal_message,
)
from job_tracker.pipeline.spexture_send import build_message, smtp_endpoint
from job_tracker.pipeline.store import recruiter_contacts

LOCAL_TZ = ZoneInfo("America/Denver")
BUSINESS_DAYS = range(0, 5)  # Monday to Friday
BUSINESS_START_HOUR = 8
BUSINESS_END_HOUR = 18
# A message older than this is no longer "just arrived"; the page and the
# reminders own it from here.
LOOKBACK_HOURS = 48
MAX_ALERTS_PER_RUN = 5
MAX_MESSAGE_CHARS = 1500
PAGE_URL = "http://127.0.0.1:3174/"
_REMINDER_ENV = Path(__file__).resolve().parents[4] / "recruiting-automation" / ".env"


@dataclass(frozen=True)
class Alert:
    job_key: str
    message_at: str
    subject: str
    body: str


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
    body = "\n\n".join(
        [
            f"{recruiter or 'A recruiter'} wrote by {channel} about {title or 'a role'} at {company}.",
            _fit_line(review),
            f"Their message:\n{text or '(no text stored)'}",
            f"{how}\n{PAGE_URL} (on mini1), find: {company}",
        ]
    )
    return Alert(job_key, message["occurred_at"] or "", f"Recruiter waiting: {company} — {title}".rstrip(" —"), body)


def pending_alerts(conn: sqlite3.Connection, state: dict, *, now: datetime) -> list[Alert]:
    """Alerts for personal messages that arrived in the last LOOKBACK_HOURS
    and have not been announced, oldest first."""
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
        alerts.append(alert)
    return sorted(alerts, key=lambda a: _sort_time(a.message_at))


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
    alerts = pending_alerts(conn, state, now=now)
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
